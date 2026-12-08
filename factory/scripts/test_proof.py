"""Tests for factory_proof.py. Run: python3 -m unittest discover -s factory/scripts"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import factory_proof as proof
from factory_lib import FactoryError
from test_factory import REGISTRY
from test_verify import quietly

SHA_A, SHA_B = "a" * 40, "b" * 40
PACK = """\
base_failure_pattern: option missing
case_sets: [main, pr-1]
proof:
  - {sdk: go, ref: %s, expect: pass, label: "head of go#7 |`x`|"}
  - {sdk: go, ref: %s, expect: base-fail, label: base}
""" % (SHA_A, SHA_B)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "acceptance"
        self.pack = self.root / "demo"
        (self.pack / "go").mkdir(parents=True)
        (self.pack / "cases").mkdir()
        for name in ("main", "pr-1"):
            (self.pack / "cases" / f"{name}.json").write_text("[]\n")
        (self.pack / "go" / "run.sh").write_text(
            'echo "set=$FACTORY_CASE_SET framework=$DOTNET_TEST_FRAMEWORK"\n'
            'if [ -f "$1/feature.txt" ]; then echo ok; elif [ -f "$1/broken" ]; then exit 2; else echo "option missing"; exit 1; fi\n'
        )
        self.write(PACK)
        # A pack without a proof list is not planned.
        (self.root / "other" / "go").mkdir(parents=True)
        (self.root / "other" / "go" / "run.sh").write_text("exit 0\n")
        (self.root / "other" / "pack.yaml").write_text("base_failure_pattern: x\n")

    def write(self, text: str) -> None:
        (self.pack / "pack.yaml").write_text(text)

    def plan(self, change_id: str = "") -> list:
        return proof.plan(REGISTRY, "lab", change_id, self.root)


class PlanTest(Fixture):
    def test_one_job_per_entry_and_case_set_in_the_forks(self):
        items = self.plan()
        self.assertEqual([item["key"] for item in items], ["01-go-main", "01-go-pr-1", "02-go-main", "02-go-pr-1"])
        self.assertEqual(items[0], {"change_id": "demo", "sdk": "go", "repo": "lab/openfga-go-sdk", "ref": SHA_A,
                                    "expect": "pass", "case_set": "main", "label": "head of go#7 |`x`|", "key": "01-go-main"})
        self.assertEqual(self.plan("demo"), items)
        self.assertEqual(proof.find_item(items, "demo", "02-go-pr-1")["ref"], SHA_B)
        with self.assertRaises(FactoryError):
            proof.find_item(items, "demo", "03-go-main")

    def test_without_case_sets_the_runner_uses_its_default(self):
        self.write(PACK.replace("case_sets: [main, pr-1]\n", ""))
        self.assertEqual([(i["key"], i["case_set"]) for i in self.plan()], [("01-go-default", ""), ("02-go-default", "")])

    def test_rejects_malformed_entries(self):
        broken = {
            "short sha": PACK.replace(SHA_A, "a" * 7),
            "unknown sdk": PACK.replace("sdk: go, ref: " + SHA_A, "sdk: rust, ref: " + SHA_A),
            "sdk without runner": PACK.replace("sdk: go, ref: " + SHA_A, "sdk: js, ref: " + SHA_A),
            "bad expect": PACK.replace("expect: pass", "expect: green"),
            "missing case file": PACK.replace("pr-1]", "pr-2]"),
            "case set path": PACK.replace("pr-1]", "../x]"),
            "repeated case set": PACK.replace("pr-1]", "main]"),
            "no pattern": PACK.replace("base_failure_pattern: option missing\n", ""),
            "proof not a list": PACK.split("proof:")[0] + "proof: {sdk: go}\n",
        }
        for name, text in broken.items():
            with self.subTest(name), self.assertRaises(FactoryError):
                self.write(text)
                self.plan()

    def test_a_named_pack_must_have_a_proof(self):
        for change_id in ("other", "missing", "../demo"):
            with self.subTest(change_id), self.assertRaises(FactoryError):
                self.plan(change_id)


class JudgeTest(unittest.TestCase):
    def test_outcomes(self):
        def step(exit=0, matched=False, timed_out=False):
            return {"exit": exit, "matched": matched, "timed_out": timed_out}

        cases = [
            ("pass", step(), ("pass", True)),
            ("base-fail", step(), ("pass", False)),
            ("base-fail", step(1, matched=True), ("base-fail", True)),
            ("pass", step(1, matched=True), ("base-fail", False)),
            ("base-fail", step(1), ("fail", False)),
            ("base-fail", step(0, matched=True, timed_out=True), ("timed out", False)),
            ("pass", None, ("no result", False)),
        ]
        for expect, given, wanted in cases:
            with self.subTest(expect=expect, given=given):
                self.assertEqual(proof.judge(expect, given), wanted)


class ProveAndReportTest(Fixture):
    """prove() on a real git checkout, then report() on what it saved."""

    def setUp(self):
        super().setUp()
        self.sdk = self.tmp / "sdk"
        self.sdk.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.commit("add option", "feature.txt")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.write(PACK.replace(SHA_A, self.head).replace(SHA_B, self.base))
        self.registry = {**REGISTRY, "sdks": {**REGISTRY["sdks"], "go": {**REGISTRY["sdks"]["go"],
                                                                          "acceptance_env": {"DOTNET_TEST_FRAMEWORK": "net9.0", "bad-key": "x"}}}}
        self.results = self.tmp / "results"

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                               "-C", str(self.sdk), *args], check=True, capture_output=True, text=True).stdout

    def commit(self, message: str, *files: str) -> None:
        for name in files:
            (self.sdk / name).write_text("x\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def prove(self, item: dict) -> dict:
        self.git("checkout", "-q", "--detach", item["ref"])
        return quietly(proof.prove, self.registry, item, self.sdk, self.results / f"proof-demo-{item['key']}", self.root)

    def report(self, items: list) -> tuple:
        lines = []
        with unittest.mock.patch.object(proof, "summary", lines.append):
            code = proof.report(items, self.results, self.root)
        return code, "\n".join(lines)

    def test_head_passes_and_base_fails_with_the_pattern(self):
        items = proof.plan(self.registry, "lab", "", self.root)
        for item in items:
            data = self.prove(item)
            self.assertEqual(json.loads((self.results / f"proof-demo-{item['key']}" / "result.json").read_text()), data)
            self.assertIn(f"set={item['case_set']} framework=net9.0", data["steps"][0]["tail"])
        code, text = self.report(items)
        self.assertEqual(code, 0)
        self.assertIn("4 of 4 jobs gave the expected result.", text)
        self.assertIn("| `head of go#7 \\| x \\|` |", text)
        self.assertIn(f"(https://github.com/lab/openfga-go-sdk/commit/{self.head})", text)
        self.assertNotIn("<details>", text)

    def test_unexpected_missing_and_forged_results_fail_the_report(self):
        items = proof.plan(self.registry, "lab", "", self.root)[:3]
        (self.sdk / "broken").write_text("x\n")
        self.prove(items[2])
        self.prove(items[0])
        forged = self.results / f"proof-demo-{items[1]['key']}"
        forged.mkdir(parents=True)
        claim = {"kind": "acceptance", "index": 0, "side": "head", "exit": 0, "timed_out": False}
        (forged / "result.json").write_text(json.dumps({"version": 1, **{f: items[1][f] for f in proof.FIELDS}, "steps": [claim]}))
        code, text = self.report(items)
        self.assertEqual(code, 1)
        self.assertIn("| `pass` | `pass` | yes |", text)
        self.assertIn("| `pass` | `no result` | **no** |", text)
        self.assertIn("| `base-fail` | `fail` | **no** |", text)
        self.assertIn("1 of 3 jobs gave the expected result.", text)
        self.assertEqual(text.count("<details>"), 1)

    def test_refuses_a_checkout_at_another_commit(self):
        item = proof.plan(self.registry, "lab", "", self.root)[0]
        self.git("checkout", "-q", "--detach", self.base)
        with self.assertRaises(FactoryError):
            proof.prove(self.registry, item, self.sdk, self.tmp / "out", self.root)


if __name__ == "__main__":
    unittest.main()

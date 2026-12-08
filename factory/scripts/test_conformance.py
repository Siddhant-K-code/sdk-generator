"""Tests for factory_conformance.py. Run: python3 -m unittest discover -s factory/scripts"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import factory_conformance as conf  # noqa: E402
import factory_route as route  # noqa: E402
from factory_lib import FactoryError  # noqa: E402
from test_factory import HUB, REGISTRY, UPSTREAM_MENTION, FakeGitHub  # noqa: E402

MATRIX = {
    "harness": "factory-conformance/1",
    "api_pin": "0ac19aac54f21f3c78970126b84b4c69c6e3b9a2",
    "columns": [
        {"label": "go", "sdk": "go", "variant": "default", "version": "0.8.4", "ref": "188667a1ec4793b4"},
        {"label": "js", "sdk": "js", "variant": "default", "version": "0.9.8", "ref": "95be346c432a14e5"},
    ],
    "rows": [
        {"id": "custom-claims/sent", "decision": "settled", "cells": {"go": "unsupported", "js": "pass"}},
        {"id": "custom-claims/empty-map", "decision": "settled", "cells": {"go": "fail", "js": "pass"}},
    ],
    "port_requests": [
        {
            "sdk": "go",
            "change_id": "custom-claims",
            "source": "https://github.com/openfga/js-sdk/pull/228",
            "scenarios": ["custom-claims/sent", "custom-claims/empty-map"],
            "columns": ["go"],
            "reference": ["js"],
        }
    ],
}


def quietly(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class TargetsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for sdk in ("go", "js"):
            (self.root / sdk).mkdir()
            (self.root / sdk / "run.sh").write_text("#!/usr/bin/env bash\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_sdk_with_an_adapter_on_upstream_main(self):
        entries = conf.targets(REGISTRY, "lab", root=self.root)
        self.assertEqual(entries, [
            {"sdk": "go", "repo": "openfga/go-sdk", "ref": "main"},
            {"sdk": "js", "repo": "openfga/js-sdk", "ref": "main"},
        ])

    def test_one_fork_branch(self):
        entries = conf.targets(REGISTRY, "lab", source="forks", sdks="go", ref="sdk-factory/custom-claims", root=self.root)
        self.assertEqual(entries, [{"sdk": "go", "repo": "lab/openfga-go-sdk", "ref": "sdk-factory/custom-claims"}])

    def test_problems(self):
        with self.assertRaises(FactoryError) as caught:
            conf.targets(REGISTRY, "lab", sdks="java, ruby", ref="main", root=self.root)
        text = " ".join(caught.exception.problems)
        self.assertIn("Unknown SDK: ruby", text)
        self.assertIn("No conformance adapter for java", text)
        self.assertIn("exactly one SDK", text)


SHA = "0545cfe2b0fe777e28dd712fade17db3c478637f"
PROVED = {"id": "retry/retry-after-large-seconds", "proof": {"sdk": "python", "ref": SHA, "note": "Before the fix."}}


class ProofTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for sdk in ("go", "python"):
            (self.root / sdk).mkdir()
            (self.root / sdk / "run.sh").write_text("#!/usr/bin/env bash\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_proof_runs_on_its_upstream_commit(self):
        java = {"id": "auth/x", "proof": {"sdk": "java", "ref": SHA, "note": ""}}
        entries, skipped = conf.proofs(REGISTRY, [PROVED, {"id": "auth/y"}, java], root=self.root)
        self.assertEqual(entries, [{
            "id": "retry/retry-after-large-seconds", "sdk": "python", "repo": "openfga/python-sdk",
            "ref": SHA, "note": "Before the fix.",
        }])
        self.assertEqual(len(skipped), 1)
        self.assertIn("java", skipped[0])

    def test_unknown_sdk_fails(self):
        with self.assertRaises(FactoryError):
            conf.proofs(REGISTRY, [{"id": "a/b", "proof": {"sdk": "ruby", "ref": SHA}}], root=self.root)

    def result(self, *statuses):
        variants = [
            {"variant": name, "results": [{"id": PROVED["id"], "status": status, "reasons": ["API requests: got 2, want 1"]}]}
            for name, status in zip(("async", "sync"), statuses)
        ]
        return {"variants": variants}

    def test_caught_when_every_client_fails(self):
        text, caught = conf.proof_report(self.result("fail", "fail"), PROVED["id"], "python", SHA)
        self.assertTrue(caught)
        self.assertIn("| python (sync) |", text)
        self.assertIn("got 2, want 1", text)

    def test_not_caught_when_a_client_passes_or_nothing_ran(self):
        self.assertFalse(conf.proof_report(self.result("fail", "pass"), PROVED["id"], "python", SHA)[1])
        self.assertFalse(conf.proof_report(self.result("fail", "error"), PROVED["id"], "python", SHA)[1])
        text, caught = conf.proof_report(None, PROVED["id"], "python", SHA)
        self.assertFalse(caught)
        self.assertIn("No result", text)


class IssueTest(unittest.TestCase):
    def test_body_routes_as_a_lane_b_port_and_names_no_upstream_thread(self):
        req = MATRIX["port_requests"][0]
        body = conf.issue_body(req, MATRIX, "`openfga/js-sdk/pull/228`")
        self.assertIsNone(UPSTREAM_MENTION.search(body))
        self.assertIn("| `custom-claims/sent` | n/a | pass |", body)
        self.assertIn("| `custom-claims/empty-map` | fail | pass |", body)
        request = route.parse_request(body, REGISTRY)
        self.assertEqual((request.lane, request.kind, request.change_id), ("B", "baseline", "custom-claims"))
        self.assertEqual(request.targets, ["go"])
        self.assertIn("`custom-claims/sent`", request.notes)

    def run_issues(self, issues, **kwargs):
        gh = FakeGitHub({
            ("GET", f"repos/{HUB}/issues"): issues,
            ("POST", f"repos/{HUB}/issues"): {"number": 9},
        })
        status = quietly(conf.file_issues, gh, HUB, MATRIX, **kwargs)
        return status, [c for c in gh.calls if c["method"] == "POST"]

    def test_opens_one_labeled_issue(self):
        status, posts = self.run_issues([], dry_run=False)
        self.assertEqual(status, 0)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["fields"]["labels[]"], conf.LABEL)
        self.assertEqual(posts[0]["fields"]["title"], "factory: conformance: port custom-claims to go")
        self.assertIn(conf.marker("go", "custom-claims"), posts[0]["fields"]["body"])

    def test_dry_run_opens_nothing(self):
        status, posts = self.run_issues([], dry_run=True)
        self.assertEqual((status, posts), (0, []))

    def test_an_existing_issue_blocks_a_new_one(self):
        for state, reason in (("open", None), ("closed", "not_planned"), ("closed", "completed")):
            with self.subTest(state=state, reason=reason):
                issue = {"number": 4, "state": state, "state_reason": reason,
                         "body": conf.marker("go", "custom-claims") + "\nold"}
                status, posts = self.run_issues([issue], dry_run=False)
                self.assertEqual((status, posts), (0, []))

    def test_a_bad_source_fails_without_opening(self):
        matrix = {**MATRIX, "port_requests": [{**MATRIX["port_requests"][0], "source": "https://example.com/x"}]}
        gh = FakeGitHub({("GET", f"repos/{HUB}/issues"): []})
        self.assertEqual(quietly(conf.file_issues, gh, HUB, matrix, dry_run=False), 1)
        self.assertFalse([c for c in gh.calls if c["method"] == "POST"])

    def test_only_full_upstream_runs_file_issues(self):
        for args in (["--source", "forks"], ["--ref", "x"], ["--only", "auth"], ["--sdk", "go"]):
            with self.subTest(args=args):
                self.assertEqual(quietly(conf.main, ["issues", "--matrix", "missing.json", *args]), 0)


class GuardTest(unittest.TestCase):
    SCENARIO = "factory/conformance/scenarios/auth/token-form.yaml"
    ADAPTER = "factory/conformance/adapters/go/main.go"

    def test_agents_cannot_touch_scenarios_or_schema(self):
        changes = conf.parse_changes(f"A\t{self.SCENARIO}\nM\tfactory/conformance/schema/scenario.schema.json\n")
        for login, kind in (("github-actions[bot]", ""), ("Copilot", "Bot")):
            with self.subTest(login=login):
                problems = conf.guard(changes, login, kind)
                self.assertEqual(len(problems), 1)
                self.assertIn("A maintainer writes them", problems[0])
        self.assertEqual(conf.guard(changes, "maintainer", "User"), [])

    def test_an_adapter_and_an_existing_scenario_change_apart(self):
        together = conf.parse_changes(f"M\t{self.ADAPTER}\nM\t{self.SCENARIO}\n")
        self.assertIn("Split it", conf.guard(together, "maintainer")[0])
        new_scenario = conf.parse_changes(f"M\t{self.ADAPTER}\nA\t{self.SCENARIO}\n")
        self.assertEqual(conf.guard(new_scenario, "maintainer"), [])


if __name__ == "__main__":
    unittest.main()

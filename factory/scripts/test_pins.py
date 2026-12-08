"""Tests for factory_pins.py. Run: python3 -m unittest discover -s factory/scripts"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import factory_pins as pins
from factory_lib import ApiError, FactoryError
from test_factory import REGISTRY
from test_verify import quietly

PY, GO, JS, BASE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
OLD, NEW, RESOLVE = "1" * 40, "2" * 40, "3" * 40
MODULE = "github.com/up/lang/pkg/go/resolve"
PACK = f"""\
pins:
  upstream: up/lang
  cases: tests/cases.json
  ref_var: LANGUAGE_REF
  sdks:
    python: {{cases: test/cases.json}}
    go:
      cases: client/cases.json
      resolve: {{module: {MODULE}}}
    js:
      cases: tests/cases.json
      resolve: {{copy: internal/resolve, from: pkg/js/resolve, var: RESOLVE_REF, skip: [README.md]}}
proof:
  - {{sdk: python, ref: {PY}, expect: pass}}
  - {{sdk: python, ref: {BASE}, expect: base-fail}}
  - {{sdk: go, ref: {GO}, expect: pass}}
  - {{sdk: js, ref: {JS}, expect: pass}}
  - {{sdk: java, ref: {BASE}, expect: base-fail}}
"""
CASES_OLD = json.dumps({"cases": [{"name": "one"}]})
CASES_NEW = json.dumps({"cases": [{"name": "one"}, {"name": "two"}]})
VERSION = f"v0.0.0-20261208040450-{NEW[:12]}"


class FakeGitHub:
    """Answers by full path, query included. Missing paths are 404s."""

    def __init__(self, files: dict, on_main=(OLD,)):
        self.files = files
        self.on_main = set(on_main)
        self.calls = []

    def api(self, path, *, headers=None, raw=False, **_):
        self.calls.append(path)
        if path.startswith("repos/up/lang/commits/"):
            short = path.rsplit("/", 1)[1]
            full = next((sha for sha in (OLD, NEW, RESOLVE) if sha.startswith(short)), None)
            if full is None:
                raise ApiError(path, "HTTP 422: No commit found")
            return {"sha": full}
        if path.startswith("repos/up/lang/compare/main..."):
            sha = path.split("...", 1)[1].split("?")[0]
            return {"status": "behind" if sha in self.on_main else "diverged"}
        if path not in self.files:
            raise ApiError(path, "HTTP 404: Not Found")
        return self.files[path]


def files(**changes) -> dict:
    """Every SDK pins its cases and Resolve, and every copy matches."""
    tree = {"index.ts": ("file", "f1"), "model.ts": ("file", "f2")}
    found = {
        f"repos/lab/openfga-python-sdk/contents/Makefile?ref={PY}": f"LANGUAGE_REF ?= {OLD}\n",
        f"repos/lab/openfga-python-sdk/contents/test/cases.json?ref={PY}": CASES_OLD,
        f"repos/up/lang/contents/tests/cases.json?ref={OLD}": CASES_OLD,
        f"repos/up/lang/contents/tests/cases.json?ref={NEW}": CASES_NEW,
        f"repos/lab/openfga-go-sdk/contents/Makefile?ref={GO}": f"LANGUAGE_REF ?= {NEW}\n",
        f"repos/lab/openfga-go-sdk/contents/client/cases.json?ref={GO}": CASES_NEW,
        f"repos/lab/openfga-go-sdk/contents/go.mod?ref={GO}": f"require (\n\t{MODULE} {VERSION}\n)\n",
        f"repos/lab/openfga-go-sdk/contents/go.sum?ref={GO}": f"{MODULE} {VERSION} h1:abc=\n",
        f"repos/lab/js-sdk/contents/Makefile?ref={JS}": f"LANGUAGE_REF ?= {NEW[:7]}\nRESOLVE_REF ?= {RESOLVE}\n",
        f"repos/lab/js-sdk/contents/tests/cases.json?ref={JS}": CASES_NEW,
        f"repos/up/lang/contents/pkg/js/resolve?ref={RESOLVE}": [
            {"name": name, "type": kind, "sha": sha} for name, (kind, sha) in tree.items()],
        f"repos/lab/js-sdk/contents/internal/resolve?ref={JS}": [
            {"name": name, "type": kind, "sha": sha} for name, (kind, sha) in {**tree, "README.md": ("file", "r")}.items()],
    }
    found.update(changes)
    return found


class PinsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "demo").mkdir()
        (self.tmp / "demo" / "pack.yaml").write_text(PACK)
        self.summary = self.tmp / "summary.md"
        patcher = unittest.mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(self.summary)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_check(self, gh, strict=False) -> tuple:
        code = quietly(pins.check, gh, REGISTRY, "lab", "", self.tmp, strict)
        return code, self.summary.read_text()

    def test_checks_only_pass_commits_of_sdks_with_pins(self):
        found = pins.targets(REGISTRY, "lab", "", self.tmp)
        self.assertEqual([(t["sdk"], t["ref"]) for t in found], [("python", PY), ("go", GO), ("js", JS)])

    def test_matching_copies_pass_and_warn_about_drift(self):
        code, text = self.run_check(FakeGitHub(files()))
        self.assertEqual(code, 0)
        self.assertIn("5 of 5 copies match their pins.", text)
        self.assertIn("The SDKs test 2 different case files", text)
        self.assertIn("(python)", text)
        self.assertIn("(go, js)", text)
        self.assertIn("4 pins are not on `up/lang` main yet", text)
        self.assertIn("`2 cases, file", text)
        self.assertIn("Go module " + VERSION, text)

    def test_strict_fails_on_drift(self):
        code, _ = self.run_check(FakeGitHub(files()), strict=True)
        self.assertEqual(code, 1)

    def test_same_file_on_main_everywhere_passes_strict(self):
        gh = FakeGitHub(files(**{
            f"repos/lab/openfga-python-sdk/contents/Makefile?ref={PY}": f"LANGUAGE_REF ?= {NEW}\n",
            f"repos/lab/openfga-python-sdk/contents/test/cases.json?ref={PY}": CASES_NEW,
        }), on_main=(NEW, RESOLVE))
        code, text = self.run_check(gh, strict=True)
        self.assertEqual(code, 0)
        self.assertNotIn("Warning", text)

    def test_a_copy_that_differs_from_its_pin_fails(self):
        gh = FakeGitHub(files(**{
            f"repos/lab/js-sdk/contents/tests/cases.json?ref={JS}": CASES_OLD,
            f"repos/lab/js-sdk/contents/internal/resolve?ref={JS}": [
                {"name": "index.ts", "type": "file", "sha": "edited"}, {"name": "model.ts", "type": "file", "sha": "f2"}],
        }))
        code, text = self.run_check(gh)
        self.assertEqual(code, 1)
        self.assertIn("js cccccc", text)
        self.assertIn("tests/cases.json differs from the pin", text)
        self.assertIn("internal/resolve differs from the pin: index.ts", text)

    def test_missing_pin_and_replaced_module_fail(self):
        gh = FakeGitHub(files(**{
            f"repos/lab/openfga-python-sdk/contents/Makefile?ref={PY}": "test:\n\tpytest\n",
            f"repos/lab/openfga-go-sdk/contents/go.mod?ref={GO}": f"require {MODULE} {VERSION}\nreplace {MODULE} => ../resolve\n",
        }))
        code, text = self.run_check(gh)
        self.assertEqual(code, 1)
        self.assertIn("python aaaaaaa cases: no commit pin", text)
        self.assertIn("go.mod replaces", text)

    def test_unknown_pin_fails_without_stopping_the_others(self):
        gh = FakeGitHub(files(**{f"repos/lab/openfga-go-sdk/contents/Makefile?ref={GO}": "LANGUAGE_REF ?= 9999999\n"}))
        code, text = self.run_check(gh)
        self.assertEqual(code, 1)
        self.assertIn("could not read the pins", text)
        self.assertIn("| js |", text)

    def test_go_pins(self):
        self.assertEqual(pins.go_pin(f"require {MODULE} {VERSION}\n", MODULE), (VERSION, NEW[:12]))
        self.assertEqual(pins.go_pin(f"require {MODULE} v0.2.0\n", MODULE), ("v0.2.0", "pkg/go/resolve/v0.2.0"))
        self.assertEqual(pins.go_pin("module x\n", MODULE), (None, None))

    def test_bad_pins_section_stops_the_check(self):
        (self.tmp / "demo" / "pack.yaml").write_text(PACK.replace("ref_var: LANGUAGE_REF", "ref_var: $(shell id)"))
        with self.assertRaises(FactoryError):
            pins.targets(REGISTRY, "lab", "", self.tmp)


if __name__ == "__main__":
    unittest.main()

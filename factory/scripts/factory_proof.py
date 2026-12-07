#!/usr/bin/env python3
"""Prove that an acceptance pack tells a change from its base.

  plan    Read the `proof` list of each pack and write a job matrix: one job
          per entry and case set. Runs no SDK code.
  run     Run one pack runner on one fork commit and compare the result with
          the entry's expectation. This runs SDK code, so the job gets no
          secrets.
  report  Read every job's result as untrusted data and write one table to the
          run summary. Fails if any cell is unexpected or missing.

A proof entry names a commit in one of the factory's forks and what the pack
must say about it: `pass` (every case passes) or `base-fail` (the run fails
and prints the pack's base_failure_pattern). The proof posts nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory_lib import (  # noqa: E402
    ACCEPTANCE_DIR,
    CHANGE_ID_RE,
    SERVER,
    FactoryError,
    acceptance_runners,
    code,
    fork_name,
    load_pack,
    load_registry,
    summary,
)
from factory_verify import FULL_SHA, TAIL_CHARS, Recorder, acceptance_env, fence, git, output, pack_info  # noqa: E402

EXPECTS = ("pass", "base-fail")
CASE_SET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
LABEL_CHARS = 120
MATRIX_CAP = 256
FIELDS = ("change_id", "sdk", "ref", "expect", "case_set", "key")


# plan ------------------------------------------------------------------------


def proof_packs(change_id: str, root: Path) -> list:
    """Change ids whose pack has a proof list. A named change must have one."""
    if change_id:
        if not CHANGE_ID_RE.fullmatch(change_id):
            raise FactoryError("The change id is not valid.")
        if not (load_pack(change_id, root) or {}).get("proof"):
            raise FactoryError(f"The pack {change_id} has no proof list.")
        return [change_id]
    names = sorted(path.parent.name for path in root.glob("*/pack.yaml"))
    return [name for name in names if CHANGE_ID_RE.fullmatch(name) and (load_pack(name, root) or {}).get("proof")]


def plan(registry: dict, owner: str, change_id: str = "", root: Path = ACCEPTANCE_DIR) -> list:
    """The proof jobs, in pack order. Any malformed entry stops the plan."""
    items = []
    for change in proof_packs(change_id, root):
        pack = load_pack(change, root) or {}
        runners = acceptance_runners(change, root) or []
        sets = pack.get("case_sets") or [""]
        if not isinstance(sets, list) or len(set(sets)) != len(sets):
            raise FactoryError(f"{change}: case_sets must be a list without repeats.")
        for name in sets:
            if name and not (isinstance(name, str) and CASE_SET_RE.fullmatch(name) and (root / change / "cases" / f"{name}.json").is_file()):
                raise FactoryError(f"{change}: case set {name!r} has no file in cases/.")
        proof = pack.get("proof")
        if not isinstance(proof, list):
            raise FactoryError(f"{change}: proof must be a list.")
        for number, entry in enumerate(proof, start=1):
            where = f"{change}: proof entry {number}"
            if not isinstance(entry, dict):
                raise FactoryError(f"{where} is not a mapping.")
            sdk, ref, expect = entry.get("sdk"), entry.get("ref"), entry.get("expect")
            if sdk not in registry["sdks"] or sdk not in runners:
                raise FactoryError(f"{where} names an SDK without a runner in the pack.")
            if not (isinstance(ref, str) and FULL_SHA.fullmatch(ref)):
                raise FactoryError(f"{where} needs a full commit SHA.")
            if expect not in EXPECTS:
                raise FactoryError(f"{where} must expect one of {', '.join(EXPECTS)}.")
            if expect == "base-fail" and not pack.get("base_failure_pattern"):
                raise FactoryError(f"{where} expects base-fail, but the pack has no base_failure_pattern.")
            label = " ".join(str(entry.get("label") or "").split())[:LABEL_CHARS]
            for name in sets:
                items.append({
                    "change_id": change,
                    "sdk": sdk,
                    "repo": fork_name(registry, owner, sdk),
                    "ref": ref,
                    "expect": expect,
                    "case_set": name,
                    "label": label,
                    "key": f"{number:02d}-{sdk}-{name or 'default'}",
                })
    if len(items) > MATRIX_CAP:
        raise FactoryError(f"The proof has {len(items)} jobs. A matrix holds {MATRIX_CAP}.")
    return items


def find_item(items: list, change_id: str, key: str) -> dict:
    found = next((item for item in items if (item["change_id"], item["key"]) == (change_id, key)), None)
    if found is None:
        raise FactoryError("No proof job has that change id and key.")
    return found


# run -------------------------------------------------------------------------


def judge(expect: str, step: dict | None) -> tuple:
    """(what the run showed, whether that is what the entry expects)."""
    if step is None:
        return "no result", False
    if step["timed_out"]:
        return "timed out", False
    if step["exit"] == 0:
        return "pass", expect == "pass"
    if step["matched"]:
        return "base-fail", expect == "base-fail"
    return "fail", False


def prove(registry: dict, item: dict, sdk_dir: Path, out: Path, root: Path = ACCEPTANCE_DIR) -> dict:
    """Run the pack on one checkout. The checkout must be at the entry's commit."""
    head = git(sdk_dir, "rev-parse", "HEAD").strip()
    if head != item["ref"]:
        raise FactoryError(f"The checkout is at {head[:12]}, not {item['ref'][:12]}.")
    runner, pattern, _ = pack_info(item["change_id"], item["sdk"], root)
    if runner is None:
        raise FactoryError("The pack has no runner for this SDK.")
    rec = Recorder({"version": 1, **{field: item[field] for field in FIELDS}, "steps": []}, out)
    env = acceptance_env(registry["sdks"][item["sdk"]])
    if item["case_set"]:
        env["FACTORY_CASE_SET"] = item["case_set"]
    command = f"bash {shlex.quote(str(runner))} {shlex.quote(str(sdk_dir.resolve()))}"
    rec.step("acceptance", 0, "proof", command, sdk_dir, env, pattern)
    return rec.result


# report ----------------------------------------------------------------------


def load_proof(path: Path, item: dict) -> dict | None:
    """A job's result.json, validated field by field. Anything unexpected reads as no result."""
    try:
        if path.stat().st_size > 2_000_000:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != 1 or any(data.get(field) != item[field] for field in FIELDS):
            return None
        steps = data["steps"]
        if not isinstance(steps, list) or len(steps) != 1:
            return None
        raw = steps[0]
        if (raw["kind"], raw["index"], raw["side"]) != ("acceptance", 0, "proof"):
            return None
        if type(raw["exit"]) is not int or type(raw["timed_out"]) is not bool:
            return None
        seconds = raw.get("seconds")
        return {
            "exit": raw["exit"],
            "timed_out": raw["timed_out"],
            "matched": raw.get("matched") is True,
            "seconds": seconds if type(seconds) is int and seconds >= 0 else None,
            "tail": str(raw.get("tail") or "")[-TAIL_CHARS:],
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def commit_link(item: dict) -> str:
    return f"[{code(item['ref'][:7])}]({SERVER}/{item['repo']}/commit/{item['ref']})"


def render(change_id: str, pattern: str, rows: list) -> str:
    """One pack's table. Every cell from a result or the pack is a code span."""
    good = sum(1 for _, _, _, fine in rows if fine)
    lines = [
        f"### Pack proof: {code(change_id)}",
        "",
        f"`pass`: every case passed. `base-fail`: the run failed and printed {code(pattern) or 'the base failure pattern'}, "
        "which a commit without the change prints. `fail`: the run failed some other way.",
        "",
        "| SDK | Commit | What it is | Case set | Expected | Got | As expected |",
        "|---|---|---|---|---|---|---|",
    ]
    for item, got, _, fine in rows:
        lines.append(
            f"| {item['sdk']} | {commit_link(item)} | {code(item['label'])} | {code(item['case_set'] or 'default')} "
            f"| {code(item['expect'])} | {code(got)} | {'yes' if fine else '**no**'} |"
        )
    lines += ["", f"{good} of {len(rows)} jobs gave the expected result."]
    for item, got, step, fine in rows:
        if fine or not step or not step["tail"]:
            continue
        lines += [
            "",
            f"<details><summary>{item['sdk']} {item['ref'][:7]} on {item['case_set'] or 'default'}: last lines</summary>",
            "",
            fence(step["tail"]),
            "",
            "</details>",
        ]
    return "\n".join(lines)


def report(items: list, results: Path, root: Path = ACCEPTANCE_DIR) -> int:
    problems = 0
    for change in dict.fromkeys(item["change_id"] for item in items):
        rows = []
        for item in (entry for entry in items if entry["change_id"] == change):
            step = load_proof(results / f"proof-{change}-{item['key']}" / "result.json", item)
            got, fine = judge(item["expect"], step)
            problems += not fine
            rows.append((item, got, step, fine))
        summary(render(change, str((load_pack(change, root) or {}).get("base_failure_pattern") or ""), rows))
    return 1 if problems else 0


# main ------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prove that each acceptance pack tells the change from its base.")
    sub = parser.add_subparsers(dest="command", required=True)
    planned = sub.add_parser("plan", help="Write the matrix and count outputs")
    planned.add_argument("--change-id", default="", help="Only this pack (default: every pack with a proof list)")
    one = sub.add_parser("run", help="Run one proof job")
    one.add_argument("--change-id", required=True)
    one.add_argument("--key", required=True)
    one.add_argument("--sdk-dir", type=Path, default=Path("sdk"))
    one.add_argument("--out", type=Path, default=Path("out"))
    posted = sub.add_parser("report", help="Write the proof table to the run summary")
    posted.add_argument("--change-id", default="")
    posted.add_argument("--results", type=Path, default=Path("results"))
    args = parser.parse_args(argv)

    owner = os.environ.get("GITHUB_REPOSITORY", "").partition("/")[0]
    try:
        if not owner:
            raise FactoryError("GITHUB_REPOSITORY is not set.")
        registry = load_registry()
        items = plan(registry, owner, args.change_id.strip())
        if args.command == "plan":
            output("matrix", json.dumps({"include": items}, separators=(",", ":")))
            output("count", str(len(items)))
            return 0
        if args.command == "run":
            item = find_item(items, args.change_id, args.key)
            step = prove(registry, item, args.sdk_dir, args.out)["steps"][0]
            got, fine = judge(item["expect"], step)
            summary(f"{item['sdk']} {code(item['ref'][:7])} on {code(item['case_set'] or 'default')}: "
                    f"expected {code(item['expect'])}, got {code(got)}.")
            return 0 if fine else 1
        return report(items, args.results)
    except (FactoryError, subprocess.CalledProcessError) as err:
        print(f"::error::{err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

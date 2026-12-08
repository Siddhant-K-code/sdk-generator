"""Conformance glue for the SDK factory. Standard library only.

The harness in factory/conformance/harness runs the scenarios and builds the
matrix. This script picks what to test, files the matrix's port requests as
issues, and keeps agents away from the scenarios they are judged by.

  targets       write the run matrix for factory-conformance.yml
  proofs        write the proof matrix: each scenario's known commit without the behavior
  proof-report  summarize one proof run
  issues        open a `factory:conformance` issue for each port request
  guard         check the files a pull request changes in factory/conformance/
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory_lib import (  # noqa: E402
    BOT_LOGIN,
    BRANCH_RE,
    LANES,
    ROOT,
    SERVER,
    ApiError,
    FactoryError,
    GitHub,
    code,
    fork_name,
    issue_form,
    load_registry,
    load_yaml,
    normalize_source,
    summary,
)

CONFORMANCE = "factory/conformance/"
ADAPTERS_DIR = ROOT / "factory" / "conformance" / "adapters"
SCENARIOS_DIR = ROOT / "factory" / "conformance" / "scenarios"
LABEL = "factory:conformance"
ISSUE_CAP = 5
# Every scenario covers baseline behavior, so every port request is this kind.
KIND = "Baseline behavior: auth, retries, rate limits, streaming, headers or raw requests"
PROTECTED = (CONFORMANCE + "scenarios/", CONFORMANCE + "schema/")
ADAPTERS = CONFORMANCE + "adapters/"
CELL = {"unsupported": "n/a"}


def adapter_sdks(root: Path = ADAPTERS_DIR) -> list:
    return sorted(p.parent.name for p in root.glob("*/run.sh"))


def targets(registry: dict, owner: str, *, source: str = "upstream", sdks: str = "", ref: str = "",
            root: Path = ADAPTERS_DIR) -> list:
    """One matrix entry per SDK to test: the SDK key, the repository and the ref."""
    have = adapter_sdks(root)
    wanted = [item for item in re.split(r"[,\s]+", sdks.strip()) if item] or have
    problems = []
    if source not in ("upstream", "forks"):
        problems.append("The source is upstream or forks.")
    if source == "forks" and not owner:
        problems.append("Testing forks needs the hub owner. Set GITHUB_REPOSITORY.")
    unknown = [item for item in wanted if item not in registry["sdks"]]
    if unknown:
        problems.append(f"Unknown SDK: {', '.join(unknown)}.")
    missing = [item for item in wanted if item in registry["sdks"] and item not in have]
    if missing:
        problems.append(f"No conformance adapter for {', '.join(missing)} yet. Adapters exist for {', '.join(have)}.")
    if ref and (len(wanted) != 1 or not BRANCH_RE.fullmatch(ref) or ".." in ref):
        problems.append("A ref needs exactly one SDK and must be a branch, tag or commit.")
    if problems:
        raise FactoryError(*problems)
    return [
        {
            "sdk": sdk,
            "repo": registry["sdks"][sdk]["upstream"] if source == "upstream" else fork_name(registry, owner, sdk),
            "ref": ref or "main",
        }
        for sdk in wanted
    ]


def load_scenarios(root: Path = SCENARIOS_DIR) -> list:
    return [load_yaml(path) for path in sorted(root.rglob("*.yaml"))]


def proofs(registry: dict, scenarios: list, *, root: Path = ADAPTERS_DIR) -> tuple:
    """One entry per scenario with a proof: the upstream commit where it must fail.

    Returns the entries and a note for each proof that cannot run yet.
    """
    have = adapter_sdks(root)
    entries, skipped = [], []
    for scenario in scenarios:
        proof = scenario.get("proof")
        if not proof:
            continue
        sid, sdk = scenario.get("id", "?"), proof.get("sdk", "")
        if sdk not in registry["sdks"]:
            raise FactoryError(f"{sid}: the proof names an unknown SDK, {sdk!r}.")
        if sdk not in have:
            skipped.append(f"{code(sid)}: no conformance adapter for {code(sdk)} yet, so its proof cannot run.")
            continue
        entries.append(
            {
                "id": sid,
                "sdk": sdk,
                "repo": registry["sdks"][sdk]["upstream"],
                "ref": proof["ref"],
                "note": proof.get("note", ""),
            }
        )
    return entries, skipped


def column(sdk: str, variant: str) -> str:
    return sdk if variant in ("", "default") else f"{sdk} ({variant})"


def proof_report(result, scenario: str, sdk: str, ref: str, note: str = "") -> tuple:
    """Markdown for one proof run, and whether the scenario failed there as it must."""
    lines = [f"### Proof: {code(scenario)} on {code(sdk)} at {code(ref[:12])}", ""]
    if note:
        lines += [note, ""]
    rows = []
    for variant in (result or {}).get("variants") or []:
        for item in variant.get("results") or []:
            if item.get("id") == scenario:
                why = ". ".join(item.get("reasons") or []) or "-"
                rows.append((column(sdk, variant.get("variant", "")), item.get("status", "?"), why))
    if not rows:
        lines.append("No result. The adapter did not finish, so read the job log.")
        return "\n".join(lines), False
    lines += ["| Client | Result | What the harness saw |", "|---|---|---|"]
    for name, status, why in rows:
        cell = why.replace("|", "\\|")
        lines.append(f"| {name} | {CELL.get(status, status)} | {cell} |")
    statuses = [status for _, status, _ in rows]
    caught = all(status in ("fail", "unsupported") for status in statuses)
    lines.append("")
    if caught:
        lines.append("The scenario fails on this commit, as it must. It catches the gap it describes.")
    else:
        lines.append("The scenario does not fail on this commit, so it cannot show it catches the gap. Fix the scenario or its proof.")
    return "\n".join(lines), caught


def marker(sdk: str, change_id: str) -> str:
    return f"<!-- factory-conformance:{sdk}:{change_id} -->"


def pinned(matrix: dict) -> str:
    parts = [
        f"{col['label']} {col.get('version') or '?'} at {code((col.get('ref') or '?')[:12])}"
        for col in matrix.get("columns") or []
    ]
    pin = matrix.get("api_pin") or ""
    return ", ".join(parts) + (f". API pin {code(pin[:12])}" if pin else "")


def issue_body(req: dict, matrix: dict, source: str) -> str:
    sdk, change = req["sdk"], req["change_id"]
    columns = list(req.get("columns") or [])
    columns += [c["label"] for c in matrix.get("columns") or [] if c["sdk"] in req.get("reference", [])]
    rows = {row["id"]: row for row in matrix.get("rows") or []}
    scenarios = req.get("scenarios") or []
    one = len(scenarios) == 1
    reference = ", ".join(code(item) for item in req.get("reference") or [])
    lines = [
        marker(sdk, change),
        f"{len(scenarios)} {code(change)} scenario{'' if one else 's'} pass{'es' if one else ''} in {reference} "
        f"and fail{'s' if one else ''} or cannot run in {code(sdk)}.",
        "",
        "| Scenario | " + " | ".join(columns) + " |",
        "|---|" + "---|" * len(columns),
    ]
    for scenario in scenarios:
        cells = (rows.get(scenario) or {}).get("cells") or {}
        values = [CELL.get(cells.get(col, "?"), cells.get(col, "?")) for col in columns]
        lines.append(f"| {code(scenario)} | " + " | ".join(values) + " |")
    lines += [
        "",
        f"Tested: {pinned(matrix)}.",
        "",
        f"The scenarios live in {code(CONFORMANCE + 'scenarios/')}. To port the change, check the form below "
        f"and add the `factory:propagate` label. To check a port branch, run the conformance workflow with "
        f"source `forks`, SDK {code(sdk)} and the branch as the ref. Close this issue as not planned if "
        f"{code(sdk)} should not get the change.",
        "",
    ]
    notes = "Conformance scenarios: " + ", ".join(code(s) for s in scenarios) + f". Reference: {reference}."
    return "\n".join(lines) + "\n" + issue_form(LANES["B"], source, change, sdk, notes, KIND)


def existing(gh, hub: str) -> dict:
    """Factory conformance issues by marker, newest first."""
    found = {}
    issues = gh.api(f"repos/{hub}/issues?state=all&labels={LABEL}&per_page=100", paginate=True) or []
    for issue in issues:
        if issue.get("pull_request"):
            continue
        hit = re.search(r"<!-- factory-conformance:[^ ]+ -->", issue.get("body") or "")
        if hit and hit.group(0) not in found:
            found[hit.group(0)] = issue
    return found


def file_issues(gh, hub: str, matrix: dict, *, dry_run: bool = True, cap: int = ISSUE_CAP) -> int:
    requests = matrix.get("port_requests") or []
    lines = ["### Conformance port requests", "", f"Dry run: {'yes' if dry_run else 'no'}.", ""]
    if not requests:
        summary("\n".join(lines + ["No port requests."]))
        return 0
    try:
        seen = existing(gh, hub)
    except ApiError as err:
        summary("\n".join(lines + [f"Could not list the `{LABEL}` issues (HTTP {err.status or '?'})."]))
        return 1
    failed, opened = False, 0
    for req in requests:
        sdk, change = req["sdk"], req["change_id"]
        name = f"{code(sdk)} {code(change)}"
        issue = seen.get(marker(sdk, change))
        if issue:
            link = f"[#{issue['number']}]({SERVER}/{hub}/issues/{issue['number']})"
            if issue.get("state") == "open":
                lines.append(f"- {name}: already open in {link}")
            elif issue.get("state_reason") == "not_planned":
                lines.append(f"- {name}: closed as not planned in {link}")
            else:
                lines.append(f"- {name}: {link} is closed, but the scenarios still fail. Reopen it or check the port.")
            continue
        try:
            source = code(normalize_source(req.get("source", "")).path)
        except FactoryError:
            lines.append(f"- {name}: the scenario source is not a pull request, commit, issue or tree. Fix `source` first.")
            failed = True
            continue
        if opened >= cap:
            lines.append(f"- {name}: waits for the next run (at most {cap} issues a run)")
            continue
        title = f"factory: conformance: port {change} to {sdk}"
        opened += 1
        if dry_run:
            lines.append(f"- {name}: would open {code(title)}")
            continue
        try:
            made = gh.api(
                f"repos/{hub}/issues",
                method="POST",
                fields=[("title", title), ("body", issue_body(req, matrix, source)), ("labels[]", LABEL)],
            )
            lines.append(f"- {name}: opened [#{made['number']}]({SERVER}/{hub}/issues/{made['number']})")
        except ApiError as err:
            lines.append(f"- {name}: could not open an issue (HTTP {err.status or '?'})")
            failed = True
    summary("\n".join(lines))
    return 1 if failed else 0


def parse_changes(text: str) -> list:
    """(status, path) pairs from `git diff --name-status --no-renames`."""
    changes = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0]:
            changes.append((parts[0][0], parts[1]))
    return changes


def is_bot(login: str, kind: str = "") -> bool:
    return kind == "Bot" or login in (BOT_LOGIN, "Copilot") or login.endswith("[bot]")


def guard(changes: list, author: str, author_type: str = "") -> list:
    """Problems with a pull request's changes to the conformance suite."""
    problems = []
    if is_bot(author, author_type):
        touched = [path for _, path in changes if path.startswith(PROTECTED)]
        if touched:
            problems.append(
                "Agents may not change the conformance scenarios or the schema: "
                + ", ".join(code(p) for p in touched)
                + ". A maintainer writes them."
            )
    edited = lambda prefix: [p for s, p in changes if s in ("M", "D") and p.startswith(prefix)]  # noqa: E731
    if edited(ADAPTERS) and edited(PROTECTED):
        problems.append(
            "This PR edits an existing adapter and an existing scenario or the schema together. "
            "Split it, so a test change and the code it judges get separate reviews."
        )
    return problems


def output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    else:
        print(f"{name}={value}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Conformance glue for the SDK factory.")
    sub = parser.add_subparsers(dest="command", required=True)
    picked = sub.add_parser("targets", help="write the run matrix")
    picked.add_argument("--source", default="upstream")
    picked.add_argument("--sdk", default="")
    picked.add_argument("--ref", default="")
    sub.add_parser("proofs", help="write the proof matrix")
    reported = sub.add_parser("proof-report", help="summarize one proof run")
    reported.add_argument("--result", type=Path, required=True)
    reported.add_argument("--id", required=True)
    reported.add_argument("--sdk", required=True)
    reported.add_argument("--ref", required=True)
    reported.add_argument("--note", default="")
    filed = sub.add_parser("issues", help="open an issue for each port request")
    filed.add_argument("--matrix", type=Path, required=True)
    filed.add_argument("--dry-run", default="true")
    filed.add_argument("--source", default="upstream")
    filed.add_argument("--ref", default="")
    filed.add_argument("--only", default="")
    filed.add_argument("--sdk", default="")
    checked = sub.add_parser("guard", help="check a PR's changes, read from stdin")
    checked.add_argument("--author", required=True)
    checked.add_argument("--author-type", default="")
    args = parser.parse_args(argv)

    try:
        if args.command == "targets":
            owner = os.environ.get("GITHUB_REPOSITORY", "").partition("/")[0]
            entries = targets(load_registry(), owner, source=args.source, sdks=args.sdk, ref=args.ref.strip())
            output("matrix", json.dumps({"include": entries}, separators=(",", ":")))
            summary("Conformance targets: " + ", ".join(f"{e['sdk']} at {code(e['repo'] + '@' + e['ref'])}" for e in entries))
            return 0
        if args.command == "proofs":
            entries, skipped = proofs(load_registry(), load_scenarios())
            output("proofs", json.dumps({"include": entries}, separators=(",", ":")))
            output("count", str(len(entries)))
            picked = [f"{code(e['id'])} on {code(e['sdk'])} at {code(e['ref'][:8])}" for e in entries]
            summary("\n".join([f"Proofs: {', '.join(picked) or 'none'}."] + [f"- {note}" for note in skipped]))
            return 0
        if args.command == "proof-report":
            result = json.loads(args.result.read_text()) if args.result.is_file() else None
            text, caught = proof_report(result, args.id, args.sdk, args.ref, args.note)
            summary(text)
            return 0 if caught else 1
        if args.command == "issues":
            if args.source != "upstream" or args.ref.strip() or args.only.strip() or args.sdk.strip():
                summary("Port requests are filed only from full runs on upstream main.")
                return 0
            matrix = json.loads(args.matrix.read_text())
            hub = os.environ["GITHUB_REPOSITORY"]
            return file_issues(GitHub(), hub, matrix, dry_run=args.dry_run.lower() != "false")
        problems = guard(parse_changes(sys.stdin.read()), args.author, args.author_type)
        for problem in problems:
            print(f"::error::{problem}")
        if not problems:
            print("The conformance guard found no problems.")
        return 1 if problems else 0
    except FactoryError as err:
        for problem in err.problems:
            print(f"::error::{problem}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

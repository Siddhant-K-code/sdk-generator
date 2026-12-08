#!/usr/bin/env python3
"""Check every SDK's pinned copy of the shared conformance files.

Some packs share their cases and reference code through one upstream repo. For
merge-equivalent-checks that is openfga/language: the cases file, the Go
Resolve module and the JS Resolve code. Each SDK pins them by commit: a
Makefile variable for the cases, and go.mod or a second Makefile variable for
Resolve. Each SDK's CI checks its own copy against its own pin. Nothing checks
the SDKs against each other. This script does, for every `pass` commit in a
pack's proof list:

  check   Read each pin and copy from the fork, compare the copy with the
          upstream file at the pin, and write one table to the run summary.
          Fails when a copy differs from its pin or a pin can't be read. SDKs
          that test different case files, and pins not on upstream main yet,
          are warnings: both are normal while the PRs merge in order.
          --strict turns them into failures.

The check reads through the GitHub API. It runs no SDK code and posts nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory_lib import (  # noqa: E402
    ACCEPTANCE_DIR,
    CHANGE_ID_RE,
    SERVER,
    ApiError,
    FactoryError,
    GitHub,
    code,
    fork_name,
    load_pack,
    load_registry,
    summary,
)

NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PATH = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*")
VAR = re.compile(r"[A-Z][A-Z0-9_]*")
SHA = re.compile(r"[0-9a-f]{7,40}")
PSEUDO = re.compile(r"\d{14}-([0-9a-f]{12})(?:\+incompatible)?$")
RAW = {"Accept": "application/vnd.github.raw"}


class Pins:
    """Reads files through the API and remembers what it read."""

    def __init__(self, gh, upstream: str):
        self.gh = gh
        self.upstream = upstream
        self.cache = {}

    def _get(self, key, fn):
        if key not in self.cache:
            self.cache[key] = fn()
        return self.cache[key]

    def text(self, repo: str, path: str, ref: str) -> str | None:
        """A file's text, or None when the commit has no such file."""
        def read():
            try:
                return self.gh.api(f"repos/{repo}/contents/{path}?ref={ref}", headers=RAW, raw=True)
            except ApiError as err:
                if err.status == 404:
                    return None
                raise
        return self._get(("text", repo, path, ref), read)

    def listing(self, repo: str, path: str, ref: str) -> dict:
        """Entry name to (type, git object id) for one directory."""
        def read():
            items = self.gh.api(f"repos/{repo}/contents/{path}?ref={ref}")
            if not isinstance(items, list):
                raise FactoryError(f"{repo}/{path} is not a directory at {ref[:7]}.")
            return {item["name"]: (item["type"], item["sha"]) for item in items}
        return self._get(("dir", repo, path, ref), read)

    def commit(self, ref: str) -> str:
        """The upstream commit a pin names, as a full SHA."""
        return self._get(("commit", ref), lambda: self.gh.api(f"repos/{self.upstream}/commits/{ref}")["sha"])

    def on_main(self, sha: str) -> bool:
        def read():
            status = self.gh.api(f"repos/{self.upstream}/compare/main...{sha}?per_page=1")["status"]
            return status in ("identical", "behind")
        return self._get(("main", sha), read)


def make_var(makefile: str, name: str) -> str | None:
    found = re.search(rf"^{re.escape(name)}\s*[?:]?=\s*(\S+)\s*$", makefile or "", re.M)
    return found.group(1) if found else None


def go_pin(gomod: str, module: str) -> tuple:
    """(version, commit or tag) that go.mod requires for module. Raises if it is replaced."""
    if re.search(rf"^\s*(replace\s+)?{re.escape(module)}(\s+\S+)?\s*=>", gomod or "", re.M):
        raise FactoryError(f"go.mod replaces {module}, so the pin is not used.")
    found = re.search(rf"^\s*(?:require\s+)?{re.escape(module)}\s+(v\S+)", gomod or "", re.M)
    if not found:
        return None, None
    version = found.group(1)
    pseudo = PSEUDO.search(version)
    if pseudo:
        return version, pseudo.group(1)
    parts = module.split("/")
    return version, "/".join(parts[3:] + [version])


def case_count(text: str) -> int | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    cases = data.get("cases") if isinstance(data, dict) else data
    return len(cases) if isinstance(cases, list) else None


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def config(pack: dict, change: str) -> dict | None:
    """The pack's pins section, checked. None when the pack has none."""
    pins = pack.get("pins")
    if pins is None:
        return None
    where = f"{change}: pins"
    if not isinstance(pins, dict) or not NAME.fullmatch(str(pins.get("upstream") or "")):
        raise FactoryError(f"{where} needs an upstream repo.")
    if not PATH.fullmatch(str(pins.get("cases") or "")) or not VAR.fullmatch(str(pins.get("ref_var") or "")):
        raise FactoryError(f"{where} needs the upstream cases path and the Makefile variable that pins it.")
    sdks = pins.get("sdks")
    if not isinstance(sdks, dict) or not sdks:
        raise FactoryError(f"{where} needs at least one SDK.")
    for sdk, entry in sdks.items():
        if not isinstance(entry, dict) or not PATH.fullmatch(str(entry.get("cases") or "")):
            raise FactoryError(f"{where}.{sdk} needs the SDK's cases path.")
        resolve = entry.get("resolve")
        if resolve is None:
            continue
        module = isinstance(resolve, dict) and PATH.fullmatch(str(resolve.get("module") or ""))
        copied = isinstance(resolve, dict) and all(PATH.fullmatch(str(resolve.get(k) or "")) for k in ("copy", "from")) \
            and VAR.fullmatch(str(resolve.get("var") or ""))
        if not (module or copied):
            raise FactoryError(f"{where}.{sdk}.resolve needs a Go module, or copy, from and var.")
    return pins


def targets(registry: dict, owner: str, change_id: str = "", root: Path = ACCEPTANCE_DIR) -> list:
    """(change, pins, sdk, fork, ref, label) for every pass entry whose SDK has pins."""
    if change_id and not CHANGE_ID_RE.fullmatch(change_id):
        raise FactoryError("The change id is not valid.")
    names = [change_id] if change_id else sorted(p.parent.name for p in root.glob("*/pack.yaml"))
    found = []
    for change in names:
        pack = load_pack(change, root) or {}
        pins = config(pack, change)
        if pins is None:
            if change_id:
                raise FactoryError(f"The pack {change} has no pins section.")
            continue
        seen = set()
        for entry in pack.get("proof") or []:
            if not isinstance(entry, dict) or entry.get("expect") != "pass" or entry.get("sdk") not in pins["sdks"]:
                continue
            sdk, ref = entry["sdk"], str(entry.get("ref") or "")
            if sdk not in registry["sdks"] or not re.fullmatch(r"[0-9a-f]{40}", ref) or (sdk, ref) in seen:
                continue
            seen.add((sdk, ref))
            found.append({"change_id": change, "pins": pins, "sdk": sdk, "repo": fork_name(registry, owner, sdk),
                          "ref": ref, "label": " ".join(str(entry.get("label") or "").split())[:120]})
    return found


def check_one(reader: Pins, target: dict) -> list:
    """One row per pin: kind, where, pin, full commit, matches, note, problem."""
    pins, sdk, repo, ref = target["pins"], target["sdk"], target["repo"], target["ref"]
    entry = pins["sdks"][sdk]
    rows = []

    def row(kind, where, pin, sha="", matches="", note="", problem="", content=""):
        rows.append({"kind": kind, "where": where, "pin": pin, "sha": sha, "matches": matches,
                     "note": note, "problem": problem, "content": content})

    makefile = reader.text(repo, "Makefile", ref) or ""
    pin = make_var(makefile, pins["ref_var"])
    where = f"Makefile {pins['ref_var']}"
    if not pin or not SHA.fullmatch(pin):
        row("cases", where, pin or "", problem="no commit pin")
    else:
        sha = reader.commit(pin)
        theirs = reader.text(pins["upstream"], pins["cases"], sha)
        ours = reader.text(repo, entry["cases"], ref)
        if theirs is None or ours is None:
            missing = f"{pins['upstream']}/{pins['cases']}" if theirs is None else entry["cases"]
            row("cases", where, pin, sha, "no", problem=f"{missing} is missing")
        else:
            count = case_count(ours)
            note = f"{count} cases, file {digest(ours)}" if count is not None else f"file {digest(ours)}"
            same = ours == theirs
            row("cases", where, pin, sha, "yes" if same else "no", note,
                "" if same else f"{entry['cases']} differs from the pin", digest(ours))

    resolve = entry.get("resolve")
    if not resolve:
        return rows
    if resolve.get("module"):
        module = resolve["module"]
        gomod = reader.text(repo, "go.mod", ref) or ""
        try:
            version, pin = go_pin(gomod, module)
        except FactoryError as err:
            row("resolve", "go.mod", "", problem=str(err))
            return rows
        if not pin:
            row("resolve", "go.mod", "", problem=f"go.mod does not require {module}")
            return rows
        sha = reader.commit(pin)
        gosum = reader.text(repo, "go.sum", ref) or ""
        listed = f"{module} {version} h1:" in gosum
        row("resolve", "go.mod", pin, sha, "go.sum" if listed else "no", f"Go module {version}",
            "" if listed else f"go.sum has no hash for {module} {version}")
        return rows
    where = f"Makefile {resolve['var']}"
    pin = make_var(makefile, resolve["var"])
    if not pin or not SHA.fullmatch(pin):
        row("resolve", where, pin or "", problem="no commit pin")
        return rows
    sha = reader.commit(pin)
    skip = set(resolve.get("skip") or [])
    theirs = {k: v for k, v in reader.listing(pins["upstream"], resolve["from"], sha).items() if k not in skip}
    ours = {k: v for k, v in reader.listing(repo, resolve["copy"], ref).items() if k not in skip}
    differ = sorted(set(theirs) ^ set(ours) | {k for k in set(theirs) & set(ours) if theirs[k] != ours[k]})
    row("resolve", where, pin, sha, "no" if differ else "yes", f"{len(ours)} files in {resolve['copy']}",
        f"{resolve['copy']} differs from the pin: {', '.join(differ[:5])}" if differ else "")
    return rows


def link(repo: str, sha: str) -> str:
    return f"[{code(sha[:7])}]({SERVER}/{repo}/commit/{sha})"


def render(change: str, upstream: str, results: list) -> tuple:
    """(Markdown, problems, warnings) for one pack."""
    problems, warnings = [], []
    lines = [
        f"### Pins: {code(change)}",
        "",
        f"Shared files come from {code(upstream)}. Each row is one pin in one SDK commit.",
        "",
        "| SDK | Commit | Pin | Where | Upstream commit | Copy matches | On main | Note |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    off_main = []
    for target, rows in results:
        for item in rows:
            on_main = ""
            if item["sha"]:
                on_main = "yes" if item["on_main"] else "**no**"
                if not item["on_main"]:
                    off_main.append(f"{target['sdk']} {item['kind']} {item['sha'][:7]}")
            if item["problem"]:
                problems.append(f"{target['sdk']} {target['ref'][:7]} {item['kind']}: {item['problem']}")
            matches = item["matches"] if item["matches"] in ("yes", "go.sum", "") else f"**{item['matches']}**"
            lines.append(
                f"| {target['sdk']} | {link(target['repo'], target['ref'])} | {item['kind']} | {code(item['where'])} "
                f"| {link(upstream, item['sha']) if item['sha'] else code(item['pin']) or 'none'} | {matches} "
                f"| {on_main} | {code(item['note']) if item['note'] else ''} |"
            )
    files = {}
    for target, rows in results:
        for item in rows:
            if item["kind"] == "cases" and item["content"]:
                files.setdefault(item["content"], (item["note"], []))[1].append(target["sdk"])
    if len(files) > 1:
        parts = [f"{code(note)} ({', '.join(sdks)})" for note, sdks in files.values()]
        warnings.append(f"The SDKs test {len(files)} different case files: {'; '.join(parts)}.")
    if off_main:
        warnings.append(f"{len(off_main)} pins are not on {code(upstream)} main yet: {', '.join(code(p) for p in off_main)}.")
    copies = sum(1 for _, rows in results for item in rows if item["matches"] in ("yes", "go.sum"))
    total = sum(len(rows) for _, rows in results)
    lines += ["", f"{copies} of {total} copies match their pins."]
    lines += [f"- Warning: {text}" for text in warnings]
    lines += [f"- Problem: {text}" for text in problems]
    return "\n".join(lines), problems, warnings


def check(gh, registry: dict, owner: str, change_id: str = "", root: Path = ACCEPTANCE_DIR, strict: bool = False) -> int:
    found = targets(registry, owner, change_id, root)
    if not found:
        summary("No pack has a pins section with a `pass` proof entry.")
        return 0
    failed = False
    for change in dict.fromkeys(t["change_id"] for t in found):
        mine = [t for t in found if t["change_id"] == change]
        upstream = mine[0]["pins"]["upstream"]
        reader = Pins(gh, upstream)
        results = []
        for target in mine:
            try:
                rows = check_one(reader, target)
                for item in rows:
                    item["on_main"] = reader.on_main(item["sha"]) if item["sha"] else None
            except (ApiError, FactoryError) as err:
                rows = [{"kind": "read", "where": "", "pin": "", "sha": "", "matches": "no", "note": "",
                         "problem": f"could not read the pins ({err})", "content": "", "on_main": None}]
            results.append((target, rows))
        text, problems, warnings = render(change, upstream, results)
        summary(text)
        failed = failed or bool(problems) or (strict and bool(warnings))
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check every SDK's pinned copy of the shared conformance files.")
    sub = parser.add_subparsers(dest="command", required=True)
    checked = sub.add_parser("check", help="Write the pins table to the run summary")
    checked.add_argument("--change-id", default="", help="Only this pack (default: every pack with a pins section)")
    checked.add_argument("--strict", action="store_true", help="Fail on different case files and pins off main")
    args = parser.parse_args(argv)

    owner = os.environ.get("GITHUB_REPOSITORY", "").partition("/")[0]
    try:
        if not owner:
            raise FactoryError("GITHUB_REPOSITORY is not set.")
        return check(GitHub(), load_registry(), owner, args.change_id.strip(), strict=args.strict)
    except (FactoryError, ApiError, subprocess.CalledProcessError) as err:
        print(f"::error::{err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

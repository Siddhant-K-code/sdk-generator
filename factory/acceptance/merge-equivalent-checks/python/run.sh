#!/usr/bin/env bash
# Usage: run.sh <openfga-python-sdk checkout>
# Copies the acceptance test and one shared case set to
# test/factory_acceptance/ (replacing anything there) and runs them with the
# SDK's native runner (uv + pytest). FACTORY_CASE_SET picks the set in
# ../cases/ (default language-main).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
cases="$here/../cases/${FACTORY_CASE_SET:-language-main}.json"
dest="$sdk/test/factory_acceptance"

test -f "$cases" || { echo "no case set: $cases" >&2; exit 2; }
rm -rf "$dest"
mkdir -p "$dest"
: > "$dest/__init__.py"
cp "$here/merge_equivalent_checks_acceptance_test.py" "$dest/"
cp "$cases" "$dest/equivalent-checks-cases.json"

cd "$sdk"
# -o addopts= drops the repository's coverage flags for this focused run.
exec uv run --frozen pytest -o addopts= -p no:cacheprovider -q -rf test/factory_acceptance/

#!/usr/bin/env bash
# Usage: run.sh <openfga-go-sdk checkout>
# Copies the acceptance test and one shared case set to
# factoryacceptance/mergeequivalentchecks/ (replacing anything there) and runs
# them with go test. FACTORY_CASE_SET picks the set in ../cases/ (default
# language-main).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
cases="$here/../cases/${FACTORY_CASE_SET:-language-main}.json"
dest="$sdk/factoryacceptance/mergeequivalentchecks"

test -f "$cases" || { echo "no case set: $cases" >&2; exit 2; }
rm -rf "$dest"
mkdir -p "$dest"
cp "$here/mergeequivalentchecks_acceptance_test.go" "$dest/"
cp "$cases" "$dest/equivalent-checks-cases.json"

cd "$sdk"
exec go test -count=1 -v ./factoryacceptance/mergeequivalentchecks/

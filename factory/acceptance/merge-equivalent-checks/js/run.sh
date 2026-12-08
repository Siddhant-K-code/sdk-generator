#!/usr/bin/env bash
# Usage: run.sh <js-sdk checkout>
# Builds the SDK, copies the acceptance test and one shared case set to
# factory_acceptance/ (replacing anything there) and runs them with node --test
# against dist/. FACTORY_CASE_SET picks the set in ../cases/ (default
# language-main).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
cases="$here/../cases/${FACTORY_CASE_SET:-language-main}.json"
dest="$sdk/factory_acceptance"

test -f "$cases" || { echo "no case set: $cases" >&2; exit 2; }
rm -rf "$dest"
mkdir -p "$dest"
cp "$here/merge_equivalent_checks.acceptance.test.mjs" "$dest/"
cp "$cases" "$dest/equivalent-checks-cases.json"

cd "$sdk"
test -d node_modules || npm ci --no-audit --no-fund
npm run build --silent
exec node --test --test-reporter=spec factory_acceptance/merge_equivalent_checks.acceptance.test.mjs

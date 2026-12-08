#!/usr/bin/env bash
# Usage: run.sh <dotnet-sdk checkout>
# Copies the acceptance test and one shared case set to
# src/OpenFga.Sdk.Test/FactoryAcceptance/ (replacing anything there) and runs
# them with `dotnet test` for one target framework: DOTNET_TEST_FRAMEWORK,
# default net8.0. FACTORY_CASE_SET picks the set in ../cases/ (default
# language-main).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
cases="$here/../cases/${FACTORY_CASE_SET:-language-main}.json"
dest="$sdk/src/OpenFga.Sdk.Test/FactoryAcceptance"

test -f "$cases" || { echo "no case set: $cases" >&2; exit 2; }
rm -rf "$dest"
mkdir -p "$dest"
cp "$here/MergeEquivalentChecksAcceptanceTests.cs" "$dest/"
cp "$cases" "$dest/equivalent-checks-cases.json"
export FACTORY_CASES_FILE="$dest/equivalent-checks-cases.json"

cd "$sdk"
exec dotnet test src/OpenFga.Sdk.Test/OpenFga.Sdk.Test.csproj \
  -f "${DOTNET_TEST_FRAMEWORK:-net8.0}" \
  --filter "FullyQualifiedName~OpenFga.Sdk.Test.FactoryAcceptance" \
  --logger "console;verbosity=normal"

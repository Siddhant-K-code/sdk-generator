#!/usr/bin/env bash
# Usage: run.sh <java-sdk checkout>
# Copies the acceptance test and one shared case set to
# src/test/java/dev/openfga/sdk/factoryacceptance/ (replacing anything there)
# and runs them with the SDK's native runner (Gradle wrapper). Uses the JDK
# from JAVA_HOME (the SDK targets Java 17+). FACTORY_CASE_SET picks the set in
# ../cases/ (default language-main).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
cases="$here/../cases/${FACTORY_CASE_SET:-language-main}.json"
dest="$sdk/src/test/java/dev/openfga/sdk/factoryacceptance"

test -f "$cases" || { echo "no case set: $cases" >&2; exit 2; }
rm -rf "$dest"
mkdir -p "$dest"
cp "$here/MergeEquivalentChecksAcceptanceTest.java" "$dest/"
cp "$cases" "$dest/equivalent-checks-cases.json"

cd "$sdk"
exec ./gradlew --no-daemon --console=plain test --tests 'dev.openfga.sdk.factoryacceptance.*' -i

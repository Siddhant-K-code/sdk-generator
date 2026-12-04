#!/usr/bin/env bash
# Usage: run.sh <openfga-go-sdk checkout>
# Copies the adapter to factoryconformance/adapter/ (replacing anything there),
# builds it against the checkout and serves the conformance protocol.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"
dest="$sdk/factoryconformance/adapter"

rm -rf "$dest"
mkdir -p "$dest"
cp "$here/main.go" "$dest/"

cd "$sdk"
bin="$(mktemp -d)/adapter"
go build -o "$bin" ./factoryconformance/adapter/
exec "$bin"

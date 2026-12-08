#!/usr/bin/env bash
# Usage: run.sh <openfga/js-sdk checkout>
# Builds the checkout when dist/ is missing, then serves the conformance
# protocol against the built SDK.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"

if [ ! -f "$sdk/dist/index.js" ]; then
  (cd "$sdk" && npm ci --no-audit --no-fund --ignore-scripts && npm run build) >&2
fi
exec node "$here/adapter.cjs" "$sdk"

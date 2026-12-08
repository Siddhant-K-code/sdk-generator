#!/usr/bin/env bash
# Usage: run.sh <openfga-python-sdk checkout>
# Serves the conformance protocol with the checkout's own locked environment.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sdk="$(cd "${1:?usage: run.sh <sdk-checkout-dir>}" && pwd)"

cd "$sdk"
exec uv run --frozen python -u "$here/adapter.py"

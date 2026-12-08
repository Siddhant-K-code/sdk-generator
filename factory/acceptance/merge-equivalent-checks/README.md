# Acceptance pack: merge equivalent checks (`merge_equivalent_checks`)

This pack holds black-box acceptance tests for the BatchCheck option that
merges equivalent checks (RFC `openfga/rfcs/pull/40`). Python shipped it in
`openfga/python-sdk/pull/334`. Go (`openfga/go-sdk/pull/417`) and JS
(`openfga/js-sdk/pull/522`) have open PRs. Java and .NET have none yet.
[`contract.md`](contract.md) defines the option per SDK, the cases and the
comparison rules.

The cases come from `openfga/language`, so every SDK is judged by the same
oracle that the RFC names. The pack adds the parts the shared file cannot
express: option off, the model read count and the read failures.

The SDK change is written elsewhere. These files only judge it. **An agent
that implements the change must never edit this directory or the copied test
paths.**

## Layout

| Path | Copied into the SDK checkout at | Native runner |
|---|---|---|
| `python/merge_equivalent_checks_acceptance_test.py` | `test/factory_acceptance/` (plus `__init__.py`) | `uv run --frozen pytest -o addopts= -p no:cacheprovider -q -rf test/factory_acceptance/` |
| `go/mergeequivalentchecks_acceptance_test.go` | `factoryacceptance/mergeequivalentchecks/` | `go test -count=1 -v ./factoryacceptance/mergeequivalentchecks/` |
| `js/merge_equivalent_checks.acceptance.test.mjs` | `factory_acceptance/` | `npm run build`, then `node --test` against `dist/` |
| `java/MergeEquivalentChecksAcceptanceTest.java` | `src/test/java/dev/openfga/sdk/factoryacceptance/` | `./gradlew test --tests 'dev.openfga.sdk.factoryacceptance.*'` |
| `dotnet/MergeEquivalentChecksAcceptanceTests.cs` | `src/OpenFga.Sdk.Test/FactoryAcceptance/` | `dotnet test src/OpenFga.Sdk.Test/OpenFga.Sdk.Test.csproj -f $DOTNET_TEST_FRAMEWORK --filter FullyQualifiedName~OpenFga.Sdk.Test.FactoryAcceptance` |
| `cases/language-main.json` | next to the test, as `equivalent-checks-cases.json` | |
| `cases/language-pr-752.json` | the same, when `FACTORY_CASE_SET=language-pr-752` | |

Each test uses only the SDK's public client and a local HTTP server. It needs
no network access beyond loopback and no secrets.

## `run.sh` contract

```sh
FACTORY_CASE_SET=language-main <lang>/run.sh <sdk-checkout-dir>
```

- Deletes and recreates the fixed test directory in the checkout, then copies
  in the test file and the chosen case set. Any copy that a PR placed there is
  replaced.
- Runs only these tests with the SDK's native runner.
- Exits `0` only if every case passes. Otherwise it exits non-zero.
- Leaves the copied files in the checkout, so use a **disposable checkout**.

Environment:

- `FACTORY_CASE_SET`: a file name in `cases/` without `.json`. Default
  `language-main`.
- Python: `uv` on `PATH`.
- Go: the toolchain in the SDK's `go.mod`.
- JS: Node 24 or newer. The runner runs `npm ci` if `node_modules` is missing.
- Java: `JAVA_HOME` set to JDK 17 or newer.
- .NET: `dotnet` on `PATH`, with the .NET 8 and 9 SDKs (the test project
  targets both). `DOTNET_TEST_FRAMEWORK` defaults to `net8.0`. The registry
  sets `net9.0` for the verify job and the proof.

## The two case sets

The SDKs do not agree on which cases they run.

| Case set | Source | Cases | Pinned by |
|---|---|---|---|
| `language-main` | `openfga/language` main at `752111132263`, unchanged at `95d672369581` | 68 | Python (`LANGUAGE_REF` `41f7834`) and `openfga/language/pull/753` (head `c9b7068`) |
| `language-pr-752` | `openfga/language/pull/752` head `2d116b06a16d`, the same file as the earlier head `ca93402dfd71` | 71 | Go (`2d116b0`) and JS (`86e53d9`, an earlier commit of the same PR with the same file) |

The 3 extra cases are `does not merge null and false`, `merges context with a
value 100 levels deep` and `does not merge context with a value 101 levels
deep`. They are not on `language` main yet. The released Python SDK passes
them too.

To refresh a set, copy the file from a pinned commit and keep the bytes:

```sh
gh api "repos/openfga/language/contents/tests/data/equivalent-checks-cases.json?ref=<full sha>" \
  -H "Accept: application/vnd.github.raw" > cases/<name>.json
```

Then add the name to `case_sets` in `pack.yaml`.

## Pins

The upstream PRs now share more than the cases. Resolve, the code that decides
which checks are equal, lives in `openfga/language` too, and every SDK pins
what it copies by commit:

| SDK | Cases | Resolve |
|---|---|---|
| Python | `test/data/equivalent-checks-cases.json` at Makefile `LANGUAGE_REF` | its own code |
| Go | `client/testdata/equivalent-checks-cases.json` at Makefile `LANGUAGE_REF` | the module `github.com/openfga/language/pkg/go/utils/equivalentchecks`, pinned in `go.mod` |
| JS | `tests/data/equivalent-checks-cases.json` at Makefile `LANGUAGE_REF` | a copy of `pkg/js/util/equivalent-checks` in `internal/equivalent-checks` at Makefile `EQUIVALENT_CHECKS_REF` |

Each SDK's CI checks its own copy against its own pin (`make
check-equivalent-checks-cases`, and `make check-equivalent-checks-copy` for
JS). Nothing checks the SDKs against each other. The `pins` section of
`pack.yaml` describes the layout above, and `factory_pins.py` checks every
`pass` commit in the proof list:

- every copy matches the upstream file at its pin, byte for byte (Go: `go.sum`
  has the module's hash, and `go.mod` does not replace it)
- which case file each SDK tests, by count and hash
- whether each pin is on `openfga/language` main yet

A copy that differs from its pin fails the check. Different case files and
pins off main are warnings, because both are normal while the PRs merge in
order. `--strict` makes them failures, for after the merge.

On 8 December 2026 every copy matched its pin, and the check gave two
warnings. Python tests 68 cases and Go and JS test 71. Four pins are not on
`openfga/language` main yet: Go's cases and Resolve (`2d116b0`) and JS's
cases (`86e53d9`) and Resolve (`c9b7068`). Three SDKs pin three different
commits for two case files.

## Using this in a verify job

1. Check out the PR **base** in a disposable directory and run `run.sh`. The
   expected result is that `off-unchanged` passes and every change case fails
   with `option missing`. If the base does not match, the pack or the base is
   wrong, so stop.
2. Check out the PR **head** in a fresh directory and run `run.sh`. Every
   case must pass.
3. Reject the PR if it touches the fixed test paths above. Also reject it if
   it changes test configuration that could skip or alter these tests.
4. Run the SDK's own native test suite on the head as a separate step.

## Proof

`pack.yaml` lists a `proof`: commits in the factory's forks with the result
each must give. The workflow `factory-pack-proof.yml` runs every entry with
every case set and writes one table to the run summary. It runs on pull
requests that change `factory/acceptance/` and on demand. It needs no
secrets and posts nothing.

The upstream PR heads are mirrored into the forks as branches, so the proof
does not depend on the upstream PRs staying open:

| Fork branch | Commit | Upstream |
|---|---|---|
| `openfga-go-sdk` `upstream-pr/go-sdk-417` | `9e43d2c6c2f5` | `openfga/go-sdk/pull/417` head |
| `openfga-go-sdk` `upstream-pr/go-sdk-419` | `866cfe8e4183` | `openfga/go-sdk/pull/419` head, the base of 417 |
| `js-sdk` `upstream-pr/js-sdk-522` | `23e8e62f40b7` | `openfga/js-sdk/pull/522` head |
| `js-sdk` `upstream-pr/js-sdk-523` | `6caddee8ac5c` | `openfga/js-sdk/pull/523` head, the base of 522 |
| `language` `upstream-pr/language-752` | `2d116b06a16d` | `openfga/language/pull/752` head |
| `language` `upstream-pr/language-753` | `c9b70680dd9c` | `openfga/language/pull/753` head |

When an upstream PR moves, the old head stays in the fork as
`upstream-pr-archive/<repo>-<number>-<sha7>`, so older runs stay
reproducible. The heads above are from 8 December 2026. Python needs no
mirror: the fork's main contains the merged PR and its base.

## Evidence

Run on macOS with Python 3.13.15 (uv 0.12.3), Go with the toolchain each
`go.mod` names (`GOTOOLCHAIN=auto`), Node 26.10.0, OpenJDK 21.0.12 and the
.NET 9.0.321 SDK running `net8.0` (`net9.0` for .NET on `language-pr-752`).
Cells marked CI come from the first proof run instead.

| SDK | Commit | `language-main` | `language-pr-752` |
|---|---|---|---|
| Python | fork main `41179df` (released) | pass, 281 tests (async and sync) | pass, 293 tests |
| Python | `60caaa5`, base of python-sdk#334 | fail: 137 passed (`off-unchanged` and the file check), 144 failed, every one `option missing` | CI: 143 passed, 150 failed, every one `option missing` |
| Go | `9e43d2c`, go-sdk#417 head (8 Dec) | pass, 143 subtests | pass, 149 subtests |
| Go | `866cfe8`, go-sdk#417 base (8 Dec) | fail: `off-unchanged` passes, the 5 change groups fail with `option missing` | CI: the same |
| Go | fork main `99c5068` | fail: `off-unchanged` passes, the 5 change groups fail with `option missing` | the same |
| JS | `23e8e62`, js-sdk#522 head (8 Dec) | pass, 141 tests | pass, 147 tests |
| JS | fork main `31ddddef` | fail: 69 passed, 72 failed with `option missing` | fail: 72 passed, 75 failed |
| Java | fork main `98755a6` | fail: 141 tests, 72 failed, every one `option missing` | CI: 147 tests, 75 failed, every one `option missing` |
| .NET | fork main `9451acc` | fail: 141 tests, 69 passed, 72 failed, every one `option missing` | fail: 147 tests, 70 passed, 77 failed: 75 `option missing`, and `off-unchanged` for the two deep-context cases (see `contract.md`) |

The proof workflow runs the exact `proof` commits, which use the PR bases for
Go and JS. Its run summary is the full matrix.

`base-fail` means the run failed and printed `option missing` somewhere. It
does not check that every failure is the missing option. The first proof run
showed .NET on `language-pr-752` as expected while the .NET test could not
parse that file (System.Text.Json stops at depth 64): two tests that do not
read it still printed the text. Reading the counts in the logs caught it.
Check the counts by hand when an SDK or a case set first joins the proof.

CI on the two proof bases that the table does not cover, on both case sets:
Go `fba89d0` passed `off-unchanged` and failed the 5 change groups with
`option missing`. JS `6caddee` ran 141 and 147 tests and failed 72 and 75,
every one `option missing`.

**Not covered:** .NET `netcoreapp3.1` and `net48`, Python interpreters other
than 3.13, and the RFC rules listed as out of scope in `contract.md`.

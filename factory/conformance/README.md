# SDK conformance

One set of behavior scenarios, run against every SDK through a small adapter.
A scenario says what an SDK must do on the wire: the token request it sends,
when it reuses a token, how long it waits after a 429. The harness plays the
token endpoint and the API, drives the SDK through its adapter and checks what
arrived.

The SDKs stay idiomatic. A scenario checks behavior a user can observe, never
names or signatures, so each adapter maps it onto the SDK's own API.

## Why the factory needs it

Each acceptance pack proves one port. Conformance shows where the SDKs differ
before anyone opens an issue, and it gives every port the same test:

- A settled scenario that passes in one SDK and fails or cannot run in another
  becomes a port request: a `factory:conformance` issue in the lane B form.
  Add `factory:propagate` and the router starts the port.
- A pending scenario records an open question. Mixed results show up as drift
  for maintainers to decide, and never open an issue.
- The port worker cannot edit the scenarios, the schema or the adapters it is
  judged by. See [The guard](#the-guard).

## Layout

| Path | What it holds |
|---|---|
| `scenarios/<family>/<name>.yaml` | One behavior. `decision: settled` or `pending`, with the open question |
| `schema/scenario.schema.json` | The scenario format. The lint checks every file against it |
| `harness/` | Go: lint, run, matrix, plus the mock token endpoint and API |
| `adapters/<sdk>/run.sh <checkout>` | Builds an adapter against one SDK checkout and serves the [protocol](protocol.md) |

Adapters exist for Go, Python (async and sync clients) and JS. Java and .NET
come next. An SDK without an adapter is not in the matrix.

## Write a scenario

People write the scenarios. Each one is a YAML file in this folder, added
with a normal pull request.

1. Start from something real: an SDK PR, an issue or the docs. Link it in
   `source`.
2. Add `scenarios/<family>/<name>.yaml`. The `id` is that path without
   `.yaml`. On GitHub, open the family folder, then **Add file** and
   **Create new file**.
3. Write what happens on the wire: what the fake server answers (`server`),
   what the client does (`steps`) and what must arrive (`expect`). Name no
   SDK methods. Each adapter maps the steps onto its own SDK.
4. Mark it `settled` when maintainers agree on the behavior, so a failing SDK
   gets a port request. Mark it `pending`, with a `question`, while they
   don't.
5. If you know a commit that lacks the behavior, add a `proof`. CI runs the
   scenario on that commit every time, and it must fail there.
6. Run `go run . lint` in `harness/`, then open a pull request. The pull
   request runs the lint, the guard and the full matrix, so its job summary
   shows how every SDK does on your scenario before anyone merges it.

A skeleton, copied from `retry/retry-after-large-seconds`:

```yaml
id: retry/your-scenario           # the path under scenarios/, without .yaml
title: What a correct SDK does, in one sentence
source: https://github.com/openfga/python-sdk/pull/340
decision: settled                 # or pending, with a question
requires: [auth.client_credentials, retry]
client:
  retry: {max_retry: 1, min_wait_ms: 10}
server:                           # the fake API's answers, in order
  check:
    - {status: 429, headers: {Retry-After: "60"}}
    - {status: 200}
steps:                            # what the client does
  - {call: check, user: "user:anne", deadline_ms: 2000}
expect:                           # what must happen, one result per step
  results:
    - {kind: timed_out}
  api_requests: 1
proof:                            # optional: a commit that lacks the behavior
  sdk: python
  ref: 0545cfe2b0fe777e28dd712fade17db3c478637f
  note: Why the scenario fails on this commit
```

`schema/scenario.schema.json` lists every field. A bot can't add or change a
scenario. See [The guard](#the-guard).

## Run it

```sh
cd factory/conformance/harness
go run . lint
go run . run -adapter "bash ../adapters/go/run.sh /path/to/go-sdk" -out /tmp/go.json
go run . run -adapter "bash ../adapters/python/run.sh /path/to/python-sdk" -out /tmp/python.json
go run . matrix -api-pin "$(sed -n 's/^OPEN_API_REF ?= *//p' ../../../Makefile)" \
  -md /tmp/matrix.md -json /tmp/matrix.json /tmp/go.json /tmp/python.json
```

`run` takes `-only auth,retry/retry-after-seconds` to pick families or ids and
`-ref` to record the commit under test. It exits 0 when scenarios fail, since a
failure is a result. `-require pass` exits 1 unless every selected scenario
passes. `-require fail` exits 1 if any passes or errors, and counts n/a as a
failure. Fail on the PR base and pass on the head prove a port the way an
acceptance pack does.

The JS adapter needs Node 24, the Python adapter needs uv, and the Go adapter
builds with the SDK's own `go.mod`.

## Statuses

| Status | Meaning |
|---|---|
| pass | The SDK shows the behavior |
| fail | It does not, or it rejects a valid configuration (an `sdk:` error) |
| n/a | The SDK lacks a capability the scenario needs |
| error | The adapter or the harness broke. The cell says nothing about the SDK |

## In CI

`factory-conformance.yml` runs on pull requests that touch this folder, every
Monday and by hand.

- **Pull requests:** the lint, the harness tests, the guard and a full run.
  The matrix goes to the job summary.
- **Weekly:** every SDK with an adapter, on upstream main. The file job opens
  one `factory:conformance` issue per port request, at most five a run. An
  issue for the same SDK and change, open or closed, blocks a new one. Close
  an issue as not planned to stop it.
- **Manual:** pick upstream or the forks, some SDKs, a ref or some scenarios.
  A dry run is the default. Only a full run on upstream main files issues, so
  checking a port branch never opens one.
- **Proofs, on every run:** a scenario may name a `proof`, an upstream commit
  from before a fix. The proof job checks out that commit and runs the
  scenario with `-require fail`. It goes red if the scenario passes there,
  since then it cannot catch the gap it describes. A proof for an SDK without
  an adapter waits, and the job summary says so. The proof job opens no
  issue.

The run job holds no secret and only reads. The file job runs no SDK or
harness code. It reads the matrix as data and is the only job that can write
issues.

## The guard

A pull request that touches the suite fails the guard when:

- a bot, the port worker included, adds, changes or deletes a scenario or the
  schema, or
- anyone changes an existing adapter and an existing scenario or the schema in
  the same PR.

A new adapter with new scenarios passes. Changing what a test means and how
an SDK is driven through it needs two PRs, each reviewed alone.

## First results

The first run, on 4 December 2026, covered 16 scenarios: go 0.8.4 at
`188667a1ec47`, js 0.9.8 at `95be346c432a`, python 0.11.0 at `41179df0195c`,
all on upstream main, with the API at `0ac19aac54f2`.

- All three SDKs pass token reuse, the token form, the 401 on the token
  endpoint, one shared token across concurrent calls, and Retry-After in
  seconds.
- Port requests: `custom-claims` for Go and Python, from JS (source
  `openfga/js-sdk/pull/228`), and `oauth2-scopes` for JS, from Go and Python
  (source `openfga/python-sdk/pull/213`).
- Drift for maintainers:
  - JS rejects client credentials without an audience. Go and Python accept
    them. `openfga/js-sdk#503` is open.
  - Only Go waits for `X-RateLimit-Reset` when Retry-After is absent. JS and
    Python retried after 14 to 36 ms, against a 1800 ms reset.
  - Go treats `Retry-After: 1800` as out of range and falls back to backoff.
    JS and Python wait.
- No SDK passes three settled custom-claims scenarios yet, so the factory
  cannot port them.

`retry/retry-after-large-seconds` has a proof on Python at `0545cfe2`, before
`openfga/python-sdk/pull/340`. Both variants fail there, and the proof job
passes. The same scenario passes on main.

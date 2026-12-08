# Adapter protocol

An adapter is a small HTTP server that drives one SDK. The harness starts it
with `bash adapters/<sdk>/run.sh <sdk-checkout>`, sends it JSON, and checks
what the SDK sent to the mock token endpoint and API. The adapter never sees a
scenario. It only builds clients and makes calls, so one scenario file serves
every SDK.

## Start

`run.sh` builds or installs against the checkout, then starts the server on a
free loopback port and prints one line to stdout:

```text
FACTORY_ADAPTER_LISTENING http://127.0.0.1:PORT
```

Everything else goes to stderr. The harness waits up to `-start-timeout` for
the line, then sends SIGTERM to the process group when the run ends.

## Endpoints

Every request and reply is JSON. A reply that is not HTTP 200 carries
`{"error": "..."}`.

### `GET /capabilities`

```json
{"sdk": "python", "version": "0.11.0", "variants": {"async": ["auth.client_credentials", "retry"], "sync": ["auth.client_credentials", "retry"]}}
```

A variant is one client the SDK ships, such as the Python async and sync
clients. The harness runs each scenario once per variant. A scenario that
`requires` a capability the variant lacks is n/a without a call. The
capabilities are `auth.client_credentials`, `auth.scopes`,
`auth.custom_claims` and `retry`.

### `POST /create_client`

```json
{
  "variant": "async",
  "api_url": "http://127.0.0.1:41000",
  "store_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
  "authorization_model_id": "01ARZ3NDEKTSV4RRFFQ69G5FAW",
  "timeout_ms": 10000,
  "credentials": {
    "method": "client_credentials",
    "client_id": "factory-client",
    "client_secret": "factory-secret",
    "api_token_issuer": "http://127.0.0.1:41000/oauth/token",
    "api_audience": "factory-audience",
    "scopes": "read write",
    "custom_claims": {"tenant": "acme"}
  },
  "retry": {"max_retry": 2, "min_wait_ms": 10}
}
```

Reply `{"client": "<id>"}`. Fields the scenario does not set are absent. The
method is `none` or `client_credentials`. The token issuer is a full URL on
the mock. Map it, and every other field, onto the SDK's own option in the form
that SDK expects. Do not fill a missing field with a default.

Two error prefixes decide the cell:

- `unsupported: ...` when the SDK has no option for a field. The cell is n/a.
- `sdk: ...` when the SDK rejects the configuration. The cell is fail, because
  a user would hit the same error.

Any other error marks the cell error, which says nothing about the SDK.

### `POST /call`

```json
{"client": "<id>", "call": "check", "request": {"user": "user:anne", "relation": "viewer", "object": "document:factory"}, "parallel": 1, "deadline_ms": 0}
```

Make `parallel` calls at once and reply `{"results": [...]}` with one result
per call:

| Result | When |
|---|---|
| `{"kind": "value", "allowed": true}` | The call returned |
| `{"kind": "error", "status": 401, "type": "...", "message": "..."}` | The SDK raised. `status` is the HTTP status when the SDK exposes one |
| `{"kind": "timed_out"}` | `deadline_ms` is above 0 and passed first |

`check` is the only call today.

### `POST /close`

`{"client": "<id>"}`. Release the client. Reply `{}`.

## Writing an adapter

- Run against the checkout's own lock file or module file, with no network
  access beyond the package registry.
- Keep the adapter outside the SDK tree. `run.sh` takes the checkout path, so
  the same adapter tests upstream main, a fork branch and a PR base.
- Report what the SDK does. An adapter that retries, waits or fixes a request
  on the SDK's behalf hides the behavior the scenario checks.
- Add the SDK to `adapters/` in a PR of its own. The guard fails a PR that
  changes an existing adapter and an existing scenario together.

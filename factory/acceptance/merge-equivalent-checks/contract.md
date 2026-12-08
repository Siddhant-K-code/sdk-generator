# Contract: merge equivalent checks in BatchCheck

## Source and scope

- **Source change:** `openfga/python-sdk/pull/334`, merged and released. It
  implements RFC `openfga/rfcs/pull/40` ("Merge equivalent checks in SDK
  BatchCheck", status Approved).
- **Shared oracle:** `tests/data/equivalent-checks-cases.json` in
  `openfga/language`. The pack vendors two copies, byte for byte, in `cases/`.
- **In scope:** the opt-in BatchCheck option, the checks that reach the server
  when it is on and off, the answer each caller check gets back, the model
  read count, and the error and fallback rules this harness can observe.
- **Out of scope:** telemetry, warnings, the per-call count, the model cache
  bound and eviction, correlation ID validation, token failures, timeouts and
  cancellation. Each needs its own case. The RFC defines them.
- **Targets:** Go, JS, Java, .NET. Python is the reference implementation.
- **Shared Resolve:** Go and JS now take Resolve from `openfga/language` and
  pin it by commit. The pack tests the client from outside, so it holds
  whether an SDK writes Resolve or pins the shared one. A Java or .NET port
  can do either. The pin check in the README covers the pinned copies.

## Public option per SDK

The names come from the RFC's table. When the option is unset, BatchCheck
behaves as it does today.

| SDK | How it is turned on | Type, default | How the harness finds it |
|---|---|---|---|
| Python (reference) | `batch_check(body, {"merge_equivalent_checks": True})` | `bool`, `False` | Probe: the option on, and zero model reads, means `option missing`. Runs the async and the sync client. |
| Go | `client.BatchCheckOptions{MergeEquivalentChecks: openfga.PtrBool(true)}` | `*bool`, `nil` | Reflection on the struct field. |
| JS | `batchCheck(body, { mergeEquivalentChecks: true })` | `boolean`, `false` | Probe, as for Python. |
| Java | `new ClientBatchCheckOptions().mergeEquivalentChecks(true)` | `Boolean`, `false` | Reflection on the fluent setter (`Boolean` or `boolean`). |
| .NET | `new ClientBatchCheckOptions { MergeEquivalentChecks = true }` | `bool?`, `null` | Reflection on the property (`bool?` or `bool`). |

The tests for Go, Java and .NET compile against an SDK without the option.
Every case that needs it then fails with `option missing`.

## Deep context

Two `language-pr-752` cases send context 100 and 101 levels deep. Python, Go,
JS and Java send them. The .NET SDK at fork main `9451acc` cannot:
`RequestBuilder.JsonBody` calls `JsonSerializer.Serialize` with default
options, which stop at depth 64. So `off-unchanged` fails for those two cases
on .NET even with the option off, and a .NET port must raise that limit before
`shared-cases` can pass. With `MaxDepth = 256` in `JsonBody`, tried locally,
both cases pass and every remaining failure is `option missing`.

## Fake server

Each test starts a local HTTP server on `127.0.0.1` and points the SDK's
public client at it, with store `01ARZ3NDEKTSV4RRFFQ69G5FAV` and model
`01ARZ3NDEKTSV4RRFFQ69G5FAW`.

- `GET /stores/{store}/authorization-models/{model}` returns
  `{"authorization_model": <the case's model, with this id>}` and counts the
  read. Some cases make it return `500` or `403` instead.
- `POST /stores/{store}/batch-check` records every check it receives and
  answers each correlation ID with its own result: `allowed` alternates by
  position, and `error.message` is `answer <correlation ID>`. A copied answer
  can then be traced to the check that was sent.

## Comparing what was sent

A sent check matches an expected check when the correlation ID, user,
relation, object, context and contextual tuples are equal after these rules:

- No context compares as `{}`. No contextual tuples compares as `[]`. A
  condition without context compares as `{}`. The SDKs differ in whether they
  omit empty values on the wire, and the server reads both the same way.
- Numbers compare as doubles, so `1` and `1.0` are equal. A boolean never
  equals a number, and the string `"1"` never equals `1`.
- Key order in objects does not matter. Order in lists does.

The case files still tell `{}` from no context in the checks the SDK sends.
Those cases test grouping: a check with `{}` and a check with no context must
not merge, so they reach the server as two checks.

## Cases

Every SDK runs these case IDs. `shared-cases` and `off-unchanged` run once per
case in the case file.

| Case | Kind | Option | Server | What must happen |
|---|---|---|---|---|
| `off-unchanged` | preserve | off | normal | Each case's checks are sent as given, with the caller's IDs and relations, in order. Each check gets the answer of its own ID. 0 model reads. |
| `shared-cases` | change | on | normal | The sent checks equal the case's `expected_sent`, in order, including the `merged-N` IDs. Every caller check gets the answer of the sent check whose `for` lists it, and there is one result per caller check. 1 model read. |
| `one-read` | change | on | normal | One client makes two calls with the same model. 1 model read in total. |
| `no-model-id` | change | on | normal | The client has no model ID. The call fails. Nothing is sent and the model is not read. |
| `read-500` | change | on | model read returns `500` | The client allows 2 retries. The call succeeds and sends the checks unmerged, as `off-unchanged` does. 1 model read: the SDK must not retry it. |
| `read-403` | change | on | model read returns `403` | The call fails. Nothing is sent. 1 model read. |

Each runner also fails if the case file is empty, so a broken copy cannot pass.

- **Preserve** cases pass on an SDK without the option and must keep passing.
- **Change** cases fail with `option missing` on an SDK without the option and
  must pass once it lands.

## RFC rules the cases cover

| RFC section | Rule | Covered by |
|---|---|---|
| Merge rules 1 to 8 | Aliases, chains, groups, exact matching of context and contextual tuples, send-as-is cases, final relation, `merged-N` IDs, determinism | `shared-cases`, through the `language` cases |
| Expand rules | Each answer, allowed or error, is copied to every check in its group | `shared-cases` |
| Errors: no model ID | Validation error, nothing sent | `no-model-id` |
| Errors: credentials can't read the model | Fails with the 401 or 403, nothing sent | `read-403` |
| Errors: other read failures | Sends unmerged, no retry of the read | `read-500` |
| Model cache | Read once per client and model | `one-read` |
| Option off | Nothing changes | `off-unchanged` |

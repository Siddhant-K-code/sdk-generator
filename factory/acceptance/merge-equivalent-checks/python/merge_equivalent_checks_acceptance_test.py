"""Black-box acceptance tests for merging equivalent checks in batch_check.

RFC openfga/rfcs#40. Copied into an SDK checkout by run.sh, with the shared
cases file next to it. Each case runs on the async and the sync client.
Contract: ../contract.md.

The option is probed once per client: if a call with it on never reads the
model, the SDK ignored it and every case that needs it fails with
"option missing".
"""

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from openfga_sdk.client import OpenFgaClient
from openfga_sdk.client.configuration import ClientConfiguration
from openfga_sdk.client.models import ClientBatchCheckItem, ClientBatchCheckRequest
from openfga_sdk.client.models.tuple import ClientTuple
from openfga_sdk.configuration import RetryParams
from openfga_sdk.models.relationship_condition import RelationshipCondition
from openfga_sdk.sync.client.client import OpenFgaClient as SyncOpenFgaClient

STORE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
MODEL_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CASES = json.loads((Path(__file__).parent / "equivalent-checks-cases.json").read_text())["cases"]
VARIANTS = ["async", "sync"]

MODEL_PATH = re.compile(r"^/stores/[^/]+/authorization-models/[^/]+$")
BATCH_PATH = re.compile(r"^/stores/[^/]+/batch-check$")


class Fixture(ThreadingHTTPServer):
    """Answers model reads with one case's model and batch-check with a distinct
    answer per correlation ID, and records both."""

    daemon_threads = True

    def __init__(self, model, read_status=0):
        super().__init__(("127.0.0.1", 0), Handler)
        self.model = model
        self.read_status = read_status
        self.lock = threading.Lock()
        self.reads = 0
        self.sent = []
        self.answers = {}

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        server = self.server
        if not MODEL_PATH.match(self.path.split("?")[0]):
            return self.reply(404, {})
        with server.lock:
            server.reads += 1
        if server.read_status == 0:
            return self.reply(200, {"authorization_model": {**server.model, "id": MODEL_ID}})
        if server.read_status == 403:
            return self.reply(403, {"code": "forbidden", "message": "factory: read denied"})
        return self.reply(server.read_status, {"code": "internal_error", "message": "factory: read failed"})

    def do_POST(self):
        server = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not BATCH_PATH.match(self.path.split("?")[0]):
            return self.reply(404, {})
        checks = json.loads(raw).get("checks") or []
        result = {}
        with server.lock:
            for i, check in enumerate(checks):
                cid = check.get("correlation_id")
                allowed = (len(server.sent) + i) % 2 == 0
                server.answers[cid] = allowed
                result[cid] = {"allowed": allowed, "error": {"message": f"answer {cid}"}}
            server.sent.extend(checks)
        return self.reply(200, {"result": result})


class running:
    def __init__(self, model, read_status=0):
        self.server = Fixture(model, read_status)

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self.server

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def config(server, with_model=True):
    return ClientConfiguration(
        api_url=server.url,
        store_id=STORE_ID,
        authorization_model_id=MODEL_ID if with_model else None,
        retry_params=RetryParams(max_retry=2, min_wait_in_ms=1),
    )


def sdk_checks(case):
    items = []
    for check in case["checks"]:
        tuples = check.get("contextual_tuples")
        items.append(
            ClientBatchCheckItem(
                user=check["user"],
                relation=check["relation"],
                object=check["object"],
                correlation_id=check["id"],
                context=check.get("context"),
                contextual_tuples=(
                    [
                        ClientTuple(
                            user=t["user"],
                            relation=t["relation"],
                            object=t["object"],
                            condition=(
                                RelationshipCondition(name=t["condition"]["name"], context=t["condition"].get("context"))
                                if t.get("condition") is not None
                                else None
                            ),
                        )
                        for t in tuples
                    ]
                    if tuples is not None
                    else None
                ),
            )
        )
    return items


def batch_check(variant, server, case, on, with_model=True):
    """Runs one batch_check on a new client and returns its response."""
    body = ClientBatchCheckRequest(checks=sdk_checks(case))
    options = {"merge_equivalent_checks": True} if on else {}
    if variant == "sync":
        client = SyncOpenFgaClient(config(server, with_model))
        try:
            return client.batch_check(body, options)
        finally:
            client.close()

    async def run():
        async with OpenFgaClient(config(server, with_model)) as client:
            return await client.batch_check(body, options)

    return asyncio.run(run())


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def tuple_keys(items):
    out = []
    for t in items or []:
        key = {"user": t.get("user"), "relation": t.get("relation"), "object": t.get("object")}
        if t.get("condition") is not None:
            key["condition"] = {"name": t["condition"].get("name"), "context": object_or_empty(t["condition"].get("context"))}
        out.append(key)
    return out


def from_case(check):
    return {
        "id": check["id"],
        "user": check["user"],
        "relation": check["relation"],
        "object": check["object"],
        "context": object_or_empty(check.get("context")),
        "contextual_tuples": tuple_keys(check.get("contextual_tuples")),
    }


def from_wire(check):
    key = check.get("tuple_key") or {}
    return {
        "id": check.get("correlation_id"),
        "user": key.get("user"),
        "relation": key.get("relation"),
        "object": key.get("object"),
        "context": object_or_empty(check.get("context")),
        "contextual_tuples": tuple_keys((check.get("contextual_tuples") or {}).get("tuple_keys")),
    }


def same(a, b):
    """JSON equality. Numbers compare as doubles (1 equals 1.0), and a bool is
    never a number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and float(a) == float(b)
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def unmerged(case):
    return [{**from_case(c), "for": [c["id"]]} for c in case["checks"]]


def expected(case):
    return [{**from_case(s), "for": s["for"]} for s in case["expected_sent"]]


def assert_sent(server, want, response):
    assert len(server.sent) == len(want), f"sent {len(server.sent)} checks, want {len(want)}\nsent: {json.dumps(server.sent)}\nwant: {json.dumps(want)}"
    for i, w in enumerate(want):
        exp = {k: v for k, v in w.items() if k != "for"}
        got = from_wire(server.sent[i])
        assert same(got, exp), f"sent check {i} = {json.dumps(got)}, want {json.dumps(exp)}"
    results = {r.correlation_id: r for r in response.result}
    for w in want:
        for member in w["for"]:
            r = results.get(member)
            assert r is not None, f"no result for {member}"
            assert r.allowed == server.answers[w["id"]], f"result for {member}: allowed, want the answer of {w['id']}"
            message = getattr(r.error, "message", None)
            assert message == f"answer {w['id']}", f"result for {member}: error {message!r}, want the answer of {w['id']}"
    members = sum(len(w["for"]) for w in want)
    assert len(results) == members, f"got {len(results)} results, want one per caller check ({members})"


_probe = {}


def require_option(variant):
    """Fails with "option missing" when a call with the option on never reads the model."""
    if variant not in _probe:
        with running(CASES[0]["model"]) as server:
            try:
                batch_check(variant, server, CASES[0], True)
            except Exception:
                pass
            _probe[variant] = server.reads
    if _probe[variant] == 0:
        pytest.fail(f"option missing: batch_check option merge_equivalent_checks ({variant} client never read the model)")


def test_cases_file_is_not_empty():
    assert CASES


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_off_unchanged(case, variant):
    with running(case["model"]) as server:
        response = batch_check(variant, server, case, False)
        assert_sent(server, unmerged(case), response)
        assert server.reads == 0, "model reads"


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_cases(case, variant):
    require_option(variant)
    with running(case["model"]) as server:
        response = batch_check(variant, server, case, True)
        assert_sent(server, expected(case), response)
        assert server.reads == 1, "model reads"


@pytest.mark.parametrize("variant", VARIANTS)
def test_one_read(variant):
    require_option(variant)
    case = CASES[0]
    body = ClientBatchCheckRequest(checks=sdk_checks(case))
    options = {"merge_equivalent_checks": True}
    with running(case["model"]) as server:
        if variant == "sync":
            client = SyncOpenFgaClient(config(server))
            try:
                client.batch_check(body, options)
                client.batch_check(body, options)
            finally:
                client.close()
        else:

            async def run():
                async with OpenFgaClient(config(server)) as client:
                    await client.batch_check(body, options)
                    await client.batch_check(body, options)

            asyncio.run(run())
        assert server.reads == 1, "model reads"


@pytest.mark.parametrize("variant", VARIANTS)
def test_no_model_id(variant):
    require_option(variant)
    with running(CASES[0]["model"]) as server:
        with pytest.raises(Exception):
            batch_check(variant, server, CASES[0], True, with_model=False)
        assert server.sent == [], "sent checks"
        assert server.reads == 0, "model reads"


@pytest.mark.parametrize("variant", VARIANTS)
def test_read_500(variant):
    require_option(variant)
    case = CASES[0]
    with running(case["model"], 500) as server:
        response = batch_check(variant, server, case, True)
        assert_sent(server, unmerged(case), response)
        assert server.reads == 1, "model reads"


@pytest.mark.parametrize("variant", VARIANTS)
def test_read_403(variant):
    require_option(variant)
    with running(CASES[0]["model"], 403) as server:
        with pytest.raises(Exception):
            batch_check(variant, server, CASES[0], True)
        assert server.sent == [], "sent checks"
        assert server.reads == 1, "model reads"

"""Factory conformance adapter for the Python SDK.

Serves the protocol in factory/conformance/protocol.md. One process runs two
variants: the async client (asyncio) and the sync client (openfga_sdk.sync).
run.sh starts it with the SDK checkout's own environment (uv run --frozen).
"""

import asyncio
import inspect
import itertools
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import openfga_sdk
from openfga_sdk.client import ClientConfiguration
from openfga_sdk.client import OpenFgaClient as AsyncClient
from openfga_sdk.client.models import ClientCheckRequest
from openfga_sdk.configuration import RetryParams
from openfga_sdk.credentials import CredentialConfiguration, Credentials
from openfga_sdk.exceptions import ApiException
from openfga_sdk.sync import OpenFgaClient as SyncClient

PARAMS = inspect.signature(CredentialConfiguration.__init__).parameters
CAPS = ["auth.client_credentials", "retry"]
if "scopes" in PARAMS:
    CAPS.append("auth.scopes")
if "custom_claims" in PARAMS:
    CAPS.append("auth.custom_claims")

loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
clients = {}
ids = itertools.count(1)
lock = threading.Lock()


class AdapterError(Exception):
    pass


def configuration(req):
    creds = req["credentials"]
    if creds.get("method") != "client_credentials":
        raise AdapterError(f"unsupported: credentials method {creds.get('method')}")
    kwargs = {
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "api_issuer": creds["api_token_issuer"],
        "api_audience": creds.get("api_audience"),
    }
    for key in ("scopes", "custom_claims"):
        if creds.get(key) is None:
            continue
        if key not in PARAMS:
            raise AdapterError(f"unsupported: this SDK has no {key} option")
        kwargs[key] = creds[key]
    retry = req.get("retry")
    try:
        return ClientConfiguration(
            api_url=req["api_url"],
            store_id=req["store_id"],
            authorization_model_id=req["authorization_model_id"],
            credentials=Credentials(
                method="client_credentials",
                configuration=CredentialConfiguration(**kwargs),
            ),
            retry_params=(
                RetryParams(max_retry=retry["max_retry"], min_wait_in_ms=retry.get("min_wait_ms", 0))
                if retry
                else None
            ),
            timeout_millisec=req.get("timeout_ms"),
        )
    except Exception as err:
        raise AdapterError(f"sdk: {err}") from err


def outcome(err):
    status = err.status if isinstance(err, ApiException) else None
    result = {"kind": "error", "type": type(err).__name__, "message": str(err)[:500]}
    if status:
        result["status"] = int(status)
    return result


def create(req):
    config = configuration(req)
    variant = req["variant"]
    try:
        if variant == "async":

            async def make():
                return AsyncClient(config)

            client = asyncio.run_coroutine_threadsafe(make(), loop).result()
        elif variant == "sync":
            client = SyncClient(config)
        else:
            raise AdapterError(f"unknown variant {variant}")
    except AdapterError:
        raise
    except Exception as err:
        raise AdapterError(f"sdk: {err}") from err
    with lock:
        cid = f"py-{next(ids)}"
        clients[cid] = (variant, client)
    return cid


def check_request(req):
    r = req["request"]
    return ClientCheckRequest(user=r["user"], relation=r["relation"], object=r["object"])


def call_async(client, req):
    deadline = req.get("deadline_ms") or 0

    async def one():
        try:
            coro = client.check(check_request(req))
            resp = await (asyncio.wait_for(coro, deadline / 1000) if deadline else coro)
            return {"kind": "value", "allowed": bool(resp.allowed)}
        except (asyncio.TimeoutError, TimeoutError):
            return {"kind": "timed_out"}
        except Exception as err:
            return outcome(err)

    async def many():
        return await asyncio.gather(*(one() for _ in range(max(req.get("parallel", 1), 1))))

    return asyncio.run_coroutine_threadsafe(many(), loop).result()


def call_sync(client, req):
    deadline = req.get("deadline_ms") or 0
    parallel = max(req.get("parallel", 1), 1)

    def one():
        try:
            resp = client.check(check_request(req))
            return {"kind": "value", "allowed": bool(resp.allowed)}
        except Exception as err:
            return outcome(err)

    # Threads cannot be cancelled, so a call past its deadline keeps running in
    # the background and is reported as timed_out.
    pool = ThreadPoolExecutor(max_workers=parallel)
    futures = [pool.submit(one) for _ in range(parallel)]
    wait(futures, timeout=deadline / 1000 if deadline else None)
    pool.shutdown(wait=False)
    return [f.result() if f.done() else {"kind": "timed_out"} for f in futures]


def close(cid):
    with lock:
        entry = clients.pop(cid, None)
    if entry is None:
        return
    variant, client = entry
    try:
        if variant == "async":
            asyncio.run_coroutine_threadsafe(client.close(), loop).result(timeout=10)
        else:
            client.close()
    except Exception as err:
        print(f"close {cid}: {err}", file=sys.stderr)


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
        if self.path != "/capabilities":
            return self.reply(404, {"error": "not found"})
        self.reply(
            200,
            {
                "sdk": "python",
                "version": openfga_sdk.__version__,
                "variants": {"async": CAPS, "sync": CAPS},
            },
        )

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        try:
            if self.path == "/create_client":
                return self.reply(200, {"client": create(body)})
            if self.path == "/call":
                if body.get("call") != "check":
                    raise AdapterError(f"unsupported: call {body.get('call')}")
                with lock:
                    entry = clients.get(body["client"])
                if entry is None:
                    raise AdapterError(f"unknown client {body['client']}")
                variant, client = entry
                run = call_async if variant == "async" else call_sync
                return self.reply(200, {"results": run(client, body)})
            if self.path == "/close":
                close(body.get("client"))
                return self.reply(200, {})
            self.reply(404, {"error": "not found"})
        except AdapterError as err:
            self.reply(400, {"error": str(err)})
        except Exception as err:
            self.reply(500, {"error": f"{type(err).__name__}: {err}"})


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    print(f"FACTORY_ADAPTER_LISTENING http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

// Black-box acceptance tests for merging equivalent checks in batchCheck
// (RFC openfga/rfcs#40). Copied into an SDK checkout by run.sh, with the shared
// cases file next to it, and run with node --test against the built dist/.
// Contract: ../contract.md.
//
// The option is probed once: if a call with it on never reads the model, the
// SDK ignored it and every case that needs it fails with "option missing".
import { test, describe } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { OpenFgaClient } = require("../dist/index.js");

const STORE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV";
const MODEL_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW";
const CASES = JSON.parse(readFileSync(new URL("./equivalent-checks-cases.json", import.meta.url), "utf8")).cases;

const MODEL_PATH = /^\/stores\/[^/]+\/authorization-models\/[^/]+$/;
const BATCH_PATH = /^\/stores\/[^/]+\/batch-check$/;

// Answers model reads with one case's model and batch-check with a distinct
// answer per correlation ID, and records both.
async function startServer(model, readStatus = 0) {
  const state = { reads: 0, sent: [], answers: new Map() };
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const path = new URL(req.url, "http://x").pathname;
      res.setHeader("Content-Type", "application/json");
      if (req.method === "GET" && MODEL_PATH.test(path)) {
        state.reads++;
        if (readStatus === 0) {
          res.end(JSON.stringify({ authorization_model: { ...model, id: MODEL_ID } }));
        } else if (readStatus === 403) {
          res.writeHead(403).end(JSON.stringify({ code: "forbidden", message: "factory: read denied" }));
        } else {
          res.writeHead(readStatus).end(JSON.stringify({ code: "internal_error", message: "factory: read failed" }));
        }
        return;
      }
      if (req.method === "POST" && BATCH_PATH.test(path)) {
        const checks = JSON.parse(raw).checks || [];
        const result = {};
        checks.forEach((check, i) => {
          const id = check.correlation_id;
          const allowed = (state.sent.length + i) % 2 === 0;
          state.answers.set(id, allowed);
          result[id] = { allowed, error: { message: `answer ${id}` } };
        });
        state.sent.push(...checks);
        res.end(JSON.stringify({ result }));
        return;
      }
      res.writeHead(404).end("{}");
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  state.url = `http://127.0.0.1:${server.address().port}`;
  state.close = () => new Promise((resolve) => server.close(resolve));
  return state;
}

function newClient(server, withModel = true) {
  return new OpenFgaClient({
    apiUrl: server.url,
    storeId: STORE_ID,
    ...(withModel ? { authorizationModelId: MODEL_ID } : {}),
    retryParams: { maxRetry: 2, minWaitInMs: 1 },
  });
}

function sdkChecks(sc) {
  return sc.checks.map((c) => ({
    user: c.user,
    relation: c.relation,
    object: c.object,
    correlationId: c.id,
    ...(c.context !== undefined ? { context: c.context } : {}),
    ...(c.contextual_tuples !== undefined ? { contextualTuples: { tuple_keys: c.contextual_tuples } } : {}),
  }));
}

function batchCheck(client, sc, on) {
  return client.batchCheck({ checks: sdkChecks(sc) }, on ? { mergeEquivalentChecks: true } : {});
}

const objectOrEmpty = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : {});

function tupleKeys(list) {
  return (list || []).map((t) => {
    const key = { user: t.user, relation: t.relation, object: t.object };
    if (t.condition) key.condition = { name: t.condition.name, context: objectOrEmpty(t.condition.context) };
    return key;
  });
}

const fromCase = (c) => ({
  id: c.id, user: c.user, relation: c.relation, object: c.object,
  context: objectOrEmpty(c.context), contextual_tuples: tupleKeys(c.contextual_tuples),
});

const fromWire = (w) => ({
  id: w.correlation_id, user: w.tuple_key?.user, relation: w.tuple_key?.relation, object: w.tuple_key?.object,
  context: objectOrEmpty(w.context), contextual_tuples: tupleKeys(w.contextual_tuples?.tuple_keys),
});

// Numbers compare as doubles, so 1 equals 1.0. Absent context and contextual
// tuples were already mapped to {} and [].
function same(a, b) {
  if (typeof a === "number" || typeof b === "number") return typeof a === typeof b && a === b;
  if (Array.isArray(a) || Array.isArray(b)) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((x, i) => same(x, b[i]));
  }
  if (a && b && typeof a === "object" && typeof b === "object") {
    const ka = Object.keys(a);
    return ka.length === Object.keys(b).length && ka.every((k) => Object.hasOwn(b, k) && same(a[k], b[k]));
  }
  return a === b;
}

const unmerged = (sc) => sc.checks.map((c) => ({ ...fromCase(c), for: [c.id] }));
const expected = (sc) => sc.expected_sent.map((s) => ({ ...fromCase(s), for: s.for }));

function assertSent(server, want, response) {
  assert.equal(server.sent.length, want.length,
    `sent ${server.sent.length} checks, want ${want.length}\nsent: ${JSON.stringify(server.sent)}\nwant: ${JSON.stringify(want)}`);
  want.forEach((w, i) => {
    const { for: _members, ...exp } = w;
    const got = fromWire(server.sent[i]);
    assert.ok(same(got, exp), `sent check ${i} = ${JSON.stringify(got)}, want ${JSON.stringify(exp)}`);
  });
  const results = new Map((response?.result || []).map((r) => [r.correlationId, r]));
  for (const w of want) {
    for (const id of w.for) {
      const r = results.get(id);
      assert.ok(r, `no result for ${id}`);
      assert.equal(r.allowed, server.answers.get(w.id), `result for ${id}: allowed, want the answer of ${w.id}`);
      assert.equal(r.error?.message, `answer ${w.id}`, `result for ${id}: error, want the answer of ${w.id}`);
    }
  }
  const members = want.reduce((n, w) => n + w.for.length, 0);
  assert.equal(results.size, members, `got ${results.size} results, want one per caller check (${members})`);
}

let probe;
// Fails with "option missing" when a call with the option on never reads the model.
async function requireOption() {
  probe ??= (async () => {
    const server = await startServer(CASES[0].model);
    try {
      await batchCheck(newClient(server), CASES[0], true).catch(() => {});
      return server.reads;
    } finally {
      await server.close();
    }
  })();
  if ((await probe) === 0) {
    assert.fail("option missing: batchCheck option mergeEquivalentChecks (a call with it on never read the model)");
  }
}

async function withServer(model, readStatus, fn) {
  const server = await startServer(model, readStatus);
  try {
    await fn(server);
  } finally {
    await server.close();
  }
}

test("cases file is not empty", () => assert.ok(CASES.length > 0));

describe("off-unchanged", () => {
  for (const sc of CASES) {
    test(sc.name, () => withServer(sc.model, 0, async (server) => {
      const response = await batchCheck(newClient(server), sc, false);
      assertSent(server, unmerged(sc), response);
      assert.equal(server.reads, 0, "model reads");
    }));
  }
});

describe("shared-cases", () => {
  for (const sc of CASES) {
    test(sc.name, async () => {
      await requireOption();
      await withServer(sc.model, 0, async (server) => {
        const response = await batchCheck(newClient(server), sc, true);
        assertSent(server, expected(sc), response);
        assert.equal(server.reads, 1, "model reads");
      });
    });
  }
});

test("one-read", async () => {
  await requireOption();
  await withServer(CASES[0].model, 0, async (server) => {
    const client = newClient(server);
    await batchCheck(client, CASES[0], true);
    await batchCheck(client, CASES[0], true);
    assert.equal(server.reads, 1, "model reads");
  });
});

test("no-model-id", async () => {
  await requireOption();
  await withServer(CASES[0].model, 0, async (server) => {
    await assert.rejects(batchCheck(newClient(server, false), CASES[0], true), "want a validation error");
    assert.equal(server.sent.length, 0, "sent checks");
    assert.equal(server.reads, 0, "model reads");
  });
});

test("read-500", async () => {
  await requireOption();
  const sc = CASES[0];
  await withServer(sc.model, 500, async (server) => {
    const response = await batchCheck(newClient(server), sc, true);
    assertSent(server, unmerged(sc), response);
    assert.equal(server.reads, 1, "model reads");
  });
});

test("read-403", async () => {
  await requireOption();
  await withServer(CASES[0].model, 403, async (server) => {
    await assert.rejects(batchCheck(newClient(server), CASES[0], true), "want the 403 error");
    assert.equal(server.sent.length, 0, "sent checks");
    assert.equal(server.reads, 1, "model reads");
  });
});

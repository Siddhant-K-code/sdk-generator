// Factory conformance adapter for the JS SDK.
// Serves the protocol in factory/conformance/protocol.md against the built SDK
// in the checkout that run.sh passes as the first argument.
"use strict";

const http = require("node:http");
const path = require("node:path");

const sdkDir = process.argv[2];
const sdk = require(path.join(sdkDir, "dist"));
const { version } = require(path.join(sdkDir, "package.json"));
const { OpenFgaClient, CredentialsMethod } = sdk;
const { Credentials } = require(path.join(sdkDir, "dist", "credentials"));

class AdapterError extends Error {}

// customClaims is a plain config field, so ask the SDK whether it reaches the
// token request instead of trusting the type definitions.
async function supportsCustomClaims() {
  try {
    const creds = new Credentials({
      method: CredentialsMethod.ClientCredentials,
      config: {
        clientId: "probe", clientSecret: "probe", apiAudience: "probe",
        apiTokenIssuer: "http://127.0.0.1/oauth/token", customClaims: { factory_probe: "1" },
      },
    });
    const payload = await creds.buildClientAuthenticationPayload();
    return payload.factory_probe === "1";
  } catch {
    return false;
  }
}

const clients = new Map();
let nextId = 0;

function create(req) {
  const c = req.credentials || {};
  if (c.method !== "client_credentials") {
    throw new AdapterError(`unsupported: credentials method ${c.method}`);
  }
  if (c.scopes !== undefined && c.scopes !== null) {
    throw new AdapterError("unsupported: this SDK has no scopes option");
  }
  const config = {
    clientId: c.client_id,
    clientSecret: c.client_secret,
    apiTokenIssuer: c.api_token_issuer,
    apiAudience: c.api_audience,
  };
  if (c.custom_claims) {
    if (!capabilities.includes("auth.custom_claims")) {
      throw new AdapterError("unsupported: this SDK has no customClaims option");
    }
    config.customClaims = c.custom_claims;
  }
  const params = {
    apiUrl: req.api_url,
    storeId: req.store_id,
    authorizationModelId: req.authorization_model_id,
    credentials: { method: CredentialsMethod.ClientCredentials, config },
  };
  if (req.retry) {
    params.retryParams = { maxRetry: req.retry.max_retry, minWaitInMs: req.retry.min_wait_ms || 0 };
  }
  let client;
  try {
    client = new OpenFgaClient(params);
  } catch (err) {
    throw new AdapterError(`sdk: ${err.message}`);
  }
  const id = `js-${++nextId}`;
  clients.set(id, client);
  return id;
}

async function check(client, req) {
  const call = client
    .check({ user: req.request.user, relation: req.request.relation, object: req.request.object })
    .then((resp) => ({ kind: "value", allowed: Boolean(resp.allowed) }))
    .catch((err) => {
      const out = { kind: "error", type: err.constructor?.name, message: String(err.message).slice(0, 500) };
      if (err.statusCode) out.status = err.statusCode;
      return out;
    });
  if (!req.deadline_ms) return call;
  // The SDK has no cancellation option, so a late call keeps running.
  let timer;
  const deadline = new Promise((resolve) => {
    timer = setTimeout(() => resolve({ kind: "timed_out" }), req.deadline_ms);
    timer.unref();
  });
  return Promise.race([call, deadline]).finally(() => clearTimeout(timer));
}

async function handle(method, url, body) {
  if (method === "GET" && url === "/capabilities") {
    return { sdk: "js", version, variants: { default: capabilities } };
  }
  if (method !== "POST") throw new AdapterError("not found");
  switch (url) {
  case "/create_client":
    return { client: create(body) };
  case "/call": {
    if (body.call !== "check") throw new AdapterError(`unsupported: call ${body.call}`);
    const client = clients.get(body.client);
    if (!client) throw new AdapterError(`unknown client ${body.client}`);
    const n = Math.max(body.parallel || 1, 1);
    return { results: await Promise.all(Array.from({ length: n }, () => check(client, body))) };
  }
  case "/close":
    clients.delete(body.client);
    return {};
  default:
    throw new AdapterError("not found");
  }
}

let capabilities = ["auth.client_credentials", "retry"];

async function main() {
  if (await supportsCustomClaims()) capabilities.push("auth.custom_claims");
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", async () => {
      let status = 200;
      let out;
      try {
        out = await handle(req.method, req.url, raw ? JSON.parse(raw) : {});
      } catch (err) {
        status = err instanceof AdapterError ? 400 : 500;
        out = { error: err.message };
      }
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(out));
    });
  });
  server.listen(0, "127.0.0.1", () => {
    console.log(`FACTORY_ADAPTER_LISTENING http://127.0.0.1:${server.address().port}`);
  });
}

main();

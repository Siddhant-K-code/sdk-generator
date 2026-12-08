// Black-box acceptance tests for merging equivalent checks in batchCheck
// (RFC openfga/rfcs#40). Copied into an SDK checkout by run.sh, with the shared
// cases file next to it. Contract: ../contract.md.
//
// The option is set by reflection so that this file compiles against an SDK
// without it; cases that need the option then fail with "option missing".
package dev.openfga.sdk.factoryacceptance;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assertions.fail;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import dev.openfga.sdk.api.client.OpenFgaClient;
import dev.openfga.sdk.api.client.model.ClientBatchCheckItem;
import dev.openfga.sdk.api.client.model.ClientBatchCheckRequest;
import dev.openfga.sdk.api.client.model.ClientBatchCheckResponse;
import dev.openfga.sdk.api.client.model.ClientBatchCheckSingleResponse;
import dev.openfga.sdk.api.client.model.ClientRelationshipCondition;
import dev.openfga.sdk.api.client.model.ClientTupleKey;
import dev.openfga.sdk.api.configuration.ClientBatchCheckOptions;
import dev.openfga.sdk.api.configuration.ClientConfiguration;
import java.io.IOException;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.regex.Pattern;
import java.util.stream.Stream;
import org.junit.jupiter.api.DynamicTest;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestFactory;

class MergeEquivalentChecksAcceptanceTest {
    private static final String OPTION = "mergeEquivalentChecks";
    private static final String STORE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV";
    private static final String MODEL_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW";
    private static final Pattern MODEL_PATH = Pattern.compile("^/stores/[^/]+/authorization-models/[^/]+$");
    private static final Pattern BATCH_PATH = Pattern.compile("^/stores/[^/]+/batch-check$");
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final Path CASES_FILE =
            Path.of("src/test/java/dev/openfga/sdk/factoryacceptance/equivalent-checks-cases.json");

    private static List<JsonNode> cases() throws IOException {
        List<JsonNode> out = new ArrayList<>();
        JSON.readTree(Files.readString(CASES_FILE)).get("cases").forEach(out::add);
        return out;
    }

    /**
     * Answers model reads with one case's model and batch-check with a distinct
     * answer per correlation ID, and records both.
     */
    private static final class FakeServer implements AutoCloseable {
        final HttpServer server;
        final JsonNode model;
        final int readStatus;
        int reads;
        final List<JsonNode> sent = new ArrayList<>();
        final Map<String, Boolean> answers = new HashMap<>();
        final List<String> problems = new ArrayList<>();

        FakeServer(JsonNode model, int readStatus) throws IOException {
            this.model = model;
            this.readStatus = readStatus;
            server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            server.setExecutor(Executors.newCachedThreadPool());
            server.createContext("/", this::handle);
            server.start();
        }

        String url() {
            return "http://127.0.0.1:" + server.getAddress().getPort();
        }

        private void handle(HttpExchange exchange) throws IOException {
            String path = exchange.getRequestURI().getPath();
            byte[] raw = exchange.getRequestBody().readAllBytes();
            String method = exchange.getRequestMethod();
            if ("GET".equals(method) && MODEL_PATH.matcher(path).matches()) {
                synchronized (this) {
                    reads++;
                }
                if (readStatus == 0) {
                    ObjectNode wrapped = JSON.createObjectNode();
                    ObjectNode body = model.deepCopy();
                    body.put("id", MODEL_ID);
                    wrapped.set("authorization_model", body);
                    reply(exchange, 200, wrapped);
                } else if (readStatus == 403) {
                    reply(exchange, 403, JSON.readTree("{\"code\":\"forbidden\",\"message\":\"factory: read denied\"}"));
                } else {
                    reply(
                            exchange,
                            readStatus,
                            JSON.readTree("{\"code\":\"internal_error\",\"message\":\"factory: read failed\"}"));
                }
                return;
            }
            if ("POST".equals(method) && BATCH_PATH.matcher(path).matches()) {
                JsonNode checks = JSON.readTree(new String(raw, StandardCharsets.UTF_8)).path("checks");
                ObjectNode result = JSON.createObjectNode();
                synchronized (this) {
                    for (JsonNode check : checks) {
                        String cid = check.path("correlation_id").asText();
                        boolean allowed = sent.size() % 2 == 0;
                        answers.put(cid, allowed);
                        sent.add(check);
                        ObjectNode one = result.putObject(cid);
                        one.put("allowed", allowed);
                        one.putObject("error").put("message", "answer " + cid);
                    }
                }
                ObjectNode body = JSON.createObjectNode();
                body.set("result", result);
                reply(exchange, 200, body);
                return;
            }
            synchronized (this) {
                problems.add("unexpected route " + method + " " + path);
            }
            reply(exchange, 404, JSON.createObjectNode());
        }

        private static void reply(HttpExchange exchange, int status, JsonNode body) throws IOException {
            byte[] data = JSON.writeValueAsBytes(body);
            exchange.getResponseHeaders().set("Content-Type", "application/json");
            exchange.sendResponseHeaders(status, data.length);
            exchange.getResponseBody().write(data);
            exchange.close();
        }

        synchronized int reads() {
            return reads;
        }

        synchronized List<JsonNode> sent() {
            return new ArrayList<>(sent);
        }

        @Override
        public void close() {
            server.stop(0);
        }
    }

    private static OpenFgaClient client(FakeServer server, boolean withModel) throws Exception {
        ClientConfiguration config = new ClientConfiguration()
                .apiUrl(server.url())
                .storeId(STORE_ID)
                .maxRetries(2)
                .minimumRetryDelay(Duration.ofMillis(1));
        if (withModel) {
            config.authorizationModelId(MODEL_ID);
        }
        return new OpenFgaClient(config);
    }

    private static ClientBatchCheckOptions options(boolean on) {
        ClientBatchCheckOptions options = new ClientBatchCheckOptions();
        if (!on) {
            return options;
        }
        Method method = null;
        for (Method m : ClientBatchCheckOptions.class.getMethods()) {
            if (m.getName().equals(OPTION)
                    && m.getParameterCount() == 1
                    && (m.getParameterTypes()[0] == Boolean.class || m.getParameterTypes()[0] == boolean.class)) {
                method = m;
            }
        }
        if (method == null) {
            fail("option missing: ClientBatchCheckOptions." + OPTION + "(Boolean)");
        }
        try {
            method.invoke(options, Boolean.TRUE);
        } catch (IllegalAccessException | InvocationTargetException e) {
            fail("option " + OPTION + " failed: " + e);
        }
        return options;
    }

    private static Object plain(JsonNode node) {
        return node == null || node.isNull() ? null : JSON.convertValue(node, Object.class);
    }

    private static ClientBatchCheckRequest request(JsonNode testCase) {
        List<ClientBatchCheckItem> items = new ArrayList<>();
        for (JsonNode check : testCase.get("checks")) {
            ClientBatchCheckItem item = new ClientBatchCheckItem()
                    .user(check.get("user").asText())
                    .relation(check.get("relation").asText())
                    ._object(check.get("object").asText())
                    .correlationId(check.get("id").asText());
            if (check.hasNonNull("context")) {
                item.context(plain(check.get("context")));
            }
            if (check.hasNonNull("contextual_tuples")) {
                List<ClientTupleKey> tuples = new ArrayList<>();
                for (JsonNode t : check.get("contextual_tuples")) {
                    ClientTupleKey key = new ClientTupleKey()
                            .user(t.get("user").asText())
                            .relation(t.get("relation").asText())
                            ._object(t.get("object").asText());
                    if (t.hasNonNull("condition")) {
                        ClientRelationshipCondition condition = new ClientRelationshipCondition()
                                .name(t.get("condition").get("name").asText());
                        if (t.get("condition").hasNonNull("context")) {
                            condition.context(plain(t.get("condition").get("context")));
                        }
                        key.condition(condition);
                    }
                    tuples.add(key);
                }
                item.contextualTuples(tuples);
            }
            items.add(item);
        }
        return new ClientBatchCheckRequest().checks(items);
    }

    private static ClientBatchCheckResponse batchCheck(FakeServer server, JsonNode testCase, boolean on, boolean withModel)
            throws Exception {
        ClientBatchCheckOptions opts = options(on);
        return client(server, withModel).batchCheck(request(testCase), opts).get();
    }

    private static JsonNode objectOrEmpty(JsonNode node) {
        return node != null && node.isObject() ? node : JSON.createObjectNode();
    }

    private static ArrayNode tupleKeys(JsonNode items) {
        ArrayNode out = JSON.createArrayNode();
        if (items == null || !items.isArray()) {
            return out;
        }
        for (JsonNode t : items) {
            ObjectNode key = out.addObject();
            key.set("user", t.get("user"));
            key.set("relation", t.get("relation"));
            key.set("object", t.get("object"));
            if (t.hasNonNull("condition")) {
                ObjectNode condition = key.putObject("condition");
                condition.set("name", t.get("condition").get("name"));
                condition.set("context", objectOrEmpty(t.get("condition").get("context")));
            }
        }
        return out;
    }

    private static ObjectNode fromCase(JsonNode check) {
        ObjectNode out = JSON.createObjectNode();
        out.set("id", check.get("id"));
        out.set("user", check.get("user"));
        out.set("relation", check.get("relation"));
        out.set("object", check.get("object"));
        out.set("context", objectOrEmpty(check.get("context")));
        out.set("contextual_tuples", tupleKeys(check.get("contextual_tuples")));
        return out;
    }

    private static ObjectNode fromWire(JsonNode check) {
        JsonNode key = check.path("tuple_key");
        ObjectNode out = JSON.createObjectNode();
        out.set("id", check.get("correlation_id"));
        out.set("user", key.get("user"));
        out.set("relation", key.get("relation"));
        out.set("object", key.get("object"));
        out.set("context", objectOrEmpty(check.get("context")));
        out.set("contextual_tuples", tupleKeys(check.path("contextual_tuples").get("tuple_keys")));
        return out;
    }

    /** JSON equality. Numbers compare as doubles (1 equals 1.0), and a bool is never a number. */
    private static boolean same(JsonNode a, JsonNode b) {
        if (a == null || b == null) {
            return a == b;
        }
        if (a.isNumber() || b.isNumber()) {
            return a.isNumber() && b.isNumber() && a.asDouble() == b.asDouble();
        }
        if (a.isObject() && b.isObject()) {
            if (a.size() != b.size()) {
                return false;
            }
            for (Iterator<String> it = a.fieldNames(); it.hasNext(); ) {
                String k = it.next();
                if (!b.has(k) || !same(a.get(k), b.get(k))) {
                    return false;
                }
            }
            return true;
        }
        if (a.isArray() && b.isArray()) {
            if (a.size() != b.size()) {
                return false;
            }
            for (int i = 0; i < a.size(); i++) {
                if (!same(a.get(i), b.get(i))) {
                    return false;
                }
            }
            return true;
        }
        return a.getNodeType() == b.getNodeType() && a.equals(b);
    }

    private record Want(ObjectNode check, List<String> members) {}

    private static List<Want> unmerged(JsonNode testCase) {
        List<Want> out = new ArrayList<>();
        for (JsonNode c : testCase.get("checks")) {
            out.add(new Want(fromCase(c), List.of(c.get("id").asText())));
        }
        return out;
    }

    private static List<Want> expected(JsonNode testCase) {
        List<Want> out = new ArrayList<>();
        for (JsonNode s : testCase.get("expected_sent")) {
            List<String> members = new ArrayList<>();
            s.get("for").forEach(m -> members.add(m.asText()));
            out.add(new Want(fromCase(s), members));
        }
        return out;
    }

    private static void assertSent(FakeServer server, List<Want> want, ClientBatchCheckResponse response) {
        assertTrue(server.problems.isEmpty(), server.problems.toString());
        List<JsonNode> sent = server.sent();
        assertEquals(want.size(), sent.size(), "sent checks: " + sent + "\nwant: " + want);
        for (int i = 0; i < want.size(); i++) {
            ObjectNode got = fromWire(sent.get(i));
            assertTrue(same(got, want.get(i).check()), "sent check " + i + " = " + got + ", want " + want.get(i).check());
        }
        Map<String, ClientBatchCheckSingleResponse> results = new HashMap<>();
        for (ClientBatchCheckSingleResponse r : response.getResult()) {
            results.put(r.getCorrelationId(), r);
        }
        int members = 0;
        for (Want w : want) {
            String wireId = w.check().get("id").asText();
            for (String member : w.members()) {
                members++;
                ClientBatchCheckSingleResponse r = results.get(member);
                assertNotNull(r, "no result for " + member);
                assertEquals(server.answers.get(wireId), r.isAllowed(), "result for " + member + ": allowed");
                assertNotNull(r.getError(), "result for " + member + ": error");
                assertEquals("answer " + wireId, r.getError().getMessage(), "result for " + member + ": error");
            }
        }
        assertEquals(members, results.size(), "results, want one per caller check");
    }

    private static void assertNothingSent(FakeServer server) {
        assertTrue(server.problems.isEmpty(), server.problems.toString());
        assertEquals(0, server.sent().size(), "sent checks");
    }

    private static void assertFails(FakeServer server, JsonNode testCase, boolean withModel) {
        ClientBatchCheckOptions opts = options(true);
        try {
            client(server, withModel).batchCheck(request(testCase), opts).get();
        } catch (Exception e) {
            return;
        }
        fail("batchCheck succeeded, want an error");
    }

    @Test
    void casesFileIsNotEmpty() throws IOException {
        assertTrue(cases().size() > 0);
    }

    @TestFactory
    Stream<DynamicTest> offUnchanged() throws IOException {
        return cases().stream().map(c -> DynamicTest.dynamicTest(c.get("name").asText(), () -> {
            try (FakeServer server = new FakeServer(c.get("model"), 0)) {
                ClientBatchCheckResponse response = batchCheck(server, c, false, true);
                assertSent(server, unmerged(c), response);
                assertEquals(0, server.reads(), "model reads");
            }
        }));
    }

    @TestFactory
    Stream<DynamicTest> sharedCases() throws IOException {
        return cases().stream().map(c -> DynamicTest.dynamicTest(c.get("name").asText(), () -> {
            try (FakeServer server = new FakeServer(c.get("model"), 0)) {
                ClientBatchCheckResponse response = batchCheck(server, c, true, true);
                assertSent(server, expected(c), response);
                assertEquals(1, server.reads(), "model reads");
            }
        }));
    }

    @Test
    void oneRead() throws Exception {
        JsonNode c = cases().get(0);
        try (FakeServer server = new FakeServer(c.get("model"), 0)) {
            OpenFgaClient fga = client(server, true);
            fga.batchCheck(request(c), options(true)).get();
            fga.batchCheck(request(c), options(true)).get();
            assertEquals(1, server.reads(), "model reads");
        }
    }

    @Test
    void noModelId() throws Exception {
        JsonNode c = cases().get(0);
        try (FakeServer server = new FakeServer(c.get("model"), 0)) {
            assertFails(server, c, false);
            assertNothingSent(server);
            assertEquals(0, server.reads(), "model reads");
        }
    }

    @Test
    void read500() throws Exception {
        JsonNode c = cases().get(0);
        try (FakeServer server = new FakeServer(c.get("model"), 500)) {
            ClientBatchCheckResponse response = batchCheck(server, c, true, true);
            assertSent(server, unmerged(c), response);
            assertEquals(1, server.reads(), "model reads");
        }
    }

    @Test
    void read403() throws Exception {
        JsonNode c = cases().get(0);
        try (FakeServer server = new FakeServer(c.get("model"), 403)) {
            assertFails(server, c, true);
            assertNothingSent(server);
            assertEquals(1, server.reads(), "model reads");
        }
    }
}

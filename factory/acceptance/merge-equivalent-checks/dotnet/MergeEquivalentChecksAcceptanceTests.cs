// Black-box acceptance tests for merging equivalent checks in BatchCheck
// (RFC openfga/rfcs#40). Copied into an SDK checkout by run.sh, with the shared
// cases file next to it. Contract: ../contract.md.
//
// The option is set by reflection so that this file compiles against an SDK
// without it; cases that need the option then fail with "option missing".

using OpenFga.Sdk.Client;
using OpenFga.Sdk.Client.Model;
using OpenFga.Sdk.Model;
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using Xunit;

namespace OpenFga.Sdk.Test.FactoryAcceptance {
    public class MergeEquivalentChecksAcceptanceTests {
        private const string Option = "MergeEquivalentChecks";
        private const string StoreId = "01ARZ3NDEKTSV4RRFFQ69G5FAV";
        private const string ModelId = "01ARZ3NDEKTSV4RRFFQ69G5FAW";
        private static readonly Regex ModelPath = new Regex("^/stores/[^/]+/authorization-models/[^/]+$");
        private static readonly Regex BatchPath = new Regex("^/stores/[^/]+/batch-check$");

        // Some shared cases nest context 100 and 101 levels deep. System.Text.Json stops at 64 by default.
        private const int MaxDepth = 256;
        private static readonly JsonDocumentOptions DeepDocument = new JsonDocumentOptions { MaxDepth = MaxDepth };
        private static readonly JsonSerializerOptions DeepJson = new JsonSerializerOptions { MaxDepth = MaxDepth };

        private static string CasesFile([CallerFilePath] string source = "") =>
            Environment.GetEnvironmentVariable("FACTORY_CASES_FILE") is { Length: > 0 } fromEnv
                ? fromEnv
                : Path.Combine(Path.GetDirectoryName(source)!, "equivalent-checks-cases.json");

        private static readonly Lazy<List<JsonElement>> Cases = new Lazy<List<JsonElement>>(() => {
            using var doc = JsonDocument.Parse(File.ReadAllText(CasesFile()), DeepDocument);
            return doc.RootElement.GetProperty("cases").EnumerateArray().Select(c => c.Clone()).ToList();
        });

        public static IEnumerable<object[]> CaseNames() =>
            Cases.Value.Select(c => new object[] { c.GetProperty("name").GetString()! });

        private static JsonElement CaseNamed(string name) =>
            Cases.Value.First(c => c.GetProperty("name").GetString() == name);

        // Answers model reads with one case's model and BatchCheck with a
        // distinct answer per correlation ID, and records both.
        private sealed class Fixture : IDisposable {
            private readonly HttpListener _listener = new HttpListener();
            private readonly Task _loop;
            private readonly JsonElement _model;
            private readonly int _readStatus;
            public readonly object Gate = new object();
            public int Reads;
            public readonly List<JsonElement> Sent = new List<JsonElement>();
            public readonly Dictionary<string, bool> Answers = new Dictionary<string, bool>();
            public readonly List<string> Problems = new List<string>();
            public readonly string Url;

            public Fixture(JsonElement model, int readStatus = 0) {
                _model = model;
                _readStatus = readStatus;
                var probe = new TcpListener(IPAddress.Loopback, 0);
                probe.Start();
                var port = ((IPEndPoint)probe.LocalEndpoint).Port;
                probe.Stop();
                Url = $"http://127.0.0.1:{port}";
                _listener.Prefixes.Add(Url + "/");
                _listener.Start();
                _loop = Task.Run(Loop);
            }

            private async Task Loop() {
                while (_listener.IsListening) {
                    HttpListenerContext context;
                    try {
                        context = await _listener.GetContextAsync().ConfigureAwait(false);
                    }
                    catch (Exception) {
                        return;
                    }
                    try {
                        Handle(context);
                    }
                    catch (Exception e) {
                        lock (Gate) {
                            Problems.Add("fixture error: " + e.Message);
                        }
                        try {
                            context.Response.Abort();
                        }
                        catch (Exception) {
                        }
                    }
                }
            }

            private void Handle(HttpListenerContext context) {
                var request = context.Request;
                string body;
                using (var reader = new StreamReader(request.InputStream, Encoding.UTF8)) {
                    body = reader.ReadToEnd();
                }
                var path = request.Url!.AbsolutePath;
                lock (Gate) {
                    if (request.HttpMethod == "GET" && ModelPath.IsMatch(path)) {
                        Reads++;
                        if (_readStatus == 0) {
                            var model = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(_model.GetRawText(), DeepJson)!;
                            model["id"] = JsonSerializer.SerializeToElement(ModelId);
                            Reply(context, 200, JsonSerializer.Serialize(new Dictionary<string, object> { ["authorization_model"] = model }, DeepJson));
                        }
                        else if (_readStatus == 403) {
                            Reply(context, 403, "{\"code\":\"forbidden\",\"message\":\"factory: read denied\"}");
                        }
                        else {
                            Reply(context, _readStatus, "{\"code\":\"internal_error\",\"message\":\"factory: read failed\"}");
                        }
                    }
                    else if (request.HttpMethod == "POST" && BatchPath.IsMatch(path)) {
                        var result = new Dictionary<string, object>();
                        using (var doc = JsonDocument.Parse(body, DeepDocument)) {
                            if (doc.RootElement.TryGetProperty("checks", out var checks)) {
                                foreach (var check in checks.EnumerateArray()) {
                                    var cid = check.GetProperty("correlation_id").GetString() ?? "";
                                    var allowed = Sent.Count % 2 == 0;
                                    Answers[cid] = allowed;
                                    Sent.Add(check.Clone());
                                    result[cid] = new Dictionary<string, object> {
                                        ["allowed"] = allowed,
                                        ["error"] = new Dictionary<string, object> { ["message"] = "answer " + cid },
                                    };
                                }
                            }
                        }
                        Reply(context, 200, JsonSerializer.Serialize(new Dictionary<string, object> { ["result"] = result }));
                    }
                    else {
                        Problems.Add("unexpected route " + request.HttpMethod + " " + path);
                        Reply(context, 404, "{\"code\":\"not_found\"}");
                    }
                }
            }

            private static void Reply(HttpListenerContext context, int status, string json) {
                var bytes = Encoding.UTF8.GetBytes(json);
                context.Response.StatusCode = status;
                context.Response.ContentType = "application/json";
                context.Response.ContentLength64 = bytes.Length;
                context.Response.OutputStream.Write(bytes, 0, bytes.Length);
                context.Response.OutputStream.Close();
            }

            public int ReadCount() {
                lock (Gate) {
                    return Reads;
                }
            }

            public List<JsonElement> SentChecks() {
                lock (Gate) {
                    return Sent.ToList();
                }
            }

            public void Dispose() {
                _listener.Stop();
                _listener.Close();
                try {
                    _loop.Wait(TimeSpan.FromSeconds(5));
                }
                catch (Exception) {
                }
            }
        }

        private static OpenFgaClient Client(Fixture fixture, bool withModel = true) =>
            new OpenFgaClient(new ClientConfiguration {
                ApiUrl = fixture.Url,
                StoreId = StoreId,
                AuthorizationModelId = withModel ? ModelId : null,
                MaxRetry = 2,
                MinWaitInMs = 1,
            });

        private static ClientBatchCheckOptions Options(bool on) {
            var options = new ClientBatchCheckOptions();
            if (!on) {
                return options;
            }
            var property = typeof(ClientBatchCheckOptions).GetProperty(Option);
            if (property == null || !property.CanWrite ||
                (property.PropertyType != typeof(bool?) && property.PropertyType != typeof(bool))) {
                Assert.Fail("option missing: ClientBatchCheckOptions." + Option + " (bool?)");
            }
            property!.SetValue(options, true);
            return options;
        }

        private static JsonElement? Get(JsonElement obj, string name) =>
            obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(name, out var v) && v.ValueKind != JsonValueKind.Null
                ? v
                : (JsonElement?)null;

        private static ClientBatchCheckRequest Request(JsonElement testCase) {
            var items = new List<ClientBatchCheckItem>();
            foreach (var check in testCase.GetProperty("checks").EnumerateArray()) {
                var item = new ClientBatchCheckItem {
                    User = check.GetProperty("user").GetString()!,
                    Relation = check.GetProperty("relation").GetString()!,
                    Object = check.GetProperty("object").GetString()!,
                    CorrelationId = check.GetProperty("id").GetString(),
                };
                if (Get(check, "context") is JsonElement context) {
                    item.Context = context.Clone();
                }
                if (Get(check, "contextual_tuples") is JsonElement tuples) {
                    var keys = new List<TupleKey>();
                    foreach (var t in tuples.EnumerateArray()) {
                        var key = new TupleKey {
                            User = t.GetProperty("user").GetString()!,
                            Relation = t.GetProperty("relation").GetString()!,
                            Object = t.GetProperty("object").GetString()!,
                        };
                        if (Get(t, "condition") is JsonElement condition) {
                            key.Condition = new RelationshipCondition { Name = condition.GetProperty("name").GetString()! };
                            if (Get(condition, "context") is JsonElement conditionContext) {
                                key.Condition.Context = conditionContext.Clone();
                            }
                        }
                        keys.Add(key);
                    }
                    item.ContextualTuples = new ContextualTupleKeys { TupleKeys = keys };
                }
                items.Add(item);
            }
            return new ClientBatchCheckRequest { Checks = items };
        }

        // Plain JSON values: numbers become doubles, objects sort their keys.
        private static object? Plain(JsonElement? maybe) {
            if (maybe is not JsonElement e) {
                return null;
            }
            switch (e.ValueKind) {
                case JsonValueKind.Object:
                    var d = new SortedDictionary<string, object?>(StringComparer.Ordinal);
                    foreach (var p in e.EnumerateObject()) {
                        d[p.Name] = Plain(p.Value);
                    }
                    return d;
                case JsonValueKind.Array:
                    return e.EnumerateArray().Select(x => Plain(x)).ToList();
                case JsonValueKind.Number:
                    return e.GetDouble();
                case JsonValueKind.String:
                    return e.GetString();
                case JsonValueKind.True:
                    return true;
                case JsonValueKind.False:
                    return false;
                default:
                    return null;
            }
        }

        private static object ObjectOrEmpty(JsonElement? e) =>
            e is JsonElement v && v.ValueKind == JsonValueKind.Object
                ? Plain(v)!
                : new SortedDictionary<string, object?>(StringComparer.Ordinal);

        private static List<object?> TupleKeys(JsonElement? items) {
            var out_ = new List<object?>();
            if (items is not JsonElement list || list.ValueKind != JsonValueKind.Array) {
                return out_;
            }
            foreach (var t in list.EnumerateArray()) {
                var key = new SortedDictionary<string, object?>(StringComparer.Ordinal) {
                    ["user"] = Plain(Get(t, "user")),
                    ["relation"] = Plain(Get(t, "relation")),
                    ["object"] = Plain(Get(t, "object")),
                };
                if (Get(t, "condition") is JsonElement condition) {
                    key["condition"] = new SortedDictionary<string, object?>(StringComparer.Ordinal) {
                        ["name"] = Plain(Get(condition, "name")),
                        ["context"] = ObjectOrEmpty(Get(condition, "context")),
                    };
                }
                out_.Add(key);
            }
            return out_;
        }

        private static SortedDictionary<string, object?> FromCase(JsonElement check) =>
            new SortedDictionary<string, object?>(StringComparer.Ordinal) {
                ["id"] = Plain(Get(check, "id")),
                ["user"] = Plain(Get(check, "user")),
                ["relation"] = Plain(Get(check, "relation")),
                ["object"] = Plain(Get(check, "object")),
                ["context"] = ObjectOrEmpty(Get(check, "context")),
                ["contextual_tuples"] = TupleKeys(Get(check, "contextual_tuples")),
            };

        private static SortedDictionary<string, object?> FromWire(JsonElement check) {
            var key = Get(check, "tuple_key") ?? default;
            var tuples = Get(check, "contextual_tuples") is JsonElement ct ? Get(ct, "tuple_keys") : null;
            return new SortedDictionary<string, object?>(StringComparer.Ordinal) {
                ["id"] = Plain(Get(check, "correlation_id")),
                ["user"] = Plain(Get(key, "user")),
                ["relation"] = Plain(Get(key, "relation")),
                ["object"] = Plain(Get(key, "object")),
                ["context"] = ObjectOrEmpty(Get(check, "context")),
                ["contextual_tuples"] = TupleKeys(tuples),
            };
        }

        // JSON equality. Numbers compare as doubles (1 equals 1.0), and a bool is never a number.
        private static bool Same(object? a, object? b) {
            if (a == null || b == null) {
                return a == null && b == null;
            }
            if (a is SortedDictionary<string, object?> da && b is SortedDictionary<string, object?> db) {
                return da.Count == db.Count && da.All(p => db.TryGetValue(p.Key, out var v) && Same(p.Value, v));
            }
            if (a is List<object?> la && b is List<object?> lb) {
                return la.Count == lb.Count && la.Zip(lb, Same).All(x => x);
            }
            return a.GetType() == b.GetType() && a.Equals(b);
        }

        private sealed class Want {
            public SortedDictionary<string, object?> Check = null!;
            public List<string> Members = null!;
        }

        private static List<Want> Unmerged(JsonElement testCase) =>
            testCase.GetProperty("checks").EnumerateArray()
                .Select(c => new Want { Check = FromCase(c), Members = new List<string> { c.GetProperty("id").GetString()! } })
                .ToList();

        private static List<Want> Expected(JsonElement testCase) =>
            testCase.GetProperty("expected_sent").EnumerateArray()
                .Select(s => new Want {
                    Check = FromCase(s),
                    Members = s.GetProperty("for").EnumerateArray().Select(m => m.GetString()!).ToList(),
                })
                .ToList();

        private static string Show(object? value) => JsonSerializer.Serialize(value, DeepJson);

        private static void AssertSent(Fixture fixture, List<Want> want, ClientBatchCheckResponse response) {
            Assert.True(fixture.Problems.Count == 0, string.Join("; ", fixture.Problems));
            var sent = fixture.SentChecks();
            Assert.True(sent.Count == want.Count,
                $"sent {sent.Count} checks, want {want.Count}\nsent: {Show(sent.Select(FromWire))}\nwant: {Show(want.Select(w => w.Check))}");
            for (var i = 0; i < want.Count; i++) {
                var got = FromWire(sent[i]);
                Assert.True(Same(got, want[i].Check), $"sent check {i} = {Show(got)}, want {Show(want[i].Check)}");
            }
            var results = response.Result.ToDictionary(r => r.CorrelationId);
            var members = 0;
            foreach (var w in want) {
                var wireId = (string)w.Check["id"]!;
                foreach (var member in w.Members) {
                    members++;
                    Assert.True(results.TryGetValue(member, out var r), "no result for " + member);
                    Assert.True(r!.Allowed == fixture.Answers[wireId], $"result for {member}: allowed, want the answer of {wireId}");
                    Assert.True(r.Error?.Message == "answer " + wireId,
                        $"result for {member}: error {r.Error?.Message}, want the answer of {wireId}");
                }
            }
            Assert.True(results.Count == members, $"got {results.Count} results, want one per caller check ({members})");
        }

        private static void AssertNothingSent(Fixture fixture) {
            Assert.True(fixture.Problems.Count == 0, string.Join("; ", fixture.Problems));
            Assert.True(fixture.SentChecks().Count == 0, "sent checks: " + Show(fixture.SentChecks().Select(FromWire)));
        }

        private static async Task AssertFails(Fixture fixture, JsonElement testCase, bool withModel) {
            var options = Options(true);
            using var client = Client(fixture, withModel);
            Exception? error = null;
            try {
                await client.BatchCheck(Request(testCase), options);
            }
            catch (Exception e) {
                error = e;
            }
            Assert.True(error != null, "BatchCheck succeeded, want an error");
        }

        [Fact]
        public void CasesFileIsNotEmpty() => Assert.NotEmpty(Cases.Value);

        [Theory]
        [MemberData(nameof(CaseNames))]
        public async Task OffUnchanged(string name) {
            var c = CaseNamed(name);
            using var fixture = new Fixture(c.GetProperty("model"));
            using var client = Client(fixture);
            var response = await client.BatchCheck(Request(c), Options(false));
            AssertSent(fixture, Unmerged(c), response);
            Assert.True(fixture.ReadCount() == 0, "model reads: " + fixture.ReadCount());
        }

        [Theory]
        [MemberData(nameof(CaseNames))]
        public async Task SharedCases(string name) {
            var options = Options(true);
            var c = CaseNamed(name);
            using var fixture = new Fixture(c.GetProperty("model"));
            using var client = Client(fixture);
            var response = await client.BatchCheck(Request(c), options);
            AssertSent(fixture, Expected(c), response);
            Assert.True(fixture.ReadCount() == 1, "model reads: " + fixture.ReadCount());
        }

        [Fact]
        public async Task OneRead() {
            var options = Options(true);
            var c = Cases.Value[0];
            using var fixture = new Fixture(c.GetProperty("model"));
            using var client = Client(fixture);
            await client.BatchCheck(Request(c), options);
            await client.BatchCheck(Request(c), Options(true));
            Assert.True(fixture.ReadCount() == 1, "model reads: " + fixture.ReadCount());
        }

        [Fact]
        public async Task NoModelId() {
            var c = Cases.Value[0];
            using var fixture = new Fixture(c.GetProperty("model"));
            await AssertFails(fixture, c, withModel: false);
            AssertNothingSent(fixture);
            Assert.True(fixture.ReadCount() == 0, "model reads: " + fixture.ReadCount());
        }

        [Fact]
        public async Task Read500() {
            var options = Options(true);
            var c = Cases.Value[0];
            using var fixture = new Fixture(c.GetProperty("model"), 500);
            using var client = Client(fixture);
            var response = await client.BatchCheck(Request(c), options);
            AssertSent(fixture, Unmerged(c), response);
            Assert.True(fixture.ReadCount() == 1, "model reads: " + fixture.ReadCount());
        }

        [Fact]
        public async Task Read403() {
            var c = Cases.Value[0];
            using var fixture = new Fixture(c.GetProperty("model"), 403);
            await AssertFails(fixture, c, withModel: true);
            AssertNothingSent(fixture);
            Assert.True(fixture.ReadCount() == 1, "model reads: " + fixture.ReadCount());
        }
    }
}

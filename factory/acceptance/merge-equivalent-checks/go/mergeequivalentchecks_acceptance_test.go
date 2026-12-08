// Black-box acceptance tests for merging equivalent checks in BatchCheck
// (RFC openfga/rfcs#40). Copied into an SDK checkout by run.sh, with the shared
// cases file next to it. Contract: ../contract.md.
//
// The option is set by reflection so that this file compiles against an SDK
// without it; cases that need the option then fail with "option missing".
package mergeequivalentchecks_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"

	openfga "github.com/openfga/go-sdk"
	"github.com/openfga/go-sdk/client"
)

const (
	optionName = "MergeEquivalentChecks"
	storeID    = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
	modelID    = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
)

var (
	modelPath = regexp.MustCompile(`^/stores/[^/]+/authorization-models/[^/]+$`)
	batchPath = regexp.MustCompile(`^/stores/[^/]+/batch-check$`)
)

// fakeServer answers model reads with one case's model and BatchCheck with a
// distinct answer per correlation ID, and records both.
type fakeServer struct {
	t          *testing.T
	server     *httptest.Server
	model      map[string]any
	readStatus int

	mu      sync.Mutex
	reads   int
	sent    []map[string]any
	answers map[string]bool
}

func newServer(t *testing.T, model map[string]any, readStatus int) *fakeServer {
	t.Helper()
	f := &fakeServer{t: t, model: model, readStatus: readStatus, answers: map[string]bool{}}
	f.server = httptest.NewServer(http.HandlerFunc(f.handle))
	t.Cleanup(f.server.Close)
	return f
}

func (f *fakeServer) handle(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	switch {
	case r.Method == http.MethodGet && modelPath.MatchString(r.URL.Path):
		f.mu.Lock()
		f.reads++
		f.mu.Unlock()
		switch f.readStatus {
		case 0:
			model := map[string]any{"id": modelID}
			for k, v := range f.model {
				model[k] = v
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"authorization_model": model})
		case http.StatusForbidden:
			w.WriteHeader(http.StatusForbidden)
			_, _ = io.WriteString(w, `{"code":"forbidden","message":"factory: read denied"}`)
		default:
			w.WriteHeader(f.readStatus)
			_, _ = io.WriteString(w, `{"code":"internal_error","message":"factory: read failed"}`)
		}
	case r.Method == http.MethodPost && batchPath.MatchString(r.URL.Path):
		var body struct {
			Checks []map[string]any `json:"checks"`
		}
		dec := json.NewDecoder(r.Body)
		dec.UseNumber()
		if err := dec.Decode(&body); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		result := map[string]any{}
		f.mu.Lock()
		for i, check := range body.Checks {
			id, _ := check["correlation_id"].(string)
			allowed := (len(f.sent)+i)%2 == 0
			f.answers[id] = allowed
			result[id] = map[string]any{"allowed": allowed, "error": map[string]any{"message": "answer " + id}}
		}
		f.sent = append(f.sent, body.Checks...)
		f.mu.Unlock()
		_ = json.NewEncoder(w).Encode(map[string]any{"result": result})
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

type sharedCase struct {
	Name         string           `json:"name"`
	Model        map[string]any   `json:"model"`
	Checks       []map[string]any `json:"checks"`
	ExpectedSent []map[string]any `json:"expected_sent"`
}

func loadCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile("equivalent-checks-cases.json")
	if err != nil {
		t.Fatalf("read cases: %v", err)
	}
	var file struct {
		Cases []sharedCase `json:"cases"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&file); err != nil {
		t.Fatalf("decode cases: %v", err)
	}
	if len(file.Cases) == 0 {
		t.Fatal("cases file is empty")
	}
	return file.Cases
}

func newClient(t *testing.T, f *fakeServer, withModel bool) *client.OpenFgaClient {
	t.Helper()
	cfg := &client.ClientConfiguration{
		ApiUrl:      f.server.URL,
		StoreId:     storeID,
		RetryParams: &openfga.RetryParams{MaxRetry: 2, MinWaitInMs: 1},
	}
	if withModel {
		cfg.AuthorizationModelId = modelID
	}
	c, err := client.NewSdkClient(cfg)
	if err != nil {
		t.Fatalf("new client: %v", err)
	}
	return c
}

// options returns BatchCheckOptions with the merge option set to on, or fails
// with "option missing" when the SDK doesn't have it.
func options(t *testing.T, on bool) client.BatchCheckOptions {
	t.Helper()
	opts := client.BatchCheckOptions{}
	if !on {
		return opts
	}
	field := reflect.ValueOf(&opts).Elem().FieldByName(optionName)
	if !field.IsValid() || field.Type() != reflect.TypeOf((*bool)(nil)) {
		t.Fatalf("option missing: client.BatchCheckOptions.%s (*bool)", optionName)
	}
	value := true
	field.Set(reflect.ValueOf(&value))
	return opts
}

func str(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}

func objectOrEmpty(v any) map[string]any {
	if m, ok := v.(map[string]any); ok {
		return m
	}
	return map[string]any{}
}

func tupleKeys(raw []any) []any {
	out := []any{}
	for _, item := range raw {
		tuple := item.(map[string]any)
		key := map[string]any{"user": tuple["user"], "relation": tuple["relation"], "object": tuple["object"]}
		if cond, ok := tuple["condition"].(map[string]any); ok {
			key["condition"] = map[string]any{"name": cond["name"], "context": objectOrEmpty(cond["context"])}
		}
		out = append(out, key)
	}
	return out
}

// fromCase is the canonical form of a check in the cases file.
func fromCase(check map[string]any) map[string]any {
	tuples, _ := check["contextual_tuples"].([]any)
	return map[string]any{
		"id": check["id"], "user": check["user"], "relation": check["relation"], "object": check["object"],
		"context": objectOrEmpty(check["context"]), "contextual_tuples": tupleKeys(tuples),
	}
}

// fromWire is the canonical form of a check as sent in a BatchCheck request.
func fromWire(check map[string]any) map[string]any {
	key := objectOrEmpty(check["tuple_key"])
	tuples, _ := objectOrEmpty(check["contextual_tuples"])["tuple_keys"].([]any)
	return map[string]any{
		"id": check["correlation_id"], "user": key["user"], "relation": key["relation"], "object": key["object"],
		"context": objectOrEmpty(check["context"]), "contextual_tuples": tupleKeys(tuples),
	}
}

// same compares JSON values. Numbers compare as doubles, so 1 equals 1.0.
// Absent context and contextual tuples were already mapped to {} and [].
func same(a, b any) bool {
	switch x := a.(type) {
	case json.Number:
		y, ok := b.(json.Number)
		if !ok {
			return false
		}
		fx, ex := strconv.ParseFloat(string(x), 64)
		fy, ey := strconv.ParseFloat(string(y), 64)
		return ex == nil && ey == nil && fx == fy
	case map[string]any:
		y, ok := b.(map[string]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for k, v := range x {
			w, ok := y[k]
			if !ok || !same(v, w) {
				return false
			}
		}
		return true
	case []any:
		y, ok := b.([]any)
		if !ok || len(x) != len(y) {
			return false
		}
		for i := range x {
			if !same(x[i], y[i]) {
				return false
			}
		}
		return true
	default:
		return reflect.DeepEqual(a, b)
	}
}

func show(v any) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func sdkChecks(c sharedCase) []client.ClientBatchCheckItem {
	items := make([]client.ClientBatchCheckItem, 0, len(c.Checks))
	for _, check := range c.Checks {
		item := client.ClientBatchCheckItem{
			User: str(check, "user"), Relation: str(check, "relation"), Object: str(check, "object"),
			CorrelationId: str(check, "id"),
		}
		if ctx, ok := check["context"].(map[string]any); ok {
			item.Context = &ctx
		}
		if raw, ok := check["contextual_tuples"].([]any); ok {
			item.ContextualTuples = []client.ClientContextualTupleKey{}
			for _, t := range raw {
				tuple := t.(map[string]any)
				key := client.ClientContextualTupleKey{User: str(tuple, "user"), Relation: str(tuple, "relation"), Object: str(tuple, "object")}
				if cond, ok := tuple["condition"].(map[string]any); ok {
					key.Condition = &openfga.RelationshipCondition{Name: str(cond, "name")}
					if ctx, ok := cond["context"].(map[string]any); ok {
						key.Condition.Context = &ctx
					}
				}
				item.ContextualTuples = append(item.ContextualTuples, key)
			}
		}
		items = append(items, item)
	}
	return items
}

func batchCheck(c *client.OpenFgaClient, sc sharedCase, opts client.BatchCheckOptions) (*openfga.BatchCheckResponse, error) {
	return c.BatchCheck(context.Background()).Body(client.ClientBatchCheckRequest{Checks: sdkChecks(sc)}).Options(opts).Execute()
}

// assertSent checks the sent list against want (canonical form, with "for"),
// and that every caller check got the answer of the sent check that covers it.
func assertSent(t *testing.T, f *fakeServer, want []map[string]any, resp *openfga.BatchCheckResponse) {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.sent) != len(want) {
		t.Fatalf("sent %d checks, want %d\nsent: %s\nwant: %s", len(f.sent), len(want), show(f.sent), show(want))
	}
	for i, w := range want {
		got := fromWire(f.sent[i])
		exp := map[string]any{}
		for k, v := range w {
			if k != "for" {
				exp[k] = v
			}
		}
		if !same(got, exp) {
			t.Errorf("sent check %d = %s, want %s", i, show(got), show(exp))
		}
	}
	if resp == nil || resp.Result == nil {
		t.Fatal("no result")
	}
	results := *resp.Result
	for _, w := range want {
		sentID := w["id"].(string)
		for _, member := range w["for"].([]any) {
			id := member.(string)
			r, ok := results[id]
			if !ok {
				t.Errorf("no result for %q", id)
				continue
			}
			if r.Allowed == nil || *r.Allowed != f.answers[sentID] {
				t.Errorf("result for %q: allowed = %v, want the answer of %q (%v)", id, r.Allowed, sentID, f.answers[sentID])
			}
			if r.Error == nil || r.Error.Message == nil || *r.Error.Message != "answer "+sentID {
				t.Errorf("result for %q: error = %s, want the answer of %q", id, show(r.Error), sentID)
			}
		}
	}
	if len(results) != countMembers(want) {
		t.Errorf("got %d results, want one per caller check (%d)", len(results), countMembers(want))
	}
}

func countMembers(want []map[string]any) int {
	n := 0
	for _, w := range want {
		n += len(w["for"].([]any))
	}
	return n
}

// unmerged is the sent list when every check goes out as written.
func unmerged(sc sharedCase) []map[string]any {
	out := make([]map[string]any, 0, len(sc.Checks))
	for _, check := range sc.Checks {
		w := fromCase(check)
		w["for"] = []any{check["id"]}
		out = append(out, w)
	}
	return out
}

func expected(sc sharedCase) []map[string]any {
	out := make([]map[string]any, 0, len(sc.ExpectedSent))
	for _, s := range sc.ExpectedSent {
		w := fromCase(s)
		w["for"] = s["for"]
		out = append(out, w)
	}
	return out
}

func assertNothingSent(t *testing.T, f *fakeServer) {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.sent) != 0 {
		t.Errorf("sent %d checks, want none: %s", len(f.sent), show(f.sent))
	}
}

func assertReads(t *testing.T, f *fakeServer, want int) {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.reads != want {
		t.Errorf("model reads = %d, want %d", f.reads, want)
	}
}

func TestMergeEquivalentChecks(t *testing.T) {
	cases := loadCases(t)

	t.Run("off-unchanged", func(t *testing.T) {
		for _, sc := range cases {
			t.Run(sc.Name, func(t *testing.T) {
				f := newServer(t, sc.Model, 0)
				resp, err := batchCheck(newClient(t, f, true), sc, options(t, false))
				if err != nil {
					t.Fatalf("batch check: %v", err)
				}
				assertSent(t, f, unmerged(sc), resp)
				assertReads(t, f, 0)
			})
		}
	})

	t.Run("shared-cases", func(t *testing.T) {
		opts := options(t, true)
		for _, sc := range cases {
			t.Run(sc.Name, func(t *testing.T) {
				f := newServer(t, sc.Model, 0)
				resp, err := batchCheck(newClient(t, f, true), sc, opts)
				if err != nil {
					t.Fatalf("batch check: %v", err)
				}
				assertSent(t, f, expected(sc), resp)
				assertReads(t, f, 1)
			})
		}
	})

	t.Run("one-read", func(t *testing.T) {
		opts := options(t, true)
		f := newServer(t, cases[0].Model, 0)
		c := newClient(t, f, true)
		for i := 0; i < 2; i++ {
			if _, err := batchCheck(c, cases[0], opts); err != nil {
				t.Fatalf("call %d: %v", i+1, err)
			}
		}
		assertReads(t, f, 1)
	})

	t.Run("no-model-id", func(t *testing.T) {
		opts := options(t, true)
		f := newServer(t, cases[0].Model, 0)
		if _, err := batchCheck(newClient(t, f, false), cases[0], opts); err == nil {
			t.Fatal("batch check without a model ID succeeded, want a validation error")
		}
		assertNothingSent(t, f)
		assertReads(t, f, 0)
	})

	t.Run("read-500", func(t *testing.T) {
		opts := options(t, true)
		sc := cases[0]
		f := newServer(t, sc.Model, http.StatusInternalServerError)
		resp, err := batchCheck(newClient(t, f, true), sc, opts)
		if err != nil {
			t.Fatalf("batch check: %v (a failed model read must fall back to sending unmerged)", err)
		}
		assertSent(t, f, unmerged(sc), resp)
		assertReads(t, f, 1)
	})

	t.Run("read-403", func(t *testing.T) {
		opts := options(t, true)
		f := newServer(t, cases[0].Model, http.StatusForbidden)
		_, err := batchCheck(newClient(t, f, true), cases[0], opts)
		if err == nil {
			t.Fatal("batch check succeeded after a 403 model read, want the 403 error")
		}
		if !strings.Contains(fmt.Sprint(err), "403") && !strings.Contains(strings.ToLower(fmt.Sprint(err)), "forbidden") {
			t.Logf("error does not mention 403: %v", err)
		}
		assertNothingSent(t, f)
		assertReads(t, f, 1)
	})
}

package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

const schemaPath = "../schema/scenario.schema.json"

func loadAll(t *testing.T) map[string]*Scenario {
	t.Helper()
	list, err := LoadScenarios("../scenarios", schemaPath)
	if err != nil {
		t.Fatal(err)
	}
	byID := map[string]*Scenario{}
	for _, s := range list {
		byID[s.ID] = s
	}
	return byID
}

func TestScenariosAreValid(t *testing.T) {
	byID := loadAll(t)
	for _, s := range byID {
		if s.Pending() && s.Question == "" {
			t.Errorf("%s: pending without a question", s.ID)
		}
	}
}

func TestLintRejects(t *testing.T) {
	cases := map[string]struct{ path, body, want string }{
		"id must match path": {"auth/a.yaml", `id: auth/b
title: A title that is long enough
source: https://example.com
decision: settled
requires: [auth.client_credentials]
steps: [{call: check, user: "user:anne"}]
expect: {api_requests: 1}
`, "must match the path"},
		"pending needs a question": {"auth/a.yaml", `id: auth/a
title: A title that is long enough
source: https://example.com
decision: pending
requires: [auth.client_credentials]
steps: [{call: check, user: "user:anne"}]
expect: {api_requests: 1}
`, "question"},
		"custom claims need the capability": {"auth/a.yaml", `id: auth/a
title: A title that is long enough
source: https://example.com
decision: settled
requires: [auth.client_credentials]
client: {custom_claims: {org: x}}
steps: [{call: check, user: "user:anne"}]
expect: {api_requests: 1}
`, "auth.custom_claims"},
		"empty expect": {"auth/a.yaml", `id: auth/a
title: A title that is long enough
source: https://example.com
decision: settled
requires: [auth.client_credentials]
steps: [{call: check, user: "user:anne"}]
expect: {}
`, "minProperties"},
		"results per step": {"auth/a.yaml", `id: auth/a
title: A title that is long enough
source: https://example.com
decision: settled
requires: [auth.client_credentials]
steps: [{call: check, user: "user:anne"}, {call: check, user: "user:bob"}]
expect: {results: [{kind: value}]}
`, "1 entries for 2 steps"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, tc.path)
			_ = os.MkdirAll(filepath.Dir(path), 0o755)
			if err := os.WriteFile(path, []byte(tc.body), 0o644); err != nil {
				t.Fatal(err)
			}
			_, err := LoadScenarios(dir, schemaPath)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("got %v, want an error containing %q", err, tc.want)
			}
		})
	}
}

func TestMockFoldsBasicAuth(t *testing.T) {
	s := &Scenario{}
	s.applyDefaults()
	m := NewMock(s)
	defer m.Close()
	post := func(form url.Values, user, pass string) {
		req, _ := http.NewRequest(http.MethodPost, m.URL()+"/oauth/token", strings.NewReader(form.Encode()))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		if user != "" {
			req.SetBasicAuth(url.QueryEscape(user), url.QueryEscape(pass))
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
	}
	post(url.Values{"grant_type": {"client_credentials"}}, "factory client", "s&cret")
	post(url.Values{"client_id": {"other"}}, "factory-client", "x")
	tokens, _, _ := m.Snapshot()
	if got := tokens[0].Form; got["client_id"] != "factory client" || got["client_secret"] != "s&cret" {
		t.Errorf("basic auth not folded in: %v", got)
	}
	if got := tokens[1].Form["client_id"]; got != "other (form) and factory-client (basic auth)" {
		t.Errorf("conflict not reported: %q", got)
	}
}

// fakeSDK speaks the adapter protocol with a tiny client. reuse turns token
// caching on, so the same scenario can pass and fail.
type fakeSDK struct {
	reuse bool
	mu    sync.Mutex
	cfgs  map[string]ClientConfig
	token map[string]string
}

func (f *fakeSDK) handler() http.Handler {
	f.cfgs, f.token = map[string]ClientConfig{}, map[string]string{}
	mux := http.NewServeMux()
	reply := func(w http.ResponseWriter, v any) { _ = json.NewEncoder(w).Encode(v) }
	mux.HandleFunc("GET /capabilities", func(w http.ResponseWriter, r *http.Request) {
		reply(w, Capabilities{SDK: "fake", Version: "0.0.0", Variants: map[string][]string{"default": {"auth.client_credentials"}}})
	})
	mux.HandleFunc("POST /create_client", func(w http.ResponseWriter, r *http.Request) {
		var cfg ClientConfig
		_ = json.NewDecoder(r.Body).Decode(&cfg)
		if cfg.Credentials.APIAudience == "" {
			w.WriteHeader(http.StatusBadRequest)
			reply(w, map[string]string{"error": "sdk: apiAudience is required"})
			return
		}
		f.mu.Lock()
		id := "c" + string(rune('0'+len(f.cfgs)))
		f.cfgs[id] = cfg
		f.mu.Unlock()
		reply(w, map[string]string{"client": id})
	})
	mux.HandleFunc("POST /call", func(w http.ResponseWriter, r *http.Request) {
		var req CallRequest
		_ = json.NewDecoder(r.Body).Decode(&req)
		f.mu.Lock()
		cfg := f.cfgs[req.Client]
		f.mu.Unlock()
		var results []CallResult
		for i := 0; i < req.Parallel; i++ {
			results = append(results, f.check(req.Client, cfg))
		}
		reply(w, map[string]any{"results": results})
	})
	mux.HandleFunc("POST /close", func(w http.ResponseWriter, r *http.Request) { reply(w, map[string]string{}) })
	return mux
}

func (f *fakeSDK) check(client string, cfg ClientConfig) CallResult {
	f.mu.Lock()
	token := f.token[client]
	f.mu.Unlock()
	if token == "" || !f.reuse {
		c := cfg.Credentials
		resp, err := http.PostForm(c.APITokenIssuer, url.Values{
			"client_id": {c.ClientID}, "client_secret": {c.ClientSecret},
			"grant_type": {"client_credentials"}, "audience": {c.APIAudience},
		})
		if err != nil {
			return CallResult{Kind: "error", Message: err.Error()}
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return CallResult{Kind: "error", Status: resp.StatusCode}
		}
		var body struct {
			AccessToken string `json:"access_token"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&body)
		token = body.AccessToken
		f.mu.Lock()
		f.token[client] = token
		f.mu.Unlock()
	}
	req, _ := http.NewRequest(http.MethodPost, cfg.APIURL+"/stores/"+cfg.StoreID+"/check", strings.NewReader("{}"))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return CallResult{Kind: "error", Message: err.Error()}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, resp.Body)
		return CallResult{Kind: "error", Status: resp.StatusCode}
	}
	var body struct {
		Allowed bool `json:"allowed"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&body)
	return CallResult{Kind: "value", Allowed: &body.Allowed}
}

func runFake(t *testing.T, reuse bool, ids ...string) *RunResult {
	t.Helper()
	byID := loadAll(t)
	var list []*Scenario
	for _, id := range ids {
		list = append(list, byID[id])
	}
	server := httptest.NewServer((&fakeSDK{reuse: reuse}).handler())
	defer server.Close()
	result, err := Run(ConnectAdapter(server.URL), list, "", func(string, ...any) {})
	if err != nil {
		t.Fatal(err)
	}
	return result
}

func statuses(r *RunResult) map[string]string {
	out := map[string]string{}
	for _, res := range r.Variants[0].Results {
		out[res.ID] = res.Status + " " + strings.Join(res.Reasons, "; ")
	}
	return out
}

func TestRunEndToEnd(t *testing.T) {
	good := statuses(runFake(t, true, "auth/token-reuse", "auth/token-form", "auth/token-denied-401", "auth/token-form-no-audience", "custom-claims/sent"))
	want := map[string]string{
		"auth/token-reuse":            "pass ",
		"auth/token-form":             "pass ",
		"auth/token-denied-401":       "pass ",
		"auth/token-form-no-audience": "fail client rejected the configuration: apiAudience is required",
		"custom-claims/sent":          "unsupported missing capability `auth.custom_claims`",
	}
	for id, w := range want {
		if good[id] != w {
			t.Errorf("%s: got %q, want %q", id, good[id], w)
		}
	}
	bad := statuses(runFake(t, false, "auth/token-reuse"))
	if got := bad["auth/token-reuse"]; got != "fail token requests: got 2, want 1" {
		t.Errorf("no-reuse fake: got %q", got)
	}
}

func result(sdk string, variants map[string]map[string]string) *RunResult {
	r := &RunResult{Harness: harnessVersion, SDK: sdk, Version: "1"}
	for v, byID := range variants {
		vr := VariantResult{Variant: v}
		for id, status := range byID {
			vr.Results = append(vr.Results, ScenarioResult{ID: id, Status: status})
		}
		r.Variants = append(r.Variants, vr)
	}
	return r
}

func TestMatrix(t *testing.T) {
	byID := loadAll(t)
	scenarios := []*Scenario{byID["custom-claims/sent"], byID["custom-claims/empty-map"], byID["retry/rate-limit-reset-fallback"], byID["custom-claims/no-audience"]}
	runs := []*RunResult{
		result("js", map[string]map[string]string{"default": {"custom-claims/sent": "pass", "custom-claims/empty-map": "pass", "retry/rate-limit-reset-fallback": "fail", "custom-claims/no-audience": "fail"}}),
		result("go", map[string]map[string]string{"default": {"custom-claims/sent": "unsupported", "custom-claims/empty-map": "unsupported", "retry/rate-limit-reset-fallback": "pass", "custom-claims/no-audience": "unsupported"}}),
		result("python", map[string]map[string]string{
			"async": {"custom-claims/sent": "pass", "custom-claims/empty-map": "pass", "retry/rate-limit-reset-fallback": "fail", "custom-claims/no-audience": "unsupported"},
			"sync":  {"custom-claims/sent": "fail", "custom-claims/empty-map": "pass", "retry/rate-limit-reset-fallback": "fail", "custom-claims/no-audience": "unsupported"},
		}),
	}
	m := BuildMatrix(scenarios, runs, "abc")
	if len(m.PortRequests) != 2 {
		t.Fatalf("port requests: %+v", m.PortRequests)
	}
	goReq, pyReq := m.PortRequests[0], m.PortRequests[1]
	if goReq.SDK != "go" || goReq.ChangeID != "custom-claims" || strings.Join(goReq.Scenarios, ",") != "custom-claims/sent,custom-claims/empty-map" || strings.Join(goReq.Reference, ",") != "js,python" {
		t.Errorf("go request: %+v", goReq)
	}
	if pyReq.SDK != "python" || strings.Join(pyReq.Columns, ",") != "python (sync)" || strings.Join(pyReq.Reference, ",") != "js" {
		t.Errorf("python request: %+v", pyReq)
	}
	if len(m.Drift) != 1 || m.Drift[0].ID != "retry/rate-limit-reset-fallback" || strings.Join(m.Drift[0].Pass, ",") != "go" {
		t.Errorf("drift: %+v", m.Drift)
	}
	if strings.Join(m.NoReference, ",") != "custom-claims/no-audience" {
		t.Errorf("no reference: %v", m.NoReference)
	}
	md := m.Markdown()
	for _, want := range []string{"| `custom-claims/sent` |", "python (sync)", "**fail**", "Port requests", "Drift"} {
		if !strings.Contains(md, want) {
			t.Errorf("markdown misses %q:\n%s", want, md)
		}
	}
}

func TestCheckRequire(t *testing.T) {
	r := result("python", map[string]map[string]string{"async": {"a/b": "fail", "a/c": "unsupported"}})
	if err := checkRequire(r, "fail"); err != nil {
		t.Errorf("fail and unsupported should meet -require fail: %v", err)
	}
	if err := checkRequire(r, "pass"); err == nil {
		t.Error("-require pass should reject a failure")
	}
	r.Variants[0].Results[0].Status = "error"
	if err := checkRequire(r, "fail"); err == nil || !strings.Contains(err.Error(), "is error") {
		t.Errorf("an adapter error proves nothing: %v", err)
	}
}

package main

import (
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"
)

const harnessVersion = "factory-conformance/1"

type ScenarioResult struct {
	ID         string   `json:"id"`
	Decision   string   `json:"decision"`
	Status     string   `json:"status"`
	Reasons    []string `json:"reasons,omitempty"`
	DurationMs int64    `json:"duration_ms"`
}

type VariantResult struct {
	Variant      string           `json:"variant"`
	Capabilities []string         `json:"capabilities"`
	Results      []ScenarioResult `json:"results"`
}

type RunResult struct {
	Harness  string          `json:"harness"`
	SDK      string          `json:"sdk"`
	Version  string          `json:"version"`
	Ref      string          `json:"ref,omitempty"`
	Variants []VariantResult `json:"variants"`
}

// Run executes every scenario against every variant the adapter reports.
func Run(adapter *Adapter, scenarios []*Scenario, ref string, logf func(string, ...any)) (*RunResult, error) {
	caps, err := adapter.Capabilities()
	if err != nil {
		return nil, err
	}
	out := &RunResult{Harness: harnessVersion, SDK: caps.SDK, Version: caps.Version, Ref: ref}
	variants := make([]string, 0, len(caps.Variants))
	for v := range caps.Variants {
		variants = append(variants, v)
	}
	sort.Strings(variants)
	for _, variant := range variants {
		have := caps.Variants[variant]
		vr := VariantResult{Variant: variant, Capabilities: append([]string(nil), have...)}
		sort.Strings(vr.Capabilities)
		for _, s := range scenarios {
			start := time.Now()
			status, reasons := runScenario(adapter, variant, have, s)
			res := ScenarioResult{ID: s.ID, Decision: s.Decision, Status: status, Reasons: reasons, DurationMs: time.Since(start).Milliseconds()}
			logf("%s %s: %s %s", caps.SDK, variant, s.ID, status)
			for _, r := range reasons {
				logf("    %s", r)
			}
			vr.Results = append(vr.Results, res)
		}
		out.Variants = append(out.Variants, vr)
	}
	return out, nil
}

func runScenario(adapter *Adapter, variant string, have []string, s *Scenario) (string, []string) {
	var missing []string
	for _, need := range s.Requires {
		if !contains(have, need) {
			missing = append(missing, "missing capability `"+need+"`")
		}
	}
	if len(missing) > 0 {
		return "unsupported", missing
	}
	mock := NewMock(s)
	defer mock.Close()
	client, err := adapter.CreateClient(clientConfig(s, variant, mock.URL()))
	if err != nil {
		var ae *AdapterError
		if errors.As(err, &ae) && strings.HasPrefix(ae.Message, "unsupported:") {
			return "unsupported", []string{ae.Message}
		}
		// The SDK itself refused a valid configuration: a real difference, not a harness problem.
		if errors.As(err, &ae) && strings.HasPrefix(ae.Message, "sdk:") {
			return "fail", []string{"client rejected the configuration: " + strings.TrimSpace(strings.TrimPrefix(ae.Message, "sdk:"))}
		}
		return "error", []string{"create_client: " + err.Error()}
	}
	results := make([][]CallResult, 0, len(s.Steps))
	for i, step := range s.Steps {
		got, err := adapter.Call(CallRequest{
			Client:     client,
			Call:       step.Call,
			Request:    map[string]any{"user": step.User, "relation": "viewer", "object": "document:factory"},
			Parallel:   step.Parallel,
			DeadlineMs: step.DeadlineMs,
		})
		if err != nil {
			_ = adapter.Close(client)
			return "error", []string{fmt.Sprintf("step %d: %v", i+1, err)}
		}
		results = append(results, got)
	}
	tokens, api, unexpected := mock.Snapshot()
	_ = adapter.Close(client)
	reasons := Evaluate(s, results, tokens, api, unexpected)
	if len(reasons) > 0 {
		return "fail", reasons
	}
	return "pass", nil
}

func clientConfig(s *Scenario, variant, base string) ClientConfig {
	cfg := ClientConfig{
		Variant:              variant,
		APIURL:               base,
		StoreID:              defaultStoreID,
		AuthorizationModelID: defaultModelID,
		TimeoutMs:            10000,
		Credentials:          CredentialConfig{Method: s.Client.Credentials},
		Retry:                s.Client.Retry,
	}
	if s.Client.Credentials == "client_credentials" {
		cfg.Credentials.ClientID = defaultClientID
		cfg.Credentials.ClientSecret = defaultClientSecret
		cfg.Credentials.APITokenIssuer = base + "/oauth/token"
		if s.Client.Audience == nil || *s.Client.Audience {
			cfg.Credentials.APIAudience = defaultAudience
		}
		cfg.Credentials.Scopes = s.Client.Scopes
		cfg.Credentials.CustomClaims = s.Client.CustomClaims
	}
	return cfg
}

// Evaluate returns one reason per failed assertion. No reasons means pass.
func Evaluate(s *Scenario, results [][]CallResult, tokens []TokenRequest, api []APIRequest, unexpected []string) []string {
	var reasons []string
	fail := func(format string, args ...any) { reasons = append(reasons, fmt.Sprintf(format, args...)) }
	e := s.Expect
	for i, want := range e.Results {
		if n := s.Steps[i].Parallel; len(results[i]) != n {
			fail("step %d: adapter returned %d result(s) for %d call(s)", i+1, len(results[i]), n)
			continue
		}
		for j, got := range results[i] {
			if msg := matchResult(want, got); msg != "" {
				where := fmt.Sprintf("step %d", i+1)
				if len(results[i]) > 1 {
					where += fmt.Sprintf(" call %d", j+1)
				}
				fail("%s: %s", where, msg)
				break
			}
		}
	}
	for _, u := range unexpected {
		fail("unexpected request %s", u)
	}
	if e.TokenRequests != nil && !e.TokenRequests.Check(len(tokens)) {
		fail("token requests: got %d, want %s", len(tokens), e.TokenRequests)
	}
	if e.APIRequests != nil && !e.APIRequests.Check(len(api)) {
		fail("API requests: got %d, want %s", len(api), e.APIRequests)
	}
	if e.TokenForm != nil {
		if len(tokens) == 0 {
			fail("token form: no token request was made")
		}
		for j, t := range tokens {
			if diff := formDiff(e.TokenForm, t.Form); diff != "" {
				fail("token request %d form: %s", j+1, diff)
				break
			}
		}
	}
	for _, key := range e.TokenFormAbsent {
		for j, t := range tokens {
			if v, ok := t.Form[key]; ok {
				fail("token request %d sends `%s=%s`, want no `%s`", j+1, key, v, key)
				break
			}
		}
	}
	if e.APIAuthorization != "" {
		for j, r := range api {
			if r.Authorization != e.APIAuthorization {
				fail("API request %d Authorization: got %q, want %q", j+1, r.Authorization, e.APIAuthorization)
				break
			}
		}
	}
	if e.RetryGapMs != nil {
		if len(api) < 2 {
			fail("retry gap: got %d API request(s), want a retry", len(api))
		} else if gap := int(api[1].At.Sub(api[0].At).Milliseconds()); !e.RetryGapMs.Check(gap) {
			fail("retry gap: got %d ms, want %s ms", gap, e.RetryGapMs)
		}
	}
	return reasons
}

func matchResult(want ResultExpect, got CallResult) string {
	if got.Kind != want.Kind {
		return fmt.Sprintf("got %s, want %s", describe(got), want.Kind)
	}
	if want.Allowed != nil && (got.Allowed == nil || *got.Allowed != *want.Allowed) {
		return fmt.Sprintf("got %s, want allowed=%v", describe(got), *want.Allowed)
	}
	if want.Status != 0 && got.Status != want.Status {
		return fmt.Sprintf("got %s, want status %d", describe(got), want.Status)
	}
	return ""
}

func describe(r CallResult) string {
	switch r.Kind {
	case "value":
		if r.Allowed != nil {
			return fmt.Sprintf("value allowed=%v", *r.Allowed)
		}
		return "value"
	case "error":
		text := "error"
		if r.Status != 0 {
			text += fmt.Sprintf(" %d", r.Status)
		}
		if r.Type != "" {
			text += " (" + r.Type + ")"
		}
		if r.Message != "" {
			text += ": " + truncate(r.Message, 160)
		}
		return text
	}
	return r.Kind
}

func formDiff(want, got map[string]string) string {
	keys := map[string]bool{}
	for k := range want {
		keys[k] = true
	}
	for k := range got {
		keys[k] = true
	}
	ordered := make([]string, 0, len(keys))
	for k := range keys {
		ordered = append(ordered, k)
	}
	sort.Strings(ordered)
	var parts []string
	for _, k := range ordered {
		w, inWant := want[k]
		g, inGot := got[k]
		switch {
		case inWant && !inGot:
			parts = append(parts, fmt.Sprintf("missing `%s`", k))
		case !inWant && inGot:
			parts = append(parts, fmt.Sprintf("extra `%s=%s`", k, g))
		case w != g:
			parts = append(parts, fmt.Sprintf("`%s` is %q, want %q", k, g, w))
		}
	}
	return strings.Join(parts, ", ")
}

func truncate(s string, n int) string {
	s = oneLine(s)
	if len(s) <= n {
		return s
	}
	return s[:n] + "..."
}

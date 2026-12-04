package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"time"
)

// TokenRequest is one call to the token endpoint. Form holds the decoded
// fields, with HTTP Basic credentials folded in as client_id and client_secret.
type TokenRequest struct {
	At   time.Time         `json:"at"`
	Form map[string]string `json:"form"`
}

type APIRequest struct {
	At            time.Time `json:"at"`
	Path          string    `json:"path"`
	Authorization string    `json:"authorization"`
}

// Mock plays the token issuer and the FGA API for one scenario run.
type Mock struct {
	server     *httptest.Server
	scenario   *Scenario
	mu         sync.Mutex
	tokens     []TokenRequest
	api        []APIRequest
	unexpected []string
}

func NewMock(s *Scenario) *Mock {
	m := &Mock{scenario: s}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /oauth/token", m.token)
	mux.HandleFunc("POST /stores/{store}/check", m.check)
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		m.mu.Lock()
		m.unexpected = append(m.unexpected, r.Method+" "+r.URL.Path)
		m.mu.Unlock()
		http.Error(w, `{"code":"not_found","message":"unexpected request"}`, http.StatusNotFound)
	})
	m.server = httptest.NewServer(mux)
	return m
}

func (m *Mock) URL() string { return m.server.URL }

func (m *Mock) Close() { m.server.CloseClientConnections(); m.server.Close() }

func (m *Mock) Snapshot() ([]TokenRequest, []APIRequest, []string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return append([]TokenRequest(nil), m.tokens...), append([]APIRequest(nil), m.api...), append([]string(nil), m.unexpected...)
}

func (m *Mock) token(w http.ResponseWriter, r *http.Request) {
	form := tokenForm(r)
	m.mu.Lock()
	index := len(m.tokens)
	m.tokens = append(m.tokens, TokenRequest{At: time.Now(), Form: form})
	m.mu.Unlock()
	reply := pick(m.scenario.Server.Token, index)
	body := reply.Body
	if body == nil {
		if reply.Status < 300 {
			body = map[string]any{"access_token": defaultToken, "token_type": "Bearer", "expires_in": 3600}
		} else {
			body = map[string]any{"error": "access_denied", "error_description": "Unauthorized"}
		}
	}
	respond(w, reply, body)
}

func (m *Mock) check(w http.ResponseWriter, r *http.Request) {
	_, _ = io.Copy(io.Discard, r.Body)
	m.mu.Lock()
	index := len(m.api)
	m.api = append(m.api, APIRequest{At: time.Now(), Path: r.URL.Path, Authorization: r.Header.Get("Authorization")})
	m.mu.Unlock()
	reply := pick(m.scenario.Server.Check, index)
	body := reply.Body
	if body == nil {
		if reply.Status < 300 {
			body = map[string]any{"allowed": true, "resolution": ""}
		} else {
			body = map[string]any{"code": errorCode(reply.Status), "message": "factory mock error"}
		}
	}
	respond(w, reply, body)
}

func pick(replies []Reply, index int) Reply {
	if index >= len(replies) {
		return replies[len(replies)-1]
	}
	return replies[index]
}

func respond(w http.ResponseWriter, reply Reply, body any) {
	if reply.DelayMs > 0 {
		time.Sleep(time.Duration(reply.DelayMs) * time.Millisecond)
	}
	for k, v := range reply.Headers {
		w.Header().Set(k, v)
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(reply.Status)
	_ = json.NewEncoder(w).Encode(body)
}

func errorCode(status int) string {
	switch status {
	case http.StatusTooManyRequests:
		return "rate_limit_exceeded"
	case http.StatusUnauthorized:
		return "unauthenticated"
	case http.StatusForbidden:
		return "forbidden"
	}
	if status >= 500 {
		return "internal_error"
	}
	return "validation_error"
}

// tokenForm decodes the token request. Values with more than one entry are
// joined with a comma, so a duplicated field shows up in the comparison.
func tokenForm(r *http.Request) map[string]string {
	raw, _ := io.ReadAll(r.Body)
	values, err := url.ParseQuery(string(raw))
	form := map[string]string{}
	if err != nil {
		form["_unparsed"] = string(raw)
	}
	for k, v := range values {
		form[k] = strings.Join(v, ",")
	}
	if user, pass, ok := basicAuth(r); ok {
		merge(form, "client_id", user)
		merge(form, "client_secret", pass)
	}
	return form
}

func merge(form map[string]string, key, value string) {
	if existing, ok := form[key]; ok && existing != value {
		form[key] = fmt.Sprintf("%s (form) and %s (basic auth)", existing, value)
		return
	}
	form[key] = value
}

// basicAuth decodes RFC 6749 section 2.3.1 credentials, which are
// form-urlencoded before the Base64 step.
func basicAuth(r *http.Request) (string, string, bool) {
	header := r.Header.Get("Authorization")
	if !strings.HasPrefix(header, "Basic ") {
		return "", "", false
	}
	decoded, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(header, "Basic "))
	if err != nil {
		return "", "", false
	}
	user, pass, ok := strings.Cut(string(decoded), ":")
	if !ok {
		return "", "", false
	}
	if u, err := url.QueryUnescape(user); err == nil {
		user = u
	}
	if p, err := url.QueryUnescape(pass); err == nil {
		pass = p
	}
	return user, pass, true
}

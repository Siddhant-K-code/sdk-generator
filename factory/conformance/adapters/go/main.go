// Command adapter serves the factory conformance protocol (see
// factory/conformance/protocol.md) on top of the Go SDK. run.sh copies it into
// an openfga/go-sdk checkout, so it always builds against that checkout.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"time"

	fgaSdk "github.com/openfga/go-sdk"
	"github.com/openfga/go-sdk/client"
	"github.com/openfga/go-sdk/credentials"
	"github.com/openfga/go-sdk/oauth2"
)

type createRequest struct {
	Variant              string `json:"variant"`
	APIURL               string `json:"api_url"`
	StoreID              string `json:"store_id"`
	AuthorizationModelID string `json:"authorization_model_id"`
	TimeoutMs            int    `json:"timeout_ms"`
	Credentials          struct {
		Method         string            `json:"method"`
		ClientID       string            `json:"client_id"`
		ClientSecret   string            `json:"client_secret"`
		APITokenIssuer string            `json:"api_token_issuer"`
		APIAudience    string            `json:"api_audience"`
		Scopes         *string           `json:"scopes"`
		CustomClaims   map[string]string `json:"custom_claims"`
	} `json:"credentials"`
	Retry *struct {
		MaxRetry  int `json:"max_retry"`
		MinWaitMs int `json:"min_wait_ms"`
	} `json:"retry"`
}

type callRequest struct {
	Client  string `json:"client"`
	Call    string `json:"call"`
	Request struct {
		User     string `json:"user"`
		Relation string `json:"relation"`
		Object   string `json:"object"`
	} `json:"request"`
	Parallel   int `json:"parallel"`
	DeadlineMs int `json:"deadline_ms"`
}

type result struct {
	Kind    string `json:"kind"`
	Allowed *bool  `json:"allowed,omitempty"`
	Status  int    `json:"status,omitempty"`
	Type    string `json:"type,omitempty"`
	Message string `json:"message,omitempty"`
}

const customClaimsField = "ClientCredentialsCustomClaims"

var (
	mu      sync.Mutex
	clients = map[string]*client.OpenFgaClient{}
	nextID  int
)

func capabilities() []string {
	caps := []string{"auth.client_credentials", "retry"}
	t := reflect.TypeOf(credentials.Config{})
	if _, ok := t.FieldByName("ClientCredentialsScopes"); ok {
		caps = append(caps, "auth.scopes")
	}
	if _, ok := t.FieldByName(customClaimsField); ok {
		caps = append(caps, "auth.custom_claims")
	}
	return caps
}

// setCustomClaims uses reflection so the adapter builds against SDK versions
// with and without the option.
func setCustomClaims(cfg *credentials.Config, claims map[string]string) error {
	field := reflect.ValueOf(cfg).Elem().FieldByName(customClaimsField)
	if !field.IsValid() {
		return errors.New("unsupported: this SDK has no " + customClaimsField)
	}
	if field.Type().Kind() != reflect.Map || field.Type().Key().Kind() != reflect.String {
		return fmt.Errorf("unsupported: %s has type %s", customClaimsField, field.Type())
	}
	value := reflect.MakeMapWithSize(field.Type(), len(claims))
	for k, v := range claims {
		value.SetMapIndex(reflect.ValueOf(k), reflect.ValueOf(v).Convert(field.Type().Elem()))
	}
	field.Set(value)
	return nil
}

func create(req createRequest) (string, error) {
	if req.Credentials.Method != "client_credentials" {
		return "", errors.New("unsupported: credentials method " + req.Credentials.Method)
	}
	c := req.Credentials
	cfg := credentials.Config{
		ClientCredentialsApiTokenIssuer: c.APITokenIssuer,
		ClientCredentialsApiAudience:    c.APIAudience,
		ClientCredentialsClientId:       c.ClientID,
		ClientCredentialsClientSecret:   c.ClientSecret,
	}
	if c.Scopes != nil {
		field := reflect.ValueOf(&cfg).Elem().FieldByName("ClientCredentialsScopes")
		if !field.IsValid() {
			return "", errors.New("unsupported: this SDK has no ClientCredentialsScopes")
		}
		field.SetString(*c.Scopes)
	}
	if c.CustomClaims != nil {
		if err := setCustomClaims(&cfg, c.CustomClaims); err != nil {
			return "", err
		}
	}
	config := &client.ClientConfiguration{
		ApiUrl:               req.APIURL,
		StoreId:              req.StoreID,
		AuthorizationModelId: req.AuthorizationModelID,
		Credentials:          &credentials.Credentials{Method: credentials.CredentialsMethodClientCredentials, Config: &cfg},
		HTTPClient:           &http.Client{Timeout: time.Duration(req.TimeoutMs) * time.Millisecond},
	}
	if req.Retry != nil {
		config.RetryParams = &fgaSdk.RetryParams{MaxRetry: req.Retry.MaxRetry, MinWaitInMs: req.Retry.MinWaitMs}
	}
	sdk, err := client.NewSdkClient(config)
	if err != nil {
		return "", errors.New("sdk: " + err.Error())
	}
	mu.Lock()
	defer mu.Unlock()
	nextID++
	id := "go-" + strconv.Itoa(nextID)
	clients[id] = sdk
	return id, nil
}

func check(sdk *client.OpenFgaClient, req callRequest) result {
	ctx := context.Background()
	if req.DeadlineMs > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Duration(req.DeadlineMs)*time.Millisecond)
		defer cancel()
	}
	resp, err := sdk.Check(ctx).Body(client.ClientCheckRequest{
		User: req.Request.User, Relation: req.Request.Relation, Object: req.Request.Object,
	}).Execute()
	if err == nil {
		allowed := resp.GetAllowed()
		return result{Kind: "value", Allowed: &allowed}
	}
	if errors.Is(err, context.DeadlineExceeded) || ctx.Err() != nil {
		return result{Kind: "timed_out", Message: err.Error()}
	}
	out := result{Kind: "error", Type: fmt.Sprintf("%T", err), Message: err.Error()}
	var api interface{ ResponseStatusCode() int }
	var token *oauth2.RetrieveError
	switch {
	case errors.As(err, &api):
		out.Status = api.ResponseStatusCode()
	case errors.As(err, &token) && token.Response != nil:
		out.Status = token.Response.StatusCode
	}
	return out
}

func reply(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, err error) {
	reply(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
}

func lookup(id string) (*client.OpenFgaClient, error) {
	mu.Lock()
	defer mu.Unlock()
	sdk, ok := clients[id]
	if !ok {
		return nil, fmt.Errorf("unknown client %q", id)
	}
	return sdk, nil
}

func main() {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /capabilities", func(w http.ResponseWriter, r *http.Request) {
		reply(w, http.StatusOK, map[string]any{
			"sdk": "go", "version": fgaSdk.SdkVersion,
			"variants": map[string][]string{"default": capabilities()},
		})
	})
	mux.HandleFunc("POST /create_client", func(w http.ResponseWriter, r *http.Request) {
		var req createRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			fail(w, err)
			return
		}
		id, err := create(req)
		if err != nil {
			fail(w, err)
			return
		}
		reply(w, http.StatusOK, map[string]string{"client": id})
	})
	mux.HandleFunc("POST /call", func(w http.ResponseWriter, r *http.Request) {
		var req callRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			fail(w, err)
			return
		}
		if req.Call != "check" {
			fail(w, errors.New("unsupported: call "+req.Call))
			return
		}
		sdk, err := lookup(req.Client)
		if err != nil {
			fail(w, err)
			return
		}
		results := make([]result, max(req.Parallel, 1))
		var wg sync.WaitGroup
		for i := range results {
			wg.Add(1)
			go func() { defer wg.Done(); results[i] = check(sdk, req) }()
		}
		wg.Wait()
		reply(w, http.StatusOK, map[string]any{"results": results})
	})
	mux.HandleFunc("POST /close", func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Client string `json:"client"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		mu.Lock()
		delete(clients, req.Client)
		mu.Unlock()
		reply(w, http.StatusOK, map[string]string{})
	})

	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	fmt.Printf("FACTORY_ADAPTER_LISTENING http://%s\n", listener.Addr())
	if err := http.Serve(listener, mux); err != nil && !strings.Contains(err.Error(), "closed") {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

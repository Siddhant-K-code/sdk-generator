package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

const listeningPrefix = "FACTORY_ADAPTER_LISTENING "

// Capabilities is the reply to GET /capabilities.
type Capabilities struct {
	SDK      string              `json:"sdk"`
	Version  string              `json:"version"`
	Variants map[string][]string `json:"variants"`
}

// ClientConfig is the body of POST /create_client. See protocol.md.
type ClientConfig struct {
	Variant              string           `json:"variant"`
	APIURL               string           `json:"api_url"`
	StoreID              string           `json:"store_id"`
	AuthorizationModelID string           `json:"authorization_model_id"`
	TimeoutMs            int              `json:"timeout_ms"`
	Credentials          CredentialConfig `json:"credentials"`
	Retry                *RetrySpec       `json:"retry,omitempty"`
}

type CredentialConfig struct {
	Method         string            `json:"method"`
	ClientID       string            `json:"client_id,omitempty"`
	ClientSecret   string            `json:"client_secret,omitempty"`
	APITokenIssuer string            `json:"api_token_issuer,omitempty"`
	APIAudience    string            `json:"api_audience,omitempty"`
	Scopes         *string           `json:"scopes,omitempty"`
	CustomClaims   map[string]string `json:"custom_claims,omitempty"`
}

type CallRequest struct {
	Client     string         `json:"client"`
	Call       string         `json:"call"`
	Request    map[string]any `json:"request"`
	Parallel   int            `json:"parallel"`
	DeadlineMs int            `json:"deadline_ms"`
}

// CallResult is one SDK call outcome.
type CallResult struct {
	Kind    string `json:"kind"`
	Allowed *bool  `json:"allowed,omitempty"`
	Status  int    `json:"status,omitempty"`
	Type    string `json:"type,omitempty"`
	Message string `json:"message,omitempty"`
}

// Adapter talks to one running adapter process.
type Adapter struct {
	base string
	cmd  *exec.Cmd
	http *http.Client
}

// StartAdapter runs command with bash and waits for the adapter to print its
// address. Adapters may install or compile first, so the wait is long.
func StartAdapter(command string, wait time.Duration) (*Adapter, error) {
	cmd := exec.Command("bash", "-c", command)
	cmd.Stderr = os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	found := make(chan string, 1)
	go func() {
		scanner := bufio.NewScanner(stdout)
		sent := false
		for scanner.Scan() {
			line := scanner.Text()
			if !sent && strings.HasPrefix(line, listeningPrefix) {
				found <- strings.TrimSpace(strings.TrimPrefix(line, listeningPrefix))
				sent = true
				continue
			}
			fmt.Fprintln(os.Stderr, line)
		}
		if !sent {
			close(found)
		}
	}()
	a := &Adapter{cmd: cmd, http: &http.Client{}}
	select {
	case base, ok := <-found:
		if !ok {
			a.Stop()
			return nil, errors.New("the adapter exited before it printed " + strings.TrimSpace(listeningPrefix))
		}
		a.base = strings.TrimRight(base, "/")
		return a, nil
	case <-time.After(wait):
		a.Stop()
		return nil, fmt.Errorf("the adapter did not start within %s", wait)
	}
}

// ConnectAdapter uses an adapter that is already running, for tests.
func ConnectAdapter(base string) *Adapter {
	return &Adapter{base: strings.TrimRight(base, "/"), http: &http.Client{}}
}

func (a *Adapter) Stop() {
	if a.cmd == nil || a.cmd.Process == nil {
		return
	}
	_ = syscall.Kill(-a.cmd.Process.Pid, syscall.SIGTERM)
	done := make(chan struct{})
	go func() { _ = a.cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		_ = syscall.Kill(-a.cmd.Process.Pid, syscall.SIGKILL)
		<-done
	}
}

func (a *Adapter) Capabilities() (*Capabilities, error) {
	var caps Capabilities
	if err := a.do(http.MethodGet, "/capabilities", nil, &caps, 30*time.Second); err != nil {
		return nil, err
	}
	if caps.SDK == "" || len(caps.Variants) == 0 {
		return nil, errors.New("the adapter reported no sdk or variants")
	}
	return &caps, nil
}

func (a *Adapter) CreateClient(cfg ClientConfig) (string, error) {
	var out struct {
		Client string `json:"client"`
	}
	if err := a.do(http.MethodPost, "/create_client", cfg, &out, 30*time.Second); err != nil {
		return "", err
	}
	return out.Client, nil
}

func (a *Adapter) Call(req CallRequest) ([]CallResult, error) {
	var out struct {
		Results []CallResult `json:"results"`
	}
	wait := time.Duration(req.DeadlineMs)*time.Millisecond + 30*time.Second
	if err := a.do(http.MethodPost, "/call", req, &out, wait); err != nil {
		return nil, err
	}
	if len(out.Results) != req.Parallel {
		return nil, fmt.Errorf("the adapter returned %d results for %d calls", len(out.Results), req.Parallel)
	}
	return out.Results, nil
}

func (a *Adapter) Close(client string) error {
	return a.do(http.MethodPost, "/close", map[string]string{"client": client}, nil, 30*time.Second)
}

// AdapterError is an error the adapter reported in its JSON reply.
type AdapterError struct {
	Message string
}

func (e *AdapterError) Error() string { return e.Message }

func (a *Adapter) do(method, path string, body, out any, wait time.Duration) error {
	ctx, cancel := context.WithTimeout(context.Background(), wait)
	defer cancel()
	var reader io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			return err
		}
		reader = bytes.NewReader(encoded)
	}
	req, err := http.NewRequestWithContext(ctx, method, a.base+path, reader)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := a.http.Do(req)
	if err != nil {
		return fmt.Errorf("%s %s: %w", method, path, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK {
		var reply struct {
			Error string `json:"error"`
		}
		if json.Unmarshal(raw, &reply) == nil && reply.Error != "" {
			return &AdapterError{Message: reply.Error}
		}
		return fmt.Errorf("%s %s: HTTP %d: %s", method, path, resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(raw, out); err != nil {
		return fmt.Errorf("%s %s: %w", method, path, err)
	}
	return nil
}

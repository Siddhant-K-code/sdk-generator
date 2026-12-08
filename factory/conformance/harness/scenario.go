package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/santhosh-tekuri/jsonschema/v6"
	"gopkg.in/yaml.v3"
)

const (
	defaultClientID     = "factory-client"
	defaultClientSecret = "factory-secret"
	defaultAudience     = "factory-audience"
	defaultStoreID      = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
	defaultModelID      = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
	defaultToken        = "factory-token"
	defaultDeadlineMs   = 15000
)

// Scenario is one YAML file under scenarios/. The JSON Schema in
// schema/scenario.schema.json is the source of truth for its shape.
type Scenario struct {
	ID       string     `yaml:"id" json:"id"`
	Title    string     `yaml:"title" json:"title"`
	Source   string     `yaml:"source" json:"source"`
	ChangeID string     `yaml:"change_id" json:"change_id,omitempty"`
	Decision string     `yaml:"decision" json:"decision"`
	Question string     `yaml:"question" json:"question,omitempty"`
	Requires []string   `yaml:"requires" json:"requires,omitempty"`
	Proof    *Proof     `yaml:"proof" json:"proof,omitempty"`
	Client   ClientSpec `yaml:"client" json:"-"`
	Server   ServerSpec `yaml:"server" json:"-"`
	Steps    []Step     `yaml:"steps" json:"-"`
	Expect   Expect     `yaml:"expect" json:"-"`
}

// Proof names a known SDK commit that lacks the behavior. The scenario must
// fail there, which shows it can catch the gap it describes.
type Proof struct {
	SDK  string `yaml:"sdk" json:"sdk"`
	Ref  string `yaml:"ref" json:"ref"`
	Note string `yaml:"note" json:"note,omitempty"`
}

type ClientSpec struct {
	Credentials  string            `yaml:"credentials"`
	Audience     *bool             `yaml:"audience"`
	Scopes       *string           `yaml:"scopes"`
	CustomClaims map[string]string `yaml:"custom_claims"`
	Retry        *RetrySpec        `yaml:"retry"`
}

type RetrySpec struct {
	MaxRetry  int `yaml:"max_retry" json:"max_retry"`
	MinWaitMs int `yaml:"min_wait_ms" json:"min_wait_ms"`
}

type ServerSpec struct {
	Token []Reply `yaml:"token"`
	Check []Reply `yaml:"check"`
}

type Reply struct {
	Status  int               `yaml:"status"`
	DelayMs int               `yaml:"delay_ms"`
	Headers map[string]string `yaml:"headers"`
	Body    any               `yaml:"body"`
}

type Step struct {
	Call       string `yaml:"call"`
	User       string `yaml:"user"`
	Parallel   int    `yaml:"parallel"`
	DeadlineMs int    `yaml:"deadline_ms"`
}

type Expect struct {
	Results          []ResultExpect    `yaml:"results"`
	TokenRequests    *Count            `yaml:"token_requests"`
	APIRequests      *Count            `yaml:"api_requests"`
	TokenForm        map[string]string `yaml:"token_form"`
	TokenFormAbsent  []string          `yaml:"token_form_absent"`
	APIAuthorization string            `yaml:"api_authorization"`
	RetryGapMs       *Count            `yaml:"retry_gap_ms"`
}

type ResultExpect struct {
	Kind    string `yaml:"kind"`
	Allowed *bool  `yaml:"allowed"`
	Status  int    `yaml:"status"`
}

// Count is an exact integer or a {min, max} range.
type Count struct {
	Min *int `yaml:"min"`
	Max *int `yaml:"max"`
}

func (c *Count) UnmarshalYAML(node *yaml.Node) error {
	if node.Kind == yaml.ScalarNode {
		var n int
		if err := node.Decode(&n); err != nil {
			return err
		}
		c.Min, c.Max = &n, &n
		return nil
	}
	type plain Count
	return node.Decode((*plain)(c))
}

func (c *Count) Check(n int) bool {
	return (c.Min == nil || n >= *c.Min) && (c.Max == nil || n <= *c.Max)
}

func (c *Count) String() string {
	switch {
	case c.Min != nil && c.Max != nil && *c.Min == *c.Max:
		return fmt.Sprint(*c.Min)
	case c.Min != nil && c.Max != nil:
		return fmt.Sprintf("%d to %d", *c.Min, *c.Max)
	case c.Min != nil:
		return fmt.Sprintf("at least %d", *c.Min)
	case c.Max != nil:
		return fmt.Sprintf("at most %d", *c.Max)
	}
	return "any"
}

func (s *Scenario) applyDefaults() {
	if s.Client.Credentials == "" {
		s.Client.Credentials = "client_credentials"
	}
	if len(s.Server.Token) == 0 {
		s.Server.Token = []Reply{{Status: 200}}
	}
	if len(s.Server.Check) == 0 {
		s.Server.Check = []Reply{{Status: 200}}
	}
	for i := range s.Steps {
		if s.Steps[i].Parallel == 0 {
			s.Steps[i].Parallel = 1
		}
		if s.Steps[i].DeadlineMs == 0 {
			s.Steps[i].DeadlineMs = defaultDeadlineMs
		}
	}
}

func (s *Scenario) Pending() bool { return s.Decision == "pending" }

// Family is the first path segment of the id, for example `retry`.
func (s *Scenario) Family() string { return strings.SplitN(s.ID, "/", 2)[0] }

func compileSchema(path string) (*jsonschema.Schema, error) {
	compiler := jsonschema.NewCompiler()
	compiler.AssertFormat()
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	return compiler.Compile(abs)
}

// LoadScenarios reads every scenario under dir. It validates each file against
// the schema, then applies the rules a schema cannot express.
func LoadScenarios(dir, schemaPath string) ([]*Scenario, error) {
	schema, err := compileSchema(schemaPath)
	if err != nil {
		return nil, fmt.Errorf("schema: %w", err)
	}
	var files []string
	err = filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !d.IsDir() && (strings.HasSuffix(path, ".yaml") || strings.HasSuffix(path, ".yml")) {
			files = append(files, path)
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	sort.Strings(files)
	var scenarios []*Scenario
	var problems []string
	for _, file := range files {
		s, err := loadScenario(dir, file, schema)
		if err != nil {
			problems = append(problems, err.Error())
			continue
		}
		scenarios = append(scenarios, s)
	}
	if len(problems) > 0 {
		return nil, fmt.Errorf("%d invalid scenario(s):\n  %s", len(problems), strings.Join(problems, "\n  "))
	}
	if len(scenarios) == 0 {
		return nil, fmt.Errorf("no scenarios under %s", dir)
	}
	return scenarios, nil
}

func loadScenario(root, file string, schema *jsonschema.Schema) (*Scenario, error) {
	raw, err := os.ReadFile(file)
	if err != nil {
		return nil, err
	}
	rel, _ := filepath.Rel(root, file)
	var doc any
	if err := yaml.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("%s: %w", rel, err)
	}
	encoded, err := json.Marshal(doc)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", rel, err)
	}
	inst, err := jsonschema.UnmarshalJSON(bytes.NewReader(encoded))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", rel, err)
	}
	if err := schema.Validate(inst); err != nil {
		return nil, fmt.Errorf("%s: %v", rel, oneLine(err.Error()))
	}
	var s Scenario
	dec := yaml.NewDecoder(bytes.NewReader(raw))
	dec.KnownFields(true)
	if err := dec.Decode(&s); err != nil {
		return nil, fmt.Errorf("%s: %w", rel, err)
	}
	s.applyDefaults()
	want := strings.TrimSuffix(strings.TrimSuffix(filepath.ToSlash(rel), ".yaml"), ".yml")
	if s.ID != want {
		return nil, fmt.Errorf("%s: id %q must match the path %q", rel, s.ID, want)
	}
	if n := len(s.Expect.Results); n > 0 && n != len(s.Steps) {
		return nil, fmt.Errorf("%s: expect.results has %d entries for %d steps", rel, n, len(s.Steps))
	}
	if s.Client.CustomClaims != nil && !contains(s.Requires, "auth.custom_claims") {
		return nil, fmt.Errorf("%s: custom_claims needs `auth.custom_claims` in requires", rel)
	}
	if s.Client.Scopes != nil && !contains(s.Requires, "auth.scopes") {
		return nil, fmt.Errorf("%s: scopes needs `auth.scopes` in requires", rel)
	}
	if s.Client.Credentials == "client_credentials" && !contains(s.Requires, "auth.client_credentials") {
		return nil, fmt.Errorf("%s: client credentials need `auth.client_credentials` in requires", rel)
	}
	if s.Client.Retry != nil && !contains(s.Requires, "retry") {
		return nil, fmt.Errorf("%s: retries need `retry` in requires", rel)
	}
	return &s, nil
}

func contains(list []string, item string) bool {
	for _, v := range list {
		if v == item {
			return true
		}
	}
	return false
}

func oneLine(text string) string {
	return strings.Join(strings.Fields(text), " ")
}

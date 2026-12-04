// Command harness runs the SDK factory conformance scenarios against SDK
// adapters. See ../README.md and ../protocol.md.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const usage = `usage:
  harness lint   [-scenarios DIR] [-schema FILE]
  harness run    -adapter COMMAND [-ref SHA] [-only IDS] [-require pass|fail] [-out FILE]
  harness matrix [-api-pin SHA] [-md FILE] [-json FILE] RESULT.json...`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, usage)
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "lint":
		err = cmdLint(os.Args[2:])
	case "run":
		err = cmdRun(os.Args[2:])
	case "matrix":
		err = cmdMatrix(os.Args[2:])
	default:
		fmt.Fprintln(os.Stderr, usage)
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "harness:", err)
		os.Exit(1)
	}
}

// root is factory/conformance, found from the working directory.
func root() string {
	for _, dir := range []string{".", "..", "factory/conformance"} {
		if _, err := os.Stat(filepath.Join(dir, "schema", "scenario.schema.json")); err == nil {
			return dir
		}
	}
	return "."
}

func scenarioFlags(fs *flag.FlagSet) (*string, *string) {
	base := root()
	dir := fs.String("scenarios", filepath.Join(base, "scenarios"), "scenario directory")
	schema := fs.String("schema", filepath.Join(base, "schema", "scenario.schema.json"), "scenario JSON Schema")
	return dir, schema
}

func cmdLint(args []string) error {
	fs := flag.NewFlagSet("lint", flag.ExitOnError)
	dir, schema := scenarioFlags(fs)
	_ = fs.Parse(args)
	scenarios, err := LoadScenarios(*dir, *schema)
	if err != nil {
		return err
	}
	pending := 0
	for _, s := range scenarios {
		if s.Pending() {
			pending++
		}
	}
	fmt.Printf("%d scenarios valid (%d settled, %d pending)\n", len(scenarios), len(scenarios)-pending, pending)
	return nil
}

func selectScenarios(all []*Scenario, only string) ([]*Scenario, error) {
	if only == "" {
		return all, nil
	}
	var out []*Scenario
	for _, s := range all {
		for _, want := range strings.Split(only, ",") {
			want = strings.TrimSpace(want)
			if s.ID == want || strings.HasPrefix(s.ID, strings.TrimSuffix(want, "/")+"/") {
				out = append(out, s)
				break
			}
		}
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("no scenario matches %q", only)
	}
	return out, nil
}

func cmdRun(args []string) error {
	fs := flag.NewFlagSet("run", flag.ExitOnError)
	dir, schema := scenarioFlags(fs)
	command := fs.String("adapter", "", "command that starts the adapter, run with bash")
	ref := fs.String("ref", "", "SDK commit under test, recorded in the result")
	only := fs.String("only", "", "comma-separated scenario ids or families")
	require := fs.String("require", "", "pass: every scenario must pass. fail: every scenario must fail or be unsupported (the fail-before proof)")
	out := fs.String("out", "", "write the JSON result here")
	wait := fs.Duration("start-timeout", 15*time.Minute, "how long the adapter may take to start")
	_ = fs.Parse(args)
	if *command == "" {
		return fmt.Errorf("-adapter is required")
	}
	if *require != "" && *require != "pass" && *require != "fail" {
		return fmt.Errorf("-require must be pass or fail")
	}
	all, err := LoadScenarios(*dir, *schema)
	if err != nil {
		return err
	}
	scenarios, err := selectScenarios(all, *only)
	if err != nil {
		return err
	}
	adapter, err := StartAdapter(*command, *wait)
	if err != nil {
		return err
	}
	defer adapter.Stop()
	logf := func(format string, a ...any) { fmt.Fprintf(os.Stderr, format+"\n", a...) }
	result, err := Run(adapter, scenarios, *ref, logf)
	if err != nil {
		return err
	}
	encoded, _ := json.MarshalIndent(result, "", "  ")
	if *out != "" {
		if err := os.WriteFile(*out, append(encoded, '\n'), 0o644); err != nil {
			return err
		}
	} else {
		fmt.Println(string(encoded))
	}
	return checkRequire(result, *require)
}

// checkRequire enforces -require. In fail mode, unsupported counts as a
// failure, and an adapter error proves nothing, so it fails the check.
func checkRequire(result *RunResult, require string) error {
	var bad []string
	for _, v := range result.Variants {
		for _, r := range v.Results {
			label := columnLabel(result.SDK, v.Variant) + " " + r.ID
			switch {
			case require == "pass" && r.Status != "pass":
				bad = append(bad, label+" is "+r.Status)
			case require == "fail" && (r.Status == "pass" || r.Status == "error"):
				bad = append(bad, label+" is "+r.Status)
			}
		}
	}
	if len(bad) > 0 {
		return fmt.Errorf("-require %s not met:\n  %s", require, strings.Join(bad, "\n  "))
	}
	return nil
}

func cmdMatrix(args []string) error {
	fs := flag.NewFlagSet("matrix", flag.ExitOnError)
	dir, schema := scenarioFlags(fs)
	apiPin := fs.String("api-pin", "", "the generator's OPEN_API_REF")
	md := fs.String("md", "", "write Markdown here")
	js := fs.String("json", "", "write JSON here")
	_ = fs.Parse(args)
	if fs.NArg() == 0 {
		return fmt.Errorf("pass at least one result file")
	}
	scenarios, err := LoadScenarios(*dir, *schema)
	if err != nil {
		return err
	}
	var runs []*RunResult
	for _, path := range fs.Args() {
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		var run RunResult
		if err := json.Unmarshal(raw, &run); err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		runs = append(runs, &run)
	}
	m := BuildMatrix(scenarios, runs, *apiPin)
	text := m.Markdown()
	if *md != "" {
		if err := os.WriteFile(*md, []byte(text), 0o644); err != nil {
			return err
		}
	} else {
		fmt.Print(text)
	}
	if *js != "" {
		encoded, _ := json.MarshalIndent(m, "", "  ")
		if err := os.WriteFile(*js, append(encoded, '\n'), 0o644); err != nil {
			return err
		}
	}
	return nil
}

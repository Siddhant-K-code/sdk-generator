package main

import (
	"fmt"
	"sort"
	"strings"
)

type Column struct {
	Label   string `json:"label"`
	SDK     string `json:"sdk"`
	Variant string `json:"variant"`
	Version string `json:"version"`
	Ref     string `json:"ref,omitempty"`
}

type Row struct {
	ID       string            `json:"id"`
	Title    string            `json:"title"`
	Decision string            `json:"decision"`
	Question string            `json:"question,omitempty"`
	Cells    map[string]string `json:"cells"`
}

// PortRequest asks the factory to port one scenario family to one SDK,
// using an SDK that passes as the reference.
type PortRequest struct {
	SDK       string   `json:"sdk"`
	ChangeID  string   `json:"change_id"`
	Source    string   `json:"source"`
	Scenarios []string `json:"scenarios"`
	Columns   []string `json:"columns"`
	Reference []string `json:"reference"`
}

type Drift struct {
	ID       string   `json:"id"`
	Question string   `json:"question"`
	Pass     []string `json:"pass"`
	Fail     []string `json:"fail"`
}

type Detail struct {
	ID      string   `json:"id"`
	Column  string   `json:"column"`
	Status  string   `json:"status"`
	Reasons []string `json:"reasons"`
}

type Matrix struct {
	Harness      string        `json:"harness"`
	APIPin       string        `json:"api_pin,omitempty"`
	Columns      []Column      `json:"columns"`
	Rows         []Row         `json:"rows"`
	PortRequests []PortRequest `json:"port_requests"`
	Drift        []Drift       `json:"drift"`
	NoReference  []string      `json:"no_reference"`
	Details      []Detail      `json:"details"`
}

func columnLabel(sdk, variant string) string {
	if variant == "" || variant == "default" {
		return sdk
	}
	return fmt.Sprintf("%s (%s)", sdk, variant)
}

// BuildMatrix merges run results. A settled scenario that passes somewhere
// and fails or is unsupported elsewhere becomes a port request. A pending
// scenario with mixed results is drift, for maintainers to decide.
func BuildMatrix(scenarios []*Scenario, runs []*RunResult, apiPin string) *Matrix {
	m := &Matrix{Harness: harnessVersion, APIPin: apiPin, PortRequests: []PortRequest{}, Drift: []Drift{}, NoReference: []string{}, Details: []Detail{}}
	cells := map[string]map[string]ScenarioResult{}
	sdkOf := map[string]string{}
	for _, run := range runs {
		for _, v := range run.Variants {
			label := columnLabel(run.SDK, v.Variant)
			m.Columns = append(m.Columns, Column{Label: label, SDK: run.SDK, Variant: v.Variant, Version: run.Version, Ref: run.Ref})
			sdkOf[label] = run.SDK
			for _, r := range v.Results {
				if cells[r.ID] == nil {
					cells[r.ID] = map[string]ScenarioResult{}
				}
				cells[r.ID][label] = r
			}
		}
	}
	sort.Slice(m.Columns, func(i, j int) bool { return m.Columns[i].Label < m.Columns[j].Label })

	type key struct{ sdk, change string }
	requests := map[key]*PortRequest{}
	for _, s := range scenarios {
		row := Row{ID: s.ID, Title: s.Title, Decision: s.Decision, Question: s.Question, Cells: map[string]string{}}
		var pass, notPass []string
		for _, col := range m.Columns {
			r, ok := cells[s.ID][col.Label]
			if !ok {
				row.Cells[col.Label] = "not run"
				continue
			}
			row.Cells[col.Label] = r.Status
			switch r.Status {
			case "pass":
				pass = append(pass, col.Label)
			case "fail", "unsupported":
				notPass = append(notPass, col.Label)
			}
			if r.Status != "pass" && len(r.Reasons) > 0 {
				m.Details = append(m.Details, Detail{ID: s.ID, Column: col.Label, Status: r.Status, Reasons: r.Reasons})
			}
		}
		m.Rows = append(m.Rows, row)
		if len(notPass) == 0 {
			continue
		}
		if s.Pending() {
			var fails []string
			for _, label := range notPass {
				if row.Cells[label] == "fail" {
					fails = append(fails, label)
				}
			}
			if len(pass) > 0 && len(fails) > 0 {
				m.Drift = append(m.Drift, Drift{ID: s.ID, Question: s.Question, Pass: pass, Fail: fails})
			}
			continue
		}
		if len(pass) == 0 {
			m.NoReference = append(m.NoReference, s.ID)
			continue
		}
		change := s.ChangeID
		if change == "" {
			change = s.Family()
		}
		for _, label := range notPass {
			k := key{sdkOf[label], change}
			pr := requests[k]
			if pr == nil {
				pr = &PortRequest{SDK: k.sdk, ChangeID: change, Source: s.Source}
				requests[k] = pr
			}
			pr.Scenarios = appendUnique(pr.Scenarios, s.ID)
			pr.Columns = appendUnique(pr.Columns, label)
			for _, ref := range pass {
				if sdkOf[ref] != k.sdk {
					pr.Reference = appendUnique(pr.Reference, sdkOf[ref])
				}
			}
		}
	}
	for _, pr := range requests {
		sort.Strings(pr.Columns)
		sort.Strings(pr.Reference)
		m.PortRequests = append(m.PortRequests, *pr)
	}
	sort.Slice(m.PortRequests, func(i, j int) bool {
		a, b := m.PortRequests[i], m.PortRequests[j]
		if a.SDK != b.SDK {
			return a.SDK < b.SDK
		}
		return a.ChangeID < b.ChangeID
	})
	return m
}

func appendUnique(list []string, item string) []string {
	if contains(list, item) {
		return list
	}
	return append(list, item)
}

var cellText = map[string]string{
	"pass":        "pass",
	"fail":        "**fail**",
	"unsupported": "n/a",
	"error":       "error",
	"not run":     "",
}

// Markdown renders the matrix for a job summary or an issue.
func (m *Matrix) Markdown() string {
	var b strings.Builder
	b.WriteString("## SDK conformance\n\n")
	versions := make([]string, 0, len(m.Columns))
	seen := map[string]bool{}
	for _, c := range m.Columns {
		if seen[c.SDK] {
			continue
		}
		seen[c.SDK] = true
		text := fmt.Sprintf("%s %s", c.SDK, c.Version)
		if c.Ref != "" {
			text += fmt.Sprintf(" at `%s`", short(c.Ref))
		}
		versions = append(versions, text)
	}
	fmt.Fprintf(&b, "%d scenarios. SDKs: %s.", len(m.Rows), strings.Join(versions, ", "))
	if m.APIPin != "" {
		fmt.Fprintf(&b, " API pin `%s`, shared with the generator's `OPEN_API_REF`.", short(m.APIPin))
	}
	b.WriteString("\n\n| Scenario |")
	for _, c := range m.Columns {
		fmt.Fprintf(&b, " %s |", c.Label)
	}
	b.WriteString("\n|---|")
	for range m.Columns {
		b.WriteString("---|")
	}
	b.WriteString("\n")
	for _, r := range m.Rows {
		name := "`" + r.ID + "`"
		if r.Decision == "pending" {
			name += " (pending)"
		}
		fmt.Fprintf(&b, "| %s |", name)
		for _, c := range m.Columns {
			fmt.Fprintf(&b, " %s |", cellText[r.Cells[c.Label]])
		}
		b.WriteString("\n")
	}
	b.WriteString("\npass: the SDK shows the behavior. fail: it does not. n/a: the SDK lacks a capability the scenario needs. error: the adapter or the harness broke, so the cell says nothing about the SDK. Pending scenarios wait for a maintainer decision and never open port requests.\n")

	fmt.Fprintf(&b, "\n### Port requests (%d)\n\n", len(m.PortRequests))
	if len(m.PortRequests) == 0 {
		b.WriteString("None. Every settled scenario passes, or no SDK passes it yet.\n")
	}
	for _, pr := range m.PortRequests {
		fmt.Fprintf(&b, "- `%s`: port `%s` (%d scenario%s), reference %s. Source `%s`.\n",
			pr.SDK, pr.ChangeID, len(pr.Scenarios), plural(len(pr.Scenarios)), codeList(pr.Reference), sourcePath(pr.Source))
	}
	if len(m.Drift) > 0 {
		fmt.Fprintf(&b, "\n### Drift on pending decisions (%d)\n\n", len(m.Drift))
		for _, d := range m.Drift {
			fmt.Fprintf(&b, "- `%s`: passes in %s, fails in %s. %s\n", d.ID, codeList(d.Pass), codeList(d.Fail), d.Question)
		}
	}
	if len(m.NoReference) > 0 {
		fmt.Fprintf(&b, "\n### No SDK passes yet (%d)\n\n", len(m.NoReference))
		b.WriteString("These settled scenarios have no reference implementation in the matrix, so the factory cannot port them.\n\n")
		for _, id := range m.NoReference {
			fmt.Fprintf(&b, "- `%s`\n", id)
		}
	}
	if len(m.Details) > 0 {
		b.WriteString("\n<details><summary>Failure details</summary>\n\n")
		for _, d := range m.Details {
			fmt.Fprintf(&b, "- `%s` in %s (%s):\n", d.ID, d.Column, d.Status)
			for _, r := range d.Reasons {
				fmt.Fprintf(&b, "  - %s\n", strings.ReplaceAll(r, "|", "&#124;"))
			}
		}
		b.WriteString("\n</details>\n")
	}
	return b.String()
}

func short(ref string) string {
	if len(ref) > 12 {
		return ref[:12]
	}
	return ref
}

func plural(n int) string {
	if n == 1 {
		return ""
	}
	return "s"
}

// sourcePath drops the scheme and host, so a pasted report links to no upstream thread.
func sourcePath(source string) string {
	source = strings.TrimPrefix(strings.TrimPrefix(source, "https://"), "http://")
	return strings.TrimPrefix(source, "github.com/")
}

func codeList(items []string) string {
	quoted := make([]string, len(items))
	for i, item := range items {
		quoted[i] = "`" + item + "`"
	}
	return strings.Join(quoted, ", ")
}

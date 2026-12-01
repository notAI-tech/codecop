// CodeCop's regex harness for Go's regexp (RE2 semantics). One JSON request on stdin, JSON lines on stdout (see
// run_python.py). Runs only the pattern and strings it is given; it imports nothing from the repository.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"runtime"
	"strings"
	"time"
)

type req struct {
	Op       string   `json:"op"`
	Pattern  string   `json:"pattern"`
	Flags    string   `json:"flags"`
	Mode     string   `json:"mode"`
	Inputs   []string `json:"inputs"`
	Runs     int      `json:"runs"`
	BudgetMs float64  `json:"budget_ms"`
	Take     int      `json:"take"`
	N        int      `json:"n"`
	Patterns []tpat   `json:"patterns"`
	Variant  string   `json:"variant"`
	Results  bool     `json:"results"`
}

// one pattern of a table, with the literals every match must contain (read from its tree by CodeCop)
type tpat struct {
	Pattern  string   `json:"pattern"`
	Flags    string   `json:"flags"`
	Literals []string `json:"literals"`
	CI       bool     `json:"ci"`
}

// fold: the text a case-insensitive literal is looked for in (Go folds k with the Kelvin sign and s with the long s)
func fold(s string) string {
	s = strings.NewReplacer("\u0130", "i", "\u0131", "i", "\u017f", "s", "\u212a", "k").Replace(s)
	return strings.ToLower(s)
}

// table: every pattern over one text, as the code runs it (plain) or only when one of its literals is in the text
func table(r req) {
	type cp struct {
		rx   *regexp.Regexp
		lits []string
		ci   bool
	}
	ps := []cp{}
	for _, p := range r.Patterns {
		x, err := compile(req{Pattern: p.Pattern, Flags: p.Flags, Mode: r.Mode})
		if err != nil {
			emit(map[string]string{"error": "compile", "detail": fmt.Sprint(err)})
			return
		}
		ps = append(ps, cp{x, p.Literals, p.CI})
	}
	one := func(s string) []interface{} {
		o := make([]interface{}, 0, len(ps))
		low, have := "", false
		for _, p := range ps {
			if r.Variant == "prefilter" && len(p.lits) > 0 {
				hay := s
				if p.ci {
					if !have {
						low, have = fold(s), true
					}
					hay = low
				}
				hit := false
				for _, l := range p.lits {
					if strings.Contains(hay, l) {
						hit = true
						break
					}
				}
				if !hit {
					o = append(o, empty(r.Mode))
					continue
				}
			}
			o = append(o, run(p.rx, r.Mode, s, r.Take))
		}
		return o
	}
	if r.Results {
		o := []interface{}{}
		for _, s := range r.Inputs {
			o = append(o, one(s))
		}
		emit(map[string]interface{}{"results": o})
		return
	}
	for i, s := range r.Inputs {
		ms := []float64{}
		stop := false
		for k := 0; k < r.Runs; k++ {
			t := time.Now()
			one(s)
			e := float64(time.Since(t).Nanoseconds()) / 1e6
			ms = append(ms, e)
			if e > r.BudgetMs {
				stop = true
				break
			}
		}
		emit(map[string]interface{}{"i": i, "len": len(s), "ms": ms})
		if stop {
			emit(map[string]int{"stopped": i})
			return
		}
	}
}

func empty(mode string) interface{} {
	switch mode {
	case "bool":
		return false
	case "count":
		return 0
	case "all":
		return []interface{}{}
	}
	return nil
}

var out = json.NewEncoder(os.Stdout)

func emit(v interface{}) { out.Encode(v) }

func compile(r req) (*regexp.Regexp, error) {
	p := r.Pattern
	f := ""
	for _, c := range r.Flags {
		if strings.ContainsRune("imsU", c) {
			f += string(c)
		}
	}
	if f != "" {
		p = "(?" + f + ")" + p
	}
	if r.Mode == "full" {
		p = "^(?:" + p + ")$"
	}
	return regexp.Compile(p)
}

func spans(loc []int) []interface{} {
	if loc == nil {
		return nil
	}
	o := []interface{}{loc[0], loc[1]}
	for g := 2; g+1 < len(loc) && g < 42; g += 2 {
		if loc[g] < 0 {
			o = append(o, nil)
		} else {
			o = append(o, []int{loc[g], loc[g+1]})
		}
	}
	return o
}

func run(rx *regexp.Regexp, mode string, s string, take int) interface{} {
	switch mode {
	case "bool":
		return rx.MatchString(s)
	case "match":
		loc := rx.FindStringSubmatchIndex(s)
		if loc == nil || loc[0] != 0 {
			return nil
		}
		return spans(loc)
	case "full", "search":
		return spans(rx.FindStringSubmatchIndex(s))
	case "count":
		n := -1
		if take > 0 {
			n = take
		}
		return len(rx.FindAllStringIndex(s, n))
	}
	all := rx.FindAllStringSubmatchIndex(s, 50)
	o := []interface{}{}
	for _, l := range all {
		o = append(o, spans(l))
	}
	return o
}

func count(r interface{}, mode string) interface{} {
	switch v := r.(type) {
	case int, bool:
		return v
	case []interface{}:
		if mode == "all" {
			return len(v)
		}
		if v == nil {
			return 0
		}
		return 1
	}
	return 0
}

func main() {
	var r req
	if err := json.NewDecoder(os.Stdin).Decode(&r); err != nil {
		emit(map[string]string{"error": "request", "detail": err.Error()})
		return
	}
	if r.Op == "version" {
		emit(map[string]string{"engine": "go-regexp", "version": runtime.Version()})
		return
	}
	if r.Runs == 0 {
		r.Runs = 3
	}
	if r.BudgetMs == 0 {
		r.BudgetMs = 1000
	}
	if r.Op == "table" {
		table(r)
		return
	}
	t0 := time.Now()
	rx, err := compile(r)
	compileMs := float64(time.Since(t0).Nanoseconds()) / 1e6
	if err != nil {
		emit(map[string]string{"error": "compile", "detail": fmt.Sprint(err)})
		return
	}
	if r.Runs == 0 {
		r.Runs = 3
	}
	if r.BudgetMs == 0 {
		r.BudgetMs = 1000
	}
	switch r.Op {
	case "time":
		for i, s := range r.Inputs {
			ms := []float64{}
			var res interface{}
			stop := false
			for k := 0; k < r.Runs; k++ {
				t := time.Now()
				res = run(rx, r.Mode, s, r.Take)
				e := float64(time.Since(t).Nanoseconds()) / 1e6
				ms = append(ms, e)
				if e > r.BudgetMs {
					stop = true
					break
				}
			}
			emit(map[string]interface{}{"i": i, "len": len(s), "ms": ms, "n": count(res, r.Mode)})
			if stop {
				emit(map[string]int{"stopped": i})
				return
			}
		}
	case "results":
		o := []interface{}{}
		for _, s := range r.Inputs {
			o = append(o, run(rx, r.Mode, s, r.Take))
		}
		emit(map[string]interface{}{"results": o})
	case "compile":
		n := r.N
		if n == 0 {
			n = 200
		}
		s := ""
		if len(r.Inputs) > 0 {
			s = r.Inputs[0]
		}
		both, only := []float64{}, []float64{}
		for k := 0; k < r.Runs; k++ {
			t := time.Now()
			for j := 0; j < n; j++ {
				x, _ := compile(r)
				run(x, r.Mode, s, r.Take)
			}
			both = append(both, float64(time.Since(t).Nanoseconds())/1e6/float64(n))
			t = time.Now()
			for j := 0; j < n; j++ {
				run(rx, r.Mode, s, r.Take)
			}
			only = append(only, float64(time.Since(t).Nanoseconds())/1e6/float64(n))
		}
		emit(map[string]interface{}{"compile_ms": compileMs, "per_call_compiled_each_ms": both, "per_call_precompiled_ms": only})
	}
}

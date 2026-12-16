// The parent of the exec harness for Go: PID 1 of the exec container (CodeCop's code; nothing of the repository runs
// here). The same contract as parent.py.
//
// Built from this file by the container's start command, before any repository code is there. It asks the kernel to
// make it non-dumpable (a child running as the same user cannot read its memory, environment or file descriptors), reads
// and deletes the nonce file, unpacks the snippet (an archive of Go files: the lifted code, the prelude and the driver)
// with child.go as the program's main, builds it (no network, no module download, cgo off), runs the program once per
// call with stdout and stderr on /dev/null and reads each call's answer from a pipe (size-capped), and prints the one
// result line: `@@CODECOP_RESULT@@ <nonce> <base64 of the result JSON>`. The compiler's own message is the only text
// besides the outputs (`build.text`): the prover's repair call reads it.
//
// ops: probe (the program builds); diff_pair (child.go: each input twice, each call a process of its own; an output
// that differs between the two is not_deterministic; every output goes back as an example with a short text, as the
// Node and Python harnesses return the code against a sentinel).
package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"
)

const here = "/work/in"

var excludedTarget = fmt.Errorf("Go target excluded by native build constraints (%s/%s, cgo disabled).", runtime.GOOS, runtime.GOARCH)

var fileName = regexp.MustCompile(`^-- ([A-Za-z0-9_.]+\.go) --$`)

type plan struct {
	Generator    bool              `json:"generator"`
	TargetImport string            `json:"target_import"`
	TargetMarker int               `json:"target_marker"`
	Target       string            `json:"target"`
	Package      bool              `json:"package"`
	Op           string            `json:"op"`
	Inputs       []json.RawMessage `json:"inputs"`
	TextChars    int               `json:"text_chars"`
	Examples     int               `json:"examples"`
	TimeoutS     float64           `json:"timeout_s"`
	CallS        float64           `json:"call_timeout_s"`
	MaxAnswerB   int               `json:"max_answer_bytes"`
}

type answer struct {
	Reached bool   `json:"reached"`
	OK      bool   `json:"ok"`
	Text    string `json:"text"`
	Raised  string `json:"raised"`
	Net     int    `json:"net"`
}

func printable(s string, n int) string {
	r := []rune(strings.ReplaceAll(strings.ReplaceAll(s, "\r", ""), "\n", " | "))
	if len(r) > n {
		r = r[:n]
	}
	return string(r)
}

func unpack(text string) (map[string]string, error) {
	files := map[string]string{}
	cur := ""
	var b strings.Builder
	for _, line := range strings.Split(text, "\n") {
		if m := fileName.FindStringSubmatch(line); m != nil {
			if cur != "" {
				files[cur] = b.String()
			}
			cur = m[1]
			b.Reset()
			continue
		}
		if cur != "" {
			b.WriteString(line + "\n")
		}
	}
	if cur != "" {
		files[cur] = b.String()
	}
	if len(files) == 0 {
		return nil, fmt.Errorf("no files")
	}
	return files, nil
}

func goEnv() []string {
	env := []string{"PATH=/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin", "HOME=/work/home", "GOCACHE=/work/gocache", "GOPATH=/work/gopath",
		"GOTMPDIR=/work/tmp", "GOFLAGS=-mod=mod", "GOPROXY=off", "GOTOOLCHAIN=local", "GOSUMDB=off", "GOTELEMETRY=off", "GOWORK=off",
		"CGO_ENABLED=0", "GOENV=off"}
	if os.Getenv("CODECOP_GOMODCACHE") == "/deps/modules" {
		env = append(env, "GOMODCACHE=/deps/modules")
	}
	return env
}

// Instrument the disposable source copy once. The scenario process samples
// standard coverage counters around each call, excluding package initialization.
func instrument(ctx context.Context, p plan, files map[string]string, samePackage bool) error {
	if !filepath.IsLocal(p.Target) || p.TargetImport == "" || !strings.HasSuffix(p.Target, ".go") {
		return fmt.Errorf("invalid package target")
	}
	file := filepath.Join(here, "repo", p.Target)
	cmd := exec.CommandContext(ctx, "go", "tool", "cover", "-mode=atomic", "-var=CodeCopExecCoverage", file)
	cmd.Env = goEnv()
	data, err := cmd.Output()
	if err != nil {
		return err
	}
	if err := os.WriteFile(file, data, 0o644); err != nil {
		return err
	}
	imp, prefix := fmt.Sprintf("target %q", p.TargetImport), "target."
	if samePackage {
		imp, prefix = "", ""
	}
	files["codecop_target.go"] = fmt.Sprintf(`package main
import (
    %s
    "sync/atomic"
)
func init() {
    codecopCount = func() uint64 {
        var n uint64
        cov := &%sCodeCopExecCoverage
        line := %d
        for i := range cov.Count {
            if line == 0 || (int(cov.Pos[3*i]) <= line && line <= int(cov.Pos[3*i+1])) {
                n += uint64(atomic.LoadUint32(&cov.Count[i]))
            }
        }
        return n
    }
}
`, imp, prefix, p.TargetMarker)
	return nil
}

// build writes the program and builds it; "" or the compiler's message.
func build(ctx context.Context, p plan) (string, error) {
	realPackage, target := p.Package, p.Target
	raw, err := os.ReadFile(filepath.Join(here, "codecop_snippet.txtar"))
	if err != nil {
		return "", err
	}
	files, err := unpack(string(raw))
	if err != nil {
		return "", err
	}
	prog := "/work/run/prog"
	samePackage := false
	env := goEnv()
	if realPackage {
		env = append(env, "GOFLAGS=-mod=readonly")
		work := filepath.Join(here, "repo", "go.work")
		if _, err := os.Stat(work); err == nil {
			env = append(env, "GOWORK="+work)
		}
		if _, err := os.Stat(filepath.Join(here, "repo", "vendor", "modules.txt")); err == nil {
			env = append(env, "GOFLAGS=-mod=vendor")
		}

		// Build a client inside the supplied module, or a test in a command package.
		root := filepath.Join(here, "repo")
		module := root
		if _, err := os.Stat(filepath.Join(root, "go.work")); err == nil {
			if !filepath.IsLocal(target) {
				return "", fmt.Errorf("invalid Go workspace target")
			}
			module = filepath.Dir(filepath.Join(root, target))
			for module != root {
				if _, err := os.Stat(filepath.Join(module, "go.mod")); err == nil {
					break
				}
				module = filepath.Dir(module)
			}
		}
		prog = filepath.Join(module, ".codecop-driver")
		if len(files) != 1 || files["codecop_driver.go"] == "" {
			return "", fmt.Errorf("invalid package driver")
		}
		if !filepath.IsLocal(target) {
			return "", fmt.Errorf("invalid Go target")
		}
		// Ask Go about file suffixes, constraints and cgo before instrumentation.
		dir := filepath.Dir(filepath.Join(root, target))
		list := exec.CommandContext(ctx, "go", "list", "-find", "-e", "-json=Name,GoFiles", ".")
		list.Dir, list.Env = dir, env
		var pkg struct {
			Name    string
			GoFiles []string
		}
		data, err := list.Output()
		if err != nil || json.Unmarshal(data, &pkg) != nil {
			return "Could not inspect native Go package.", nil
		}
		if !p.Generator && !slices.Contains(pkg.GoFiles, filepath.Base(target)) {
			return "", excludedTarget
		}
		samePackage = p.Generator || pkg.Name == "main"
		if samePackage {
			prog = dir
		}
		if err := instrument(ctx, p, files, samePackage); err != nil {
			return "Could not instrument the package target for coverage.", nil
		}
	}
	if err := os.MkdirAll(prog, 0o755); err != nil {
		return "", err
	}
	main, err := os.ReadFile(filepath.Join(here, "child.go"))
	if err != nil {
		return "", err
	}
	files["codecop_main.go"] = string(main)
	if samePackage {
		// Go test supplies its own entrypoint, leaving the application's main callable.
		files["codecop_testmain.go"] = "package main\nimport \"testing\"\nfunc TestMain(m *testing.M) { codecopRun() }\n"
	} else {
		files["codecop_main.go"] += "\nfunc main() { codecopRun() }\n"
	}
	if realPackage {
		// The client must also compile when the supplied go.mod predates Go 1.18.
		files["codecop_any.go"] = "package main\ntype any = interface{}\n"
	}
	network := realPackage
	for _, t := range files {
		network = network || strings.Contains(t, "\"net/http\"") || strings.Contains(t, "\"net\"")
	}
	if network { // the network's default ways out counted and refused (child.go reports the count)
		nf, err := os.ReadFile(filepath.Join(here, "net.go"))
		if err != nil {
			return "", err
		}
		files["codecop_net.go"] = string(nf)
	}
	ver := strings.TrimPrefix(runtime.Version(), "go")
	if parts := strings.SplitN(ver, ".", 3); len(parts) >= 2 {
		ver = parts[0] + "." + parts[1]
	}
	if !realPackage {
		files["go.mod"] = "module codecop\n\ngo " + ver + "\n"
	}
	args := []string{"build", "-o", "/work/run/codecop_prog", "."}
	if samePackage {
		args = []string{"test", "-c", "-vet=off", "-o", "/work/run/codecop_prog"}
		if p.Generator {
			args = append(args, "./"+filepath.Base(target))
		} else {
			args = append(args, ".")
		}
	}
	for name, text := range files {
		if samePackage {
			name = strings.TrimSuffix(name, ".go") + "_test.go"
			if _, err := os.Stat(filepath.Join(prog, name)); !os.IsNotExist(err) {
				return "Go test harness name conflict.", nil
			}
			if p.Generator {
				args = append(args, "./"+name)
			}
		}
		if err := os.WriteFile(filepath.Join(prog, name), []byte(text), 0o644); err != nil {
			return "", err
		}
	}
	cmd := exec.CommandContext(ctx, "go", args...)
	cmd.Dir, cmd.Env = prog, env
	out, err := cmd.CombinedOutput()
	if err != nil {
		msg := strings.ReplaceAll(string(out), "./", "")
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		return printable(msg, 1800), nil
	}
	return "", nil
}

// call runs the program once on one input: its answer, or an error code (timeout, other).
func call(input json.RawMessage, i int, limit time.Duration, maxB int) (answer, string) {
	r, w, err := os.Pipe()
	if err != nil {
		return answer{}, "other"
	}
	defer r.Close()
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	cmd := exec.Command("/work/run/codecop_prog", fmt.Sprint(i))
	cmd.Dir = "/work/run"
	cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/work/home", "TMPDIR=/work/tmp", "LANG=C.UTF-8", "GOTRACEBACK=none"}
	cmd.Stdin = bytes.NewReader(input)
	cmd.ExtraFiles = []*os.File{w}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		w.Close()
		return answer{}, "other"
	}
	w.Close()
	got := make(chan []byte, 1)
	go func() {
		var buf bytes.Buffer
		chunk := make([]byte, 65536)
		for {
			n, err := r.Read(chunk)
			if buf.Len()+n > maxB {
				got <- nil
				return
			}
			buf.Write(chunk[:n])
			if err != nil {
				got <- buf.Bytes()
				return
			}
		}
	}()
	done := make(chan struct{})
	go func() { cmd.Wait(); close(done) }()
	select {
	case <-done:
	case <-ctx.Done():
		syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		<-done
		return answer{}, "timeout"
	}
	syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	var raw []byte
	select {
	case raw = <-got:
	case <-time.After(5 * time.Second):
	}
	var a answer
	if raw == nil || json.Unmarshal(raw, &a) != nil || (!a.OK && a.Raised == "") {
		// no answer: the program ended itself (os.Exit, log.Fatal, a panic in another goroutine, a deadlock)
		return answer{Raised: "Exit"}, ""
	}
	return a, ""
}

func main() {
	syscall.Syscall(syscall.SYS_PRCTL, 4, 0, 0) // PR_SET_DUMPABLE 0
	began := time.Now()
	nb, _ := os.ReadFile(filepath.Join(here, ".nonce"))
	os.Remove(filepath.Join(here, ".nonce"))
	nonce := strings.TrimSpace(string(nb))
	var p plan
	pb, _ := os.ReadFile(filepath.Join(here, "plan.json"))
	json.Unmarshal(pb, &p)
	for _, d := range []string{"/work/run", "/work/home", "/work/tmp"} {
		os.MkdirAll(d, 0o755)
	}
	op := p.Op
	if op != "diff_pair" && op != "probe" {
		op = "other"
	}
	audit := map[string]int{"network_calls": 0, "writes_outside": 0, "programs": 0}
	result := map[string]any{"v": 1, "nonce": nonce, "op": op, "ok": false, "code": "", "exc": "", "audit": audit}
	defer func() {
		result["seconds"] = float64(time.Since(began).Milliseconds()) / 1000
		b, _ := json.Marshal(result)
		fmt.Printf("\n@@CODECOP_RESULT@@ %s %s\n", nonce, base64.StdEncoding.EncodeToString(b))
	}()
	total := time.Duration(p.TimeoutS * float64(time.Second))
	if total <= 0 {
		total = 300 * time.Second
	}
	deadline := began.Add(total - 5*time.Second)
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	msg, err := build(ctx, p)
	if err == excludedTarget {
		result["code"], result["exc"], result["build"] = "import_failed", "GoTargetExcluded", map[string]any{"text": err.Error()}
		return
	}
	if err != nil {
		result["code"] = map[bool]string{true: "timeout", false: "other"}[ctx.Err() != nil]
		return
	}
	if msg != "" {
		result["code"], result["exc"], result["build"] = "import_failed", "BuildError", map[string]any{"text": msg}
		return
	}
	if op != "diff_pair" {
		result["ok"], result["data"] = true, map[string]any{}
		return
	}
	limit := time.Duration(p.CallS * float64(time.Second))
	if limit <= 0 {
		limit = 30 * time.Second
	}
	maxB := p.MaxAnswerB
	if maxB <= 0 || maxB > 64<<20 {
		maxB = 64 << 20
	}
	cut := p.TextChars
	if cut <= 0 {
		cut = 160
	}
	examples := []map[string]any{}
	errorsOnly := true
	for i, in := range p.Inputs {
		var a struct {
			A []json.RawMessage `json:"a"`
		}
		if json.Unmarshal(in, &a) != nil || len(a.A) == 0 {
			result["code"] = "inputs_not_generatable"
			return
		}
		var outs [2]answer
		for k := 0; k < 2; k++ {
			if time.Now().After(deadline) {
				result["code"] = "timeout"
				return
			}
			got, code := call(a.A[0], i, limit, maxB)
			if code != "" {
				result["code"] = code
				return
			}
			audit["network_calls"] += got.Net
			if p.Package && !got.Reached {
				result["code"] = "target_not_reached"
				return
			}
			outs[k] = got
		}
		if outs[0].OK != outs[1].OK || outs[0].Text != outs[1].Text || outs[0].Raised != outs[1].Raised {
			result["code"] = "not_deterministic"
			return
		}
		text := outs[0].Text
		if !outs[0].OK {
			text = outs[0].Raised
		} else {
			errorsOnly = false
		}
		examples = append(examples, map[string]any{"i": i, "old_raised": !outs[0].OK, "new_raised": false,
			"old": map[string]any{"text": printable(text, cut+2)}, "new": map[string]any{"text": "__codecop_sentinel__"},
			"old_chars": len([]rune(text)), "new_chars": 20})
	}
	result["ok"] = true
	result["data"] = map[string]any{"compared": len(p.Inputs), "differed": len(examples), "dropped": 0,
		"errors_only": errorsOnly && len(examples) > 0, "examples": examples}
}

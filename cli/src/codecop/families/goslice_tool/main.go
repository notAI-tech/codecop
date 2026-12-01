// slicer: for one Go package directory, cut out every string-returning function whose transitive closure of
// package-level declarations uses only an allowlist of standard packages (a "pure slice"), and write a standalone
// program that calls each over its enumerable arguments (bools, constants of a named type) and prints JSON.
// The slicer only PARSES the repository; the program it writes is run elsewhere (container, no network).
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/parser"
	"go/printer"
	"go/token"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

var allow = map[string]bool{"fmt": true, "strings": true, "strconv": true, "sort": true, "slices": true, "maps": true, "unicode": true,
	"unicode/utf8": true, "bytes": true, "math": true, "errors": true, "time": true, "regexp": true, "encoding/json": true, "encoding/hex": true,
	"crypto/sha256": true, "crypto/md5": true, "crypto/sha1": true, "hash/fnv": true, "cmp": true, "text/template": true, "embed": true, "math/bits": true, "iter": true}

type decl struct {
	name    string
	node    ast.Node // *ast.FuncDecl or *ast.GenDecl(spec wrapped)
	file    *ast.File
	isFunc  bool
	recv    string
	refs    map[string]bool
	sels    map[string]bool // selector names used (possible methods)
	imports map[string]string
	impure  string
	embed   bool
}

func main() {
	dir, out := os.Args[1], os.Args[2]
	fset := token.NewFileSet()
	pkgs, err := parser.ParseDir(fset, dir, func(fi os.FileInfo) bool { return !strings.HasSuffix(fi.Name(), "_test.go") }, parser.ParseComments)
	if err != nil && len(pkgs) == 0 {
		fmt.Println(`{"error":"parse"}`)
		return
	}
	decls := map[string]*decl{}
	methods := map[string][]*decl{}
	enums := map[string][]string{} // type -> const names
	for _, pkg := range pkgs {
		if strings.HasSuffix(pkg.Name, "_test") {
			continue
		}
		for _, f := range pkg.Files {
			imps := map[string]string{}
			for _, im := range f.Imports {
				p := strings.Trim(im.Path.Value, `"`)
				n := filepath.Base(p)
				if im.Name != nil {
					n = im.Name.Name
				}
				imps[n] = p
			}
			for _, d := range f.Decls {
				switch x := d.(type) {
				case *ast.FuncDecl:
					dd := &decl{name: x.Name.Name, node: x, file: f, isFunc: true}
					if x.Recv != nil && len(x.Recv.List) > 0 {
						t := x.Recv.List[0].Type
						if s, ok := t.(*ast.StarExpr); ok {
							t = s.X
						}
						if ix, ok := t.(*ast.IndexExpr); ok {
							t = ix.X
						}
						if id, ok := t.(*ast.Ident); ok {
							dd.recv = id.Name
						}
						methods[dd.name] = append(methods[dd.name], dd)
					} else {
						decls[dd.name] = dd
					}
					scan(dd, imps)
				case *ast.GenDecl:
					if x.Tok == token.IMPORT {
						continue
					}
					var lastType string
					for _, sp := range x.Specs {
						one := &ast.GenDecl{Tok: x.Tok, Specs: []ast.Spec{sp}, Doc: x.Doc}
						switch s := sp.(type) {
						case *ast.TypeSpec:
							dd := &decl{name: s.Name.Name, node: one, file: f}
							decls[dd.name] = dd
							scan(dd, imps)
						case *ast.ValueSpec:
							if x.Tok == token.CONST {
								if id, ok := s.Type.(*ast.Ident); ok {
									lastType = id.Name
								} else if s.Type != nil || len(s.Values) > 0 {
									if len(s.Values) > 0 {
										if c, ok := s.Values[0].(*ast.CallExpr); ok {
											if id, ok := c.Fun.(*ast.Ident); ok {
												lastType = id.Name
											} else {
												lastType = ""
											}
										} else if s.Type == nil {
											lastType = ""
										}
									}
								}
							}
							whole := one
							iota := false
							ast.Inspect(x, func(n ast.Node) bool {
								if id, ok := n.(*ast.Ident); ok && id.Name == "iota" {
									iota = true
								}
								return true
							})
							if iota {
								whole = x
							}
							for _, n := range s.Names {
								if n.Name == "_" {
									continue
								}
								dd := &decl{name: n.Name, node: whole, file: f}
								if s.Doc != nil && strings.Contains(s.Doc.Text(), "go:embed") || x.Doc != nil && hasEmbed(x.Doc) || s.Doc != nil && hasEmbed(s.Doc) {
									dd.embed = true
								}
								decls[dd.name] = dd
								scan(dd, imps)
								if x.Tok == token.CONST && lastType != "" {
									enums[lastType] = append(enums[lastType], n.Name)
								}
							}
						}
					}
				}
			}
		}
	}
	// closure per target
	type target struct {
		d     *decl
		close []*decl
	}
	var targets []target
	var embeds []*decl
	report := map[string]string{}
	names := make([]string, 0, len(decls))
	for n := range decls {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, n := range names {
		d := decls[n]
		if !d.isFunc {
			continue
		}
		fd := d.node.(*ast.FuncDecl)
		if fd.Type.Results == nil || len(fd.Type.Results.List) == 0 || fd.Type.TypeParams != nil {
			continue
		}
		if id, ok := fd.Type.Results.List[0].Type.(*ast.Ident); !ok || id.Name != "string" {
			continue
		}
		seen := map[*decl]bool{}
		why := ""
		var walk func(x *decl)
		walk = func(x *decl) {
			if seen[x] || why != "" {
				return
			}
			seen[x] = true
			if x.impure != "" {
				why = x.name + " uses " + x.impure
				return
			}
			if x.embed {
				embeds = append(embeds, x)
			}
			for r := range x.refs {
				if y, ok := decls[r]; ok {
					walk(y)
				}
			}
			for s := range x.sels {
				for _, m := range methods[s] {
					if m.impure == "" {
						walk(m)
					}
				}
			}
		}
		walk(d)
		if why != "" {
			report[n] = "impure: " + why
			continue
		}
		var cl []*decl
		for x := range seen {
			cl = append(cl, x)
		}
		targets = append(targets, target{d, cl})
	}
	// embedded data files (SQL text, never code) are copied beside the program
	for _, e := range embeds {
		gd := e.node.(*ast.GenDecl)
		if gd.Doc == nil { continue }
		for _, c := range gd.Doc.List {
			if !strings.HasPrefix(c.Text, "//go:embed") { continue }
			for _, pat := range strings.Fields(c.Text)[1:] {
				ms, _ := filepath.Glob(filepath.Join(dir, pat))
				for _, m := range ms {
					filepath.Walk(m, func(pth string, fi os.FileInfo, err error) error {
						if err != nil || fi.IsDir() { return nil }
						ext := filepath.Ext(pth)
						if ext != ".sql" && ext != ".tmpl" && ext != ".txt" && ext != ".json" && ext != ".tpl" { return nil }
						rel, _ := filepath.Rel(dir, pth)
						b, _ := os.ReadFile(pth)
						os.MkdirAll(filepath.Join(out, filepath.Dir(rel)), 0o755)
						os.WriteFile(filepath.Join(out, rel), b, 0o644)
						return nil
					})
				}
			}
		}
	}
	// one program for the package
	used := map[*decl]bool{}
	imps := map[string]string{"encoding/json": "json", "fmt": "fmt", "os": "os"}
	if len(embeds) > 0 { imps["embed"] = "_" }
	for _, t := range targets {
		for _, x := range t.close {
			used[x] = true
		}
	}
	var buf bytes.Buffer
	printed := map[ast.Node]bool{}
	var ds []*decl
	for x := range used {
		ds = append(ds, x)
	}
	sort.Slice(ds, func(i, j int) bool { return ds[i].name+ds[i].recv < ds[j].name+ds[j].recv })
	for _, x := range ds {
		if printed[x.node] {
			continue
		}
		printed[x.node] = true
		for k, v := range x.imports {
			imps[v] = k
		}
		printer.Fprint(&buf, fset, x.node)
		buf.WriteString("\n\n")
	}
	var drv bytes.Buffer
	drv.WriteString("type zzRow struct{ Fn string `json:\"fn\"`; Args []string `json:\"args\"`; Out string `json:\"out\"`; Panic bool `json:\"panic,omitempty\"` }\nfunc zzCall(fn string, args []string, f func() string) { r := zzRow{Fn: fn, Args: args}; func() { defer func() { if recover() != nil { r.Panic = true } }(); r.Out = f() }(); b, _ := json.Marshal(r); fmt.Fprintln(os.Stdout, string(b)) }\nfunc main() {\n")
	for _, t := range targets {
		fd := t.d.node.(*ast.FuncDecl)
		type par struct {
			name string
			vals []string
		}
		var ps []par
		ok := true
		i := 0
		for _, f := range fd.Type.Params.List {
			var tb bytes.Buffer
			printer.Fprint(&tb, fset, f.Type)
			ts := tb.String()
			n := len(f.Names)
			if n == 0 {
				n = 1
			}
			for k := 0; k < n; k++ {
				i++
				var vals []string
				switch {
				case ts == "bool":
					vals = []string{"false", "true"}
				case ts == "string":
					vals = []string{fmt.Sprintf("\"ZZARG%d\"", i)}
				case strings.HasPrefix(ts, "..."):
					vals = []string{""}
				case len(enums[ts]) > 0:
					vals = enums[ts]
					if len(vals) > 12 {
						vals = vals[:12]
					}
				case strings.HasPrefix(ts, "[]") && len(enums[ts[2:]]) > 0:
					vals = []string{ts + "{" + strings.Join(enums[ts[2:]], ", ") + "}", ts + "{" + enums[ts[2:]][0] + "}"}
				case ts == "[]string":
					vals = []string{fmt.Sprintf("[]string{\"ZZARG%d\"}", i)}
				case ts == "int" || ts == "int64" || ts == "int32" || ts == "uint64" || ts == "uint" || ts == "float64":
					vals = []string{"1"}
				case strings.HasPrefix(ts, "*") && decls[ts[1:]] != nil:
					vals = []string{"nil", "new(" + ts[1:] + ")"}
				case strings.HasPrefix(ts, "func"):
					ok = false
				default:
					vals = []string{"*new(" + ts + ")"}
				}
				ps = append(ps, par{"", vals})
			}
		}
		if !ok {
			report[t.d.name] = "param: func"
			continue
		}
		combos := [][]string{{}}
		for _, p := range ps {
			var nx [][]string
			for _, c := range combos {
				for _, v := range p.vals {
					if len(nx) >= 64 {
						break
					}
					nx = append(nx, append(append([]string{}, c...), v))
				}
			}
			combos = nx
		}
		nres := 0
		for _, r := range fd.Type.Results.List {
			if len(r.Names) == 0 {
				nres++
			} else {
				nres += len(r.Names)
			}
		}
		for _, c := range combos {
			var args []string
			for _, a := range c {
				if a != "" {
					args = append(args, a)
				}
			}
			qs := make([]string, len(args))
			for qi, a := range args { qs[qi] = fmt.Sprintf("%q", a) }
			lit := "[]string{" + strings.Join(qs, ", ") + "}"
			lhs := "r"
			for k := 1; k < nres; k++ {
				lhs += ", _"
			}
			fmt.Fprintf(&drv, "\tzzCall(%q, %s, func() string { %s := %s(%s); return r })\n", t.d.name, lit, lhs, t.d.name, strings.Join(args, ", "))
		}
		report[t.d.name] = fmt.Sprintf("ok: %d calls", len(combos))
	}
	drv.WriteString("}\n")
	var head bytes.Buffer
	head.WriteString("package main\n\nimport (\n")
	for p, n := range imps {
		if filepath.Base(p) == n {
			fmt.Fprintf(&head, "\t%q\n", p)
		} else {
			fmt.Fprintf(&head, "\t%s %q\n", n, p)
		}
	}
	head.WriteString(")\n\n")
	os.MkdirAll(out, 0o755)
	os.WriteFile(filepath.Join(out, "main.go"), append(append(head.Bytes(), buf.Bytes()...), drv.Bytes()...), 0o644)
	os.WriteFile(filepath.Join(out, "go.mod"), []byte("module slice\ngo 1.24\n"), 0o644)
	rb, _ := json.MarshalIndent(report, "", " ")
	os.WriteFile(filepath.Join(out, "report.json"), rb, 0o644)
}

func hasEmbed(cg *ast.CommentGroup) bool {
	for _, c := range cg.List {
		if strings.Contains(c.Text, "go:embed") {
			return true
		}
	}
	return false
}

func scan(d *decl, imps map[string]string) {
	d.refs, d.sels, d.imports = map[string]bool{}, map[string]bool{}, map[string]string{}
	ast.Inspect(d.node, func(n ast.Node) bool {
		switch x := n.(type) {
		case *ast.SelectorExpr:
			if id, ok := x.X.(*ast.Ident); ok {
				if p, isImp := imps[id.Name]; isImp && id.Obj == nil {
					d.imports[id.Name] = p
					if !allow[p] {
						d.impure = p
					}
					return false
				}
			}
			d.sels[x.Sel.Name] = true
		case *ast.Ident:
			d.refs[x.Name] = true
		case *ast.GoStmt:
			d.impure = "go statement"
		}
		return true
	})
	if fd, ok := d.node.(*ast.FuncDecl); ok && fd.Body == nil {
		d.impure = "no body"
	}
}

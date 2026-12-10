// CodeCop's call harness for Go (built once into CodeCop's cache with the local toolchain, standard library only). One JSON
// request on stdin, one JSON line out. The call shape is replayed against CodeCop's stand-in server; nothing of the
// repository is compiled or run.
//
// ops:
//   version
//   client {base, calls, mode: transport_per_call|client_per_call|shared, cafile}
//          transport_per_call: a new http.Transport (and client) per call, as written; client_per_call: a new
//          http.Client{} per call on the default transport; shared: one client and transport (the fix)
//   hang   {url, timeout_ms, mode: default_client|client}   one call against a listener that never answers
//   inloop {base, items, bound, mode: as_written|fix, verb, cafile}
//          as_written: `items` calls one after another on one client; fix: at most `bound` in flight on the same client
//          (a semaphore), the answers kept in item order
package main

import (
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"runtime"
	"strings"
	"sync"
	"time"
)

type Req struct {
	Op        string  `json:"op"`
	Base      string  `json:"base"`
	Calls     int     `json:"calls"`
	Mode      string  `json:"mode"`
	Cafile    string  `json:"cafile"`
	URL       string  `json:"url"`
	TimeoutMs float64 `json:"timeout_ms"`
	Items     int     `json:"items"`
	Bound     int     `json:"bound"`
	Verb      string  `json:"verb"`
}

func out(v interface{}) {
	b, _ := json.Marshal(v)
	fmt.Println(string(b))
}

func tlsConf(cafile string) *tls.Config {
	if cafile == "" {
		return nil
	}
	pem, err := os.ReadFile(cafile)
	if err != nil {
		return nil
	}
	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(pem)
	return &tls.Config{RootCAs: pool}
}

func client(r Req) {
	conf := tlsConf(r.Cafile)
	if conf != nil {
		// the default transport must trust the stand-in too, for the shape that uses it
		http.DefaultTransport.(*http.Transport).TLSClientConfig = conf
	}
	h := sha256.New()
	per := []float64{}
	var shared *http.Client
	if r.Mode == "shared" {
		shared = &http.Client{Transport: &http.Transport{TLSClientConfig: conf}}
	}
	t0 := time.Now()
	for i := 0; i < r.Calls; i++ {
		t := time.Now()
		c := shared
		var tr *http.Transport
		if c == nil {
			if r.Mode == "transport_per_call" {
				tr = &http.Transport{TLSClientConfig: conf}
				c = &http.Client{Transport: tr}
			} else {
				c = &http.Client{}
			}
		}
		resp, err := c.Get(fmt.Sprintf("%s/k%d", r.Base, i))
		if err != nil {
			out(map[string]string{"error": err.Error()})
			return
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		h.Write(b)
		if tr != nil {
			tr.CloseIdleConnections()
		}
		per = append(per, float64(time.Since(t).Microseconds())/1000)
	}
	total := float64(time.Since(t0).Microseconds()) / 1000
	out(map[string]interface{}{"ms_per_call": total / float64(r.Calls), "per_call_ms": per, "hash": hex.EncodeToString(h.Sum(nil))})
}

func hang(r Req) {
	t := time.Now()
	var err error
	if r.Mode == "default_client" && r.TimeoutMs == 0 {
		var resp *http.Response
		resp, err = http.Get(r.URL)
		if err == nil {
			resp.Body.Close()
		}
	} else {
		c := &http.Client{}
		if r.TimeoutMs > 0 {
			c.Timeout = time.Duration(r.TimeoutMs) * time.Millisecond
		}
		var resp *http.Response
		resp, err = c.Get(r.URL)
		if err == nil {
			resp.Body.Close()
		}
	}
	e := "returned"
	if err != nil {
		e = "error"
	}
	out(map[string]interface{}{"returned": true, "seconds": time.Since(t).Seconds(), "error": e})
}

func inloop(r Req) {
	c := &http.Client{Transport: &http.Transport{TLSClientConfig: tlsConf(r.Cafile), MaxIdleConnsPerHost: r.Bound}}
	results := make([]string, r.Items)
	errs := make([]error, r.Items)
	var mu sync.Mutex
	flying, peak := 0, 0
	one := func(i int) {
		mu.Lock()
		flying++
		if flying > peak {
			peak = flying
		}
		mu.Unlock()
		var resp *http.Response
		var err error
		url := fmt.Sprintf("%s/k%d", r.Base, i)
		if strings.EqualFold(r.Verb, "post") {
			resp, err = c.Post(url, "application/json", strings.NewReader(fmt.Sprintf("{\"q\":%d}", i)))
		} else {
			resp, err = c.Get(url)
		}
		if err == nil {
			b, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			results[i] = string(b)
		}
		errs[i] = err
		mu.Lock()
		flying--
		mu.Unlock()
	}
	t := time.Now()
	if r.Mode == "as_written" {
		for i := 0; i < r.Items; i++ {
			one(i)
		}
	} else {
		sem := make(chan struct{}, r.Bound)
		var wg sync.WaitGroup
		for i := 0; i < r.Items; i++ {
			wg.Add(1)
			sem <- struct{}{}
			go func(i int) {
				defer wg.Done()
				one(i)
				<-sem
			}(i)
		}
		wg.Wait()
	}
	wall := float64(time.Since(t).Microseconds()) / 1000
	h := sha256.New()
	answered := 0
	for i, s := range results {
		if errs[i] != nil {
			out(map[string]string{"error": errs[i].Error()})
			return
		}
		answered++
		h.Write([]byte(s))
		h.Write([]byte{0})
	}
	out(map[string]interface{}{"wall_ms": wall, "hash": hex.EncodeToString(h.Sum(nil)), "answered": answered, "peak_in_flight": peak})
}

func main() {
	var r Req
	b, _ := io.ReadAll(os.Stdin)
	if err := json.Unmarshal(b, &r); err != nil {
		out(map[string]string{"error": err.Error()})
		return
	}
	switch r.Op {
	case "version":
		out(map[string]string{"go": runtime.Version()})
	case "client":
		client(r)
	case "hang":
		hang(r)
	case "inloop":
		inloop(r)
	default:
		out(map[string]string{"error": "unknown op " + r.Op})
	}
}

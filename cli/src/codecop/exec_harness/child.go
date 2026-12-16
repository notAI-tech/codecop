// The main of a lifted Go program (exec_harness/parent.go builds it with the lifted code, the prelude and the driver as
// one package main): the only code that runs repository code. One call per process: it reads the case (JSON) on stdin,
// seeds the randomness from the call's index (argv[1]), calls the driver's scenario(case) and writes one JSON answer to
// fd 3: {"ok": true, "text": <the output as JSON>} or {"raised": <a panic's kind>}, with the network calls counted
// (net.go). The lifter (lift_go.py) rewrites time.Now/Since/Until, math/rand and crypto/rand to the names below: Go
// cannot be patched at run time. The clock is frozen at 2026-01-01T00:00:00Z; the driver may set codecopClock.
package main

import (
	"encoding/json"
	"io"
	"math/big"
	mrand "math/rand"
	mrand2 "math/rand/v2"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"
)

var codecopClock = time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)

func codecopNow() time.Time                  { return codecopClock }
func codecopSince(t time.Time) time.Duration { return codecopClock.Sub(t) }
func codecopUntil(t time.Time) time.Duration { return t.Sub(codecopClock) }

var codecopMathRand = mrand.New(mrand.NewSource(1))
var codecopRandV2 = mrand2.New(mrand2.NewPCG(1, 2))
var codecopCryptoRand = mrand.New(mrand.NewSource(2))
var codecopNetCalls int
var codecopCount func() uint64

type codecopReaderT struct{}

func (codecopReaderT) Read(b []byte) (int, error) { return codecopCryptoRand.Read(b) }

var codecopCryptoReader io.Reader = codecopReaderT{}

func codecopCryptoRead(b []byte) (int, error) { return io.ReadFull(codecopCryptoReader, b) }

func codecopCryptoInt(_ io.Reader, max *big.Int) (*big.Int, error) {
	return new(big.Int).Rand(codecopCryptoRand, max), nil
}

func codecopCryptoText() string {
	const abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
	b := make([]byte, 26)
	for i := range b {
		b[i] = abc[codecopCryptoRand.Intn(len(abc))]
	}
	return string(b)
}

func codecopPanicName(r any) string {
	e, ok := r.(runtime.Error)
	if !ok {
		return "Panic"
	}
	m := e.Error()
	switch {
	case strings.Contains(m, "nil pointer") || strings.Contains(m, "nil map"):
		return "NilPointerError"
	case strings.Contains(m, "index out of range") || strings.Contains(m, "slice bounds"):
		return "IndexError"
	case strings.Contains(m, "interface conversion"):
		return "TypeError"
	case strings.Contains(m, "divide by zero"):
		return "ZeroDivisionError"
	}
	return "RuntimeError"
}

func codecopRun() {
	reached := false
	out := map[string]any{}
	defer func() {
		out["net"] = codecopNetCalls
		out["reached"] = reached
		b, _ := json.Marshal(out)
		f := os.NewFile(3, "answer")
		f.Write(b)
		f.Close()
		os.Exit(0)
	}()
	i, _ := strconv.Atoi(os.Args[len(os.Args)-1])
	seed := int64(1000003*(i+1) + 7)
	codecopMathRand = mrand.New(mrand.NewSource(seed))
	codecopRandV2 = mrand2.New(mrand2.NewPCG(uint64(seed), 7))
	codecopCryptoRand = mrand.New(mrand.NewSource(seed + 1))
	raw, _ := io.ReadAll(os.Stdin)
	func() {
		defer func() {
			if r := recover(); r != nil {
				out = map[string]any{"raised": codecopPanicName(r)}
			}
		}()
		var v any
		func() {
			if codecopCount != nil {
				before := codecopCount()
				defer func() { reached = codecopCount() > before }()
			}
			v = scenario(json.RawMessage(raw))
		}()
		b, err := json.Marshal(v)
		if err != nil {
			out = map[string]any{"raised": "MarshalError"}
			return
		}
		out = map[string]any{"ok": true, "text": string(b)}
	}()
}

// Added to a lifted Go program that imports net or net/http (exec_harness/parent.go): the default HTTP transport and the
// default resolver count each call and fail it (the container has no network anyway); child.go reports the count and a
// run with any is refused, as Python's and Node's counters do. A driver that sets http.DefaultTransport inside scenario
// to an in-process fake replaces this one (a stand-in for the outside service).
package main

import (
	"context"
	"errors"
	"net"
	"net/http"
)

type codecopNoNetwork struct{}

func (codecopNoNetwork) RoundTrip(*http.Request) (*http.Response, error) {
	codecopNetCalls++
	return nil, errors.New("codecop: no network")
}

func init() {
	http.DefaultTransport = codecopNoNetwork{}
	net.DefaultResolver = &net.Resolver{PreferGo: true, Dial: func(context.Context, string, string) (net.Conn, error) {
		codecopNetCalls++
		return nil, errors.New("codecop: no network")
	}}
}

# The image an isolated builder run uses for Go: the Go toolchain and strace (every side effect is traced).
# Built once by `codecop families image go`; it never holds repository code.
FROM docker.io/library/golang:1.24-alpine
RUN apk add --no-cache strace
LABEL codecop=1 codecop.role=isolated

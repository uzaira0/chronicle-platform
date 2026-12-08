// Caddy with the rate-limit plugin: the main package `xcaddy build` generates (xcaddy v0.4, as run by the
// caddy:2.11.9-builder image), kept here so go.mod and go.sum fix every module version instead of `go get`
// choosing them at build time. Regenerate go.mod/go.sum as xcaddy did: `go mod init caddy`, the go-jose v3
// replace, `go get github.com/caddyserver/caddy/v2@<v> github.com/mholt/caddy-ratelimit@<v>`, `go mod tidy`.
package main

import (
	"crypto/tls"
	_ "time/tzdata"

	caddycmd "github.com/caddyserver/caddy/v2/cmd"
	"github.com/caddyserver/caddy/v2/modules/caddytls"

	// plug in Caddy modules here
	_ "github.com/caddyserver/caddy/v2/modules/standard"
	_ "github.com/mholt/caddy-ratelimit"
)

// Caddy 2.11.9 names one ML-KEM hybrid, x25519mlkem768, in its `curves` and `tls_curves` options, although the
// Go 1.27 crypto/tls it is built with also implements the NIST-curve hybrids. Naming them lets the Caddyfiles
// list ML-KEM-1024 (secp384r1mlkem1024) explicitly; both options look names up in this map when they are used.
func init() {
	caddytls.SupportedCurves["secp256r1mlkem768"] = tls.SecP256r1MLKEM768
	caddytls.SupportedCurves["secp384r1mlkem1024"] = tls.SecP384r1MLKEM1024
}

func main() {
	caddycmd.Main()
}

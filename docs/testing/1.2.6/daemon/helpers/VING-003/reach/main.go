// Whether the authority's directory comes back to where this runs: reach URL; exit 0 when it does. It is a
// Go program, as Caddy is, so inside Caddy's container it uses the same names, roots, TLS and network.
package main

import (
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

func main() {
	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(os.Args[1])
	if err != nil {
		fmt.Println(err)
		shown(os.Args[1])
		os.Exit(1)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil || resp.StatusCode != 200 || !strings.Contains(string(body), "newOrder") {
		fmt.Println("not the directory: status", resp.StatusCode, err)
		os.Exit(1)
	}
}

// shown says, after a failure, which certificate the address gave and whether the bundle here holds its
// issuer. All of them are certificates of the test authority.
func shown(address string) {
	u, err := url.Parse(address)
	if err != nil {
		return
	}
	conn, err := tls.DialWithDialer(&net.Dialer{Timeout: 5 * time.Second}, "tcp", net.JoinHostPort(u.Hostname(), "443"),
		&tls.Config{InsecureSkipVerify: true})
	if err != nil {
		return
	}
	defer conn.Close()
	leaf := conn.ConnectionState().PeerCertificates[0]
	fmt.Printf("; shown %q by %q from %s", leaf.Subject.CommonName, leaf.Issuer.CommonName, conn.RemoteAddr())
	data, err := os.ReadFile("/etc/ssl/certs/ca-certificates.crt")
	if err != nil {
		return
	}
	count, found := 0, "no"
	for block, rest := pem.Decode(data); block != nil; block, rest = pem.Decode(rest) {
		cert, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			continue
		}
		count++
		if cert.Subject.CommonName == leaf.Issuer.CommonName {
			sum := sha256.Sum256(cert.Raw)
			found = fmt.Sprintf("yes, %x, signs it: %v", sum[:4], leaf.CheckSignatureFrom(cert) == nil)
		}
	}
	fmt.Printf("; %d certificates in the bundle, the issuer among them: %s\n", count, found)
}

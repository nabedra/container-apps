// Whether the authority's directory comes back to where this runs: reach URL; exit 0 when it does. It is a
// Go program, as Caddy is, so inside Caddy's container it uses the same names, roots, TLS and network.
package main

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

func main() {
	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(os.Args[1])
	if err != nil {
		fmt.Println(err)
		os.Exit(1)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil || resp.StatusCode != 200 || !strings.Contains(string(body), "newOrder") {
		fmt.Println("not the directory: status", resp.StatusCode, err)
		os.Exit(1)
	}
}

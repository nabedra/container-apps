// The app behind the ingress: any method, 1 KiB back, after ?delay=ms.
package main

import (
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

func main() {
	body := []byte(strings.Repeat("x", 1024))
	http.ListenAndServe(":8080", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if ms, err := strconv.Atoi(r.URL.Query().Get("delay")); err == nil {
			time.Sleep(time.Duration(ms) * time.Millisecond)
		}
		w.Header().Set("Content-Length", "1024")
		_, _ = w.Write(body)
	}))
}

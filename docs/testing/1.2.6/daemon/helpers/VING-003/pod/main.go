// The app behind the ingress: any method, 1 KiB back, after ?delay=ms. A request with X-Check-Id is
// written to the log the moment it arrives: that log is how the judge knows that a request never got here.
package main

import (
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"
)

func main() {
	body := []byte(strings.Repeat("x", 1024))
	http.ListenAndServe(":8080", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if id := r.Header.Get("X-Check-Id"); id != "" {
			fmt.Println(id)
		}
		_, _ = io.Copy(io.Discard, r.Body)
		if ms, err := strconv.Atoi(r.URL.Query().Get("delay")); err == nil {
			time.Sleep(time.Duration(ms) * time.Millisecond)
		}
		w.Header().Set("Content-Length", "1024")
		_, _ = w.Write(body)
	}))
}

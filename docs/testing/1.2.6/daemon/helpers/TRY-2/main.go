// A pod, a stand-in for the new ingress, and the load for the takeover experiment. Standard library only.
//
//	toy pod ADDR                      answers 1 KiB; echoes on an upgraded connection
//	toy ingress NAME CONTROL [CERT KEY]
//	                                  proxies :80 and :443 to the pod. Uses the sockets systemd gave it, or opens
//	                                  its own beside the running program's. Control over HTTP on CONTROL:
//	                                  /steer?i=N /count /drain?close=1
//	toy load SECONDS NEW KEPT V4 V6   new connections a second, and kept ones with 10 requests a second each
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/signal"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

const podAddr = "127.0.0.1:18090"

func main() {
	switch os.Args[1] {
	case "pod":
		pod(os.Args[2])
	case "ingress":
		ingress(os.Args[2], os.Args[3], os.Args[4:])
	case "load":
		load()
	}
}

func pod(addr string) {
	body := bytes.Repeat([]byte("x"), 1024)
	die(http.ListenAndServe(addr, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Upgrade") != "" {
			c, rw, err := w.(http.Hijacker).Hijack()
			if err != nil {
				return
			}
			defer c.Close()
			io.WriteString(c, "HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: "+r.Header.Get("Upgrade")+"\r\n\r\n")
			io.Copy(c, rw)
			return
		}
		io.Copy(io.Discard, r.Body)
		w.Write(body)
	})))
}

func die(err error) {
	fmt.Fprintln(os.Stderr, err)
	os.Exit(1)
}

// ───────────── the stand-in for the ingress ─────────────

type filter struct {
	code uint16
	jt   uint8
	jf   uint8
	k    uint32
}
type program struct {
	len uint16
	_   [6]byte
	f   *filter
}

func steer(l *net.TCPListener, index int) error {
	raw, err := l.SyscallConn()
	if err != nil {
		return err
	}
	p := program{len: 1, f: &filter{code: 0x06, k: uint32(index)}}
	var e syscall.Errno
	raw.Control(func(fd uintptr) {
		_, _, e = syscall.Syscall6(syscall.SYS_SETSOCKOPT, fd, syscall.SOL_SOCKET, 51, uintptr(unsafe.Pointer(&p)), unsafe.Sizeof(p), 0)
	})
	if e != 0 {
		return e
	}
	return nil
}

func listeners(ports ...string) []*net.TCPListener {
	var out []*net.TCPListener
	if n, _ := strconv.Atoi(os.Getenv("LISTEN_FDS")); n > 0 {
		for i := 0; i < n; i++ {
			l, err := net.FileListener(os.NewFile(uintptr(3+i), "systemd"))
			if err != nil {
				die(err)
			}
			out = append(out, l.(*net.TCPListener))
		}
		return out
	}
	lc := net.ListenConfig{Control: func(_, _ string, c syscall.RawConn) error {
		return c.Control(func(fd uintptr) { syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, 15, 1) })
	}}
	for _, p := range ports {
		l, err := lc.Listen(context.Background(), "tcp", ":"+p)
		if err != nil {
			die(err)
		}
		out = append(out, l.(*net.TCPListener))
	}
	return out
}

func notify(state string) {
	if at := os.Getenv("NOTIFY_SOCKET"); at != "" {
		if c, err := net.Dial("unixgram", at); err == nil {
			c.Write([]byte(state))
			c.Close()
		}
	}
}

func ingress(name, control string, certs []string) {
	ports := []string{"80", "443"}
	if p := os.Getenv("PORTS"); p != "" {
		ports = strings.Split(p, ",")
	}
	ls := listeners(ports...)
	target, _ := url.Parse("http://" + podAddr)
	proxy := httputil.NewSingleHostReverseProxy(target)
	proxy.Transport = &http.Transport{MaxIdleConnsPerHost: 512}
	proxy.ErrorLog = nil
	var open sync.WaitGroup
	h := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Upgrade") != "" { // Shutdown does not wait for these
			open.Add(1)
			defer open.Done()
		}
		w.Header().Set("X-Served-By", name)
		if d, err := time.ParseDuration(r.URL.Query().Get("wait")); err == nil {
			time.Sleep(d)
		}
		proxy.ServeHTTP(w, r)
	})
	var taken atomic.Int64
	count := func(c net.Conn, s http.ConnState) {
		if s == http.StateNew {
			taken.Add(1)
		}
	}
	var servers []*http.Server
	for i, l := range ls {
		s := &http.Server{Handler: h, ConnState: count}
		servers = append(servers, s)
		if i == 1 && len(certs) == 2 {
			go s.ServeTLS(l, certs[0], certs[1])
		} else {
			go s.Serve(l)
		}
	}
	// Takes no new connections, finishes the open ones, ends.
	drain := func(limit time.Duration) {
		ctx, stop := context.WithTimeout(context.Background(), limit)
		defer stop()
		var all sync.WaitGroup
		for _, s := range servers {
			all.Add(1)
			go func() { defer all.Done(); s.Shutdown(ctx) }()
		}
		all.Wait()
		done := make(chan struct{})
		go func() { open.Wait(); close(done) }()
		select {
		case <-done:
		case <-ctx.Done():
		}
		fmt.Println(name, "drained after", taken.Load(), "connections")
		os.Exit(0)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/steer", func(w http.ResponseWriter, r *http.Request) {
		i, _ := strconv.Atoi(r.URL.Query().Get("i"))
		for _, l := range ls {
			if err := steer(l, i); err != nil {
				fmt.Fprintln(w, "error:", err)
				return
			}
		}
		fmt.Fprintln(w, "every new connection goes to socket", i)
	})
	mux.HandleFunc("/count", func(w http.ResponseWriter, r *http.Request) { fmt.Fprintln(w, name, os.Getpid(), taken.Load()) })
	mux.HandleFunc("/drain", func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprintln(w, "draining")
		go drain(24 * time.Hour)
	})
	os.Remove(control)
	cl, err := net.Listen("unix", control)
	if err != nil {
		die(err)
	}
	go http.Serve(cl, mux)
	notify("READY=1\nSTATUS=" + name + " takes connections")
	term := make(chan os.Signal, 1)
	signal.Notify(term, syscall.SIGTERM)
	<-term
	notify("STOPPING=1")
	drain(5 * time.Second)
}

// ───────────── the load ─────────────

type tally struct {
	sync.Mutex
	began   time.Time
	results map[string]int // what "|" served by
	seconds map[int]map[string]int
	errors  []string
	slowest map[string]time.Duration
}

func (t *tally) add(what, by string, took time.Duration, err error) {
	t.Lock()
	defer t.Unlock()
	s := int(time.Since(t.began).Seconds())
	if err != nil {
		by = "FAILED"
		if len(t.errors) < 60 {
			t.errors = append(t.errors, fmt.Sprintf("%.3f %s: %v", time.Since(t.began).Seconds(), what, err))
		}
	}
	t.results[what+"|"+by]++
	if t.seconds[s] == nil {
		t.seconds[s] = map[string]int{}
	}
	t.seconds[s][by]++
	if took > t.slowest[what] {
		t.slowest[what] = took
	}
}

func by(h http.Header) string {
	if s := h.Get("X-Served-By"); s != "" {
		return s
	}
	if strings.Contains(h.Get("Via"), "Caddy") || h.Get("Server") == "Caddy" {
		return "caddy"
	}
	return "?"
}

var tlsConfig = &tls.Config{ServerName: env("HTTPS_HOST"), InsecureSkipVerify: true}

type target struct{ proto, family, addr string }

func env(name string) string { return os.Getenv(name) }

func (t target) host() string {
	if t.proto == "h1" {
		return env("HTTP_HOST")
	}
	return env("HTTPS_HOST")
}

func (t target) dial() (net.Conn, error) {
	c, err := (&net.Dialer{Timeout: 5 * time.Second}).Dial("tcp", t.addr)
	if err != nil {
		return nil, fmt.Errorf("connect: %w", err)
	}
	c.SetDeadline(time.Now().Add(10 * time.Second))
	if t.proto == "h1" {
		return c, nil
	}
	tc := tls.Client(c, tlsConfig)
	if err := tc.Handshake(); err != nil {
		c.Close()
		return nil, fmt.Errorf("handshake: %w", err)
	}
	return tc, nil
}

func check(r *http.Response, err error) (string, bool, error) {
	if err != nil {
		return "", false, err
	}
	n, err := io.Copy(io.Discard, r.Body)
	r.Body.Close()
	if err == nil && r.StatusCode != 200 {
		err = fmt.Errorf("status %d, %d bytes, from %s", r.StatusCode, n, by(r.Header))
	}
	return by(r.Header), r.Close, err
}

func (t target) h2() *http.Transport {
	return &http.Transport{ForceAttemptHTTP2: true, TLSClientConfig: tlsConfig.Clone(), DisableCompression: true,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", t.addr)
		}}
}

// A POST, which no client library sends twice by itself.
func h2post(c *http.Client) (*http.Response, error) {
	req, _ := http.NewRequest("GET", "https://"+env("HTTPS_HOST")+"/", nil)
	return c.Do(req)
}

func once(t target, all *tally) {
	at := time.Now()
	what := "new " + t.proto + " " + t.family
	if t.proto == "h2" {
		tr := t.h2()
		who, _, err := check(h2post(&http.Client{Transport: tr, Timeout: 10 * time.Second}))
		tr.CloseIdleConnections()
		all.add(what, who, time.Since(at), err)
		return
	}
	c, err := t.dial()
	if err != nil {
		all.add(what, "", time.Since(at), err)
		return
	}
	defer c.Close()
	io.WriteString(c, "GET / HTTP/1.1\r\nHost: "+t.host()+"\r\nConnection: close\r\n\r\n")
	who, _, err := check(http.ReadResponse(bufio.NewReader(c), nil))
	all.add(what, who, time.Since(at), err)
}

func kept(t target, all *tally, until time.Time) {
	what := "kept " + t.proto + " " + t.family
	tick := time.NewTicker(100 * time.Millisecond)
	if t.proto == "h2" {
		client := &http.Client{Transport: t.h2(), Timeout: 10 * time.Second}
		for time.Now().Before(until) {
			at := time.Now()
			who, _, err := check(h2post(client))
			all.add(what, who, time.Since(at), err)
			<-tick.C
		}
		return
	}
	var c net.Conn
	var r *bufio.Reader
	for time.Now().Before(until) {
		<-tick.C
		at := time.Now()
		var err error
		if c != nil { // did the server end it since the last answer?
			c.SetReadDeadline(time.Now().Add(20 * time.Microsecond))
			if _, err := r.Peek(1); err != nil && !errors.Is(err, os.ErrDeadlineExceeded) {
				if errors.Is(err, io.EOF) {
					all.add("kept: ended between two requests", t.proto, 0, nil)
				} else {
					all.add("kept: reset between two requests", t.proto, 0, nil)
				}
				c.Close()
				c = nil
			}
		}
		if c == nil {
			if c, err = t.dial(); err != nil {
				all.add(what, "", time.Since(at), err)
				c = nil
				continue
			}
			r = bufio.NewReader(c)
		}
		c.SetDeadline(time.Now().Add(10 * time.Second))
		io.WriteString(c, "GET / HTTP/1.1\r\nHost: "+t.host()+"\r\n\r\n")
		who, last, err := check(http.ReadResponse(r, nil))
		all.add(what, who, time.Since(at), err)
		if err != nil || last {
			if err == nil {
				all.add("kept: the answer said `Connection: close`", t.proto, 0, nil)
			}
			c.Close()
			c = nil
		}
	}
}

func socket(t target, all *tally, until time.Time) {
	for time.Now().Before(until) {
		c, err := t.dial()
		if err != nil {
			all.add("websocket", "", 0, err)
			time.Sleep(time.Second)
			continue
		}
		began := time.Now()
		io.WriteString(c, "GET / HTTP/1.1\r\nHost: load.test\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
		r := bufio.NewReader(c)
		resp, err := http.ReadResponse(r, nil)
		if err != nil || resp.StatusCode != 101 {
			all.add("websocket", "", 0, fmt.Errorf("upgrade: %v %v", err, resp))
			c.Close()
			continue
		}
		who := by(resp.Header)
		var word [8]byte
		for n := uint64(0); time.Now().Before(until); n++ {
			c.SetDeadline(time.Now().Add(5 * time.Second))
			binary.BigEndian.PutUint64(word[:], n)
			_, err = c.Write(word[:])
			if err == nil {
				_, err = io.ReadFull(r, word[:])
			}
			if err != nil {
				all.add("websocket", "", 0, fmt.Errorf("cut by %s after %.1f s: %v", who, time.Since(began).Seconds(), err))
				break
			}
			all.add("websocket", who, 0, nil)
			time.Sleep(200 * time.Millisecond)
		}
		c.Close()
	}
}

func load() {
	seconds, _ := strconv.Atoi(os.Args[2])
	rate, _ := strconv.Atoi(os.Args[3])
	keep, _ := strconv.Atoi(os.Args[4])
	p80, p443 := "80", "443"
	var targets []target
	for i, host := range os.Args[5:7] {
		family := []string{"v4", "v6"}[i]
		targets = append(targets, target{"h1", family, net.JoinHostPort(host, p80)},
			target{"tls1", family, net.JoinHostPort(host, p443)}, target{"h2", family, net.JoinHostPort(host, p443)})
	}
	all := &tally{began: time.Now(), results: map[string]int{}, seconds: map[int]map[string]int{}, slowest: map[string]time.Duration{}}
	fmt.Printf("began %s\n", all.began.Format("15:04:05.000"))
	until := all.began.Add(time.Duration(seconds) * time.Second)
	var wg sync.WaitGroup
	run := func(f func()) { wg.Add(1); go func() { defer wg.Done(); f() }() }
	for i := 0; i < keep; i++ {
		run(func() { time.Sleep(time.Duration(i) * time.Millisecond); kept(targets[i%6], all, until) })
	}
	for i := 0; i < 20 && keep > 0 && os.Getenv("SOCKETS") != ""; i++ {
		run(func() { socket([]target{targets[0], targets[1], targets[3], targets[4]}[i%4], all, until) })
	}
	// On time even when the server is slow: the load does not wait for the answers.
	for i := 0; ; i++ {
		at := all.began.Add(time.Duration(i) * time.Second / time.Duration(rate))
		if at.After(until) {
			break
		}
		time.Sleep(time.Until(at))
		run(func() { once(targets[i%6], all) })
	}
	wg.Wait()
	var keys []string
	for k := range all.results {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		what, _, _ := strings.Cut(k, "|")
		fmt.Printf("%-60s %7d   slowest %v\n", strings.Replace(k, "|", "  ", 1), all.results[k], all.slowest[what].Round(time.Millisecond))
	}
	for s := 0; s <= seconds+10; s++ {
		if m := all.seconds[s]; m != nil {
			fmt.Printf("second %2d %v\n", s, m)
		}
	}
	for _, e := range all.errors {
		fmt.Println("error", e)
	}
}

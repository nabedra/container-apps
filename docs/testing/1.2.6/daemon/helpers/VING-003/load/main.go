// The load of VING-003: for every ingress machine and domain, POSTs on new connections (half HTTP/1.1,
// half HTTP/2) and on kept ones (HTTP/1.1 on two connections, HTTP/2 on one). Nothing is sent twice, but
// what net/http itself repeats after a GOAWAY that says a request was never processed (READINGS, VING-002).
//
//	load -machines m1=IP,m2=IP -domains a.test,... -roots label=pem,... -out events.jsonl [-new 100] [-kept 10]
//	     [-skip m1/b.test,...]
//
// A request on a kept connection carries X-Check-Id, "machine.domain.kind.number", which the pod logs.
// The line of a failed one also says whether the connection had already served an answer of Caddy
// (`caddy`) and whether a byte of an answer to this request arrived (`nobyte` when none did).
// It runs until SIGTERM. Every line of the output is one JSON object with `t` (Unix seconds).
package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"os/signal"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	timeout   = 10 * time.Second // of a whole request: far above what a pod takes
	keptDelay = 120              // ms a pod holds a request on a kept connection, so most of the time one is open
)

var (
	roots   *x509.CertPool
	labels  = map[[32]byte]string{}
	outMu   sync.Mutex
	outFile *bufio.Writer
	pending sync.WaitGroup
)

func now() float64 { return float64(time.Now().UnixMicro()) / 1e6 }

func emit(m map[string]any) {
	if _, ok := m["t"]; !ok {
		m["t"] = now()
	}
	line, err := json.Marshal(m)
	if err != nil {
		return
	}
	outMu.Lock()
	outFile.Write(append(line, '\n'))
	outMu.Unlock()
}

// lost is what a failed request on a kept connection says about itself.
type lost struct {
	id            string
	caddy, nobyte bool
}

// key is one stream of load: a machine, a domain and a way of connecting.
type key struct {
	machine, ip, domain, kind string
	sent, ok, fail            atomic.Int64
	mu                        sync.Mutex
	secs                      map[int64][2]int
	seen                      map[string]*sight
	logged                    int
}

// sight is one thing answers showed: certificate serial, the root that signed it, who answered.
type sight struct {
	serial, root, by, proto string
	notAfter                int64
	first, last             float64
	n                       int
}

func (k *key) result(start float64, err error, kept *lost) {
	sec := int64(start)
	k.mu.Lock()
	defer k.mu.Unlock()
	c := k.secs[sec]
	if err == nil {
		k.ok.Add(1)
		c[0]++
	} else {
		k.fail.Add(1)
		c[1]++
		if k.logged++; k.logged <= 2000 {
			line := map[string]any{"k": "fail", "t": start, "m": k.machine, "d": k.domain, "c": k.kind, "err": err.Error(), "ms": int((now() - start) * 1000)}
			if kept != nil {
				line["id"], line["caddy"], line["nobyte"] = kept.id, kept.caddy, kept.nobyte
			}
			emit(line)
		}
	}
	k.secs[sec] = c
}

func (k *key) line(kind string, s *sight) map[string]any {
	return map[string]any{"k": kind, "m": k.machine, "d": k.domain, "c": k.kind, "serial": s.serial, "root": s.root,
		"by": s.by, "proto": s.proto, "not_after": s.notAfter, "first": s.first, "last": s.last, "n": s.n}
}

// saw notes what an answer showed, and gives who sent it.
func (k *key) saw(state *tls.ConnectionState, resp *http.Response) string {
	if state == nil || len(state.PeerCertificates) == 0 {
		return ""
	}
	leaf := state.PeerCertificates[0]
	root := "unverified"
	for _, chain := range state.VerifiedChains {
		if l, ok := labels[sha256.Sum256(chain[len(chain)-1].Raw)]; ok {
			root = l
		}
	}
	by := "other"
	if strings.Contains(resp.Header.Get("Via"), "Caddy") || strings.Contains(resp.Header.Get("Server"), "Caddy") {
		by = "caddy"
	}
	serial := leaf.SerialNumber.Text(16)
	id := serial + root + by + resp.Proto
	t := now()
	k.mu.Lock()
	defer k.mu.Unlock()
	if have := k.seen[id]; have != nil {
		have.last, have.n = t, have.n+1
		return by
	}
	s := &sight{serial: serial, root: root, by: by, proto: resp.Proto, notAfter: leaf.NotAfter.Unix(), first: t, last: t, n: 1}
	k.seen[id] = s
	emit(k.line("sight", s))
	return by
}

func transport(k *key, h2 bool) *http.Transport {
	p := new(http.Protocols)
	p.SetHTTP1(!h2)
	p.SetHTTP2(h2)
	d := &net.Dialer{Timeout: timeout}
	return &http.Transport{
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return d.DialContext(ctx, network, net.JoinHostPort(k.ip, "443"))
		},
		TLSClientConfig: &tls.Config{ServerName: k.domain, RootCAs: roots},
		Protocols:       p,
	}
}

func post(k *key, client *http.Client, path, id string, trace *httptrace.ClientTrace) (by string, err error) {
	ctx := context.Background()
	if trace != nil {
		ctx = httptrace.WithClientTrace(ctx, trace)
	}
	req, err := http.NewRequestWithContext(ctx, "POST", "https://"+k.domain+path, strings.NewReader("ping"))
	if err != nil {
		return "", err
	}
	if id != "" {
		req.Header.Set("X-Check-Id", id)
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	n, err := io.Copy(io.Discard, resp.Body)
	if err != nil {
		return "", err
	}
	by = k.saw(resp.TLS, resp)
	if resp.StatusCode != 200 || n != 1024 {
		return by, fmt.Errorf("status %d, %d bytes", resp.StatusCode, n)
	}
	return by, nil
}

func (k *key) id(n int64) string {
	return fmt.Sprintf("%s.%s.%s.%d", k.machine, strings.TrimSuffix(k.domain, ".nca.test"), k.kind, n)
}

func every(ctx context.Context, rate float64, do func(n int, start float64)) {
	zero := time.Now()
	for n := 0; ; n++ {
		due := zero.Add(time.Duration(float64(n) / rate * float64(time.Second)))
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Until(due)):
		}
		pending.Add(1)
		go func(n int) { defer pending.Done(); do(n, now()) }(n)
	}
}

// fresh sends every request on a connection of its own.
func fresh(ctx context.Context, k *key, rate float64) {
	var clients [2]*http.Client
	for i := range clients {
		t := transport(k, i == 1)
		t.DisableKeepAlives = true
		clients[i] = &http.Client{Transport: t, Timeout: timeout}
	}
	every(ctx, rate, func(n int, start float64) {
		k.sent.Add(1)
		var reused atomic.Bool
		_, err := post(k, clients[n%2], "/", "", &httptrace.ClientTrace{GotConn: func(i httptrace.GotConnInfo) { reused.Store(i.Reused) }})
		if reused.Load() {
			emit(map[string]any{"k": "reused", "m": k.machine, "d": k.domain})
		}
		k.result(start, err, nil)
	})
}

func (k *key) connEnded(why string) {
	emit(map[string]any{"k": "conn", "m": k.machine, "d": k.domain, "c": k.kind, "why": why})
}

// kept2 sends its requests over one HTTP/2 connection, and over another when the server ends that one.
func kept2(ctx context.Context, k *key, rate float64) {
	t := transport(k, true)
	t.MaxConnsPerHost = 1
	client := &http.Client{Transport: t, Timeout: timeout}
	var mu sync.Mutex
	var current net.Conn
	var answered sync.Map // connection -> who sent its last answer
	every(ctx, rate, func(_ int, start float64) {
		id := k.id(k.sent.Add(1))
		var conn atomic.Value // the connection this request was given last
		var first atomic.Bool // a byte of its answer arrived
		by, err := post(k, client, fmt.Sprintf("/?delay=%d", keptDelay), id, &httptrace.ClientTrace{
			GotConn: func(i httptrace.GotConnInfo) {
				first.Store(false)
				conn.Store(i.Conn)
				mu.Lock()
				defer mu.Unlock()
				if current != i.Conn {
					if current != nil {
						k.connEnded("another connection")
					}
					current = i.Conn
				}
			},
			GotFirstResponseByte: func() { first.Store(true) },
		})
		about := &lost{id: id, nobyte: !first.Load()}
		if c := conn.Load(); c != nil {
			if err == nil {
				answered.Store(c, by)
			} else if last, ok := answered.Load(c); ok {
				about.caddy = last == "caddy"
			}
		}
		k.result(start, err, about)
	})
}

// h1 is one kept HTTP/1.1 connection. A reader of its own tells apart a connection that the server ended
// with no request on it (allowed) from one it ended while a request was open (cut).
type h1 struct {
	conn       *tls.Conn
	mu         sync.Mutex
	open, dead bool // a request is on the connection; the connection has ended
	answers    chan h1Answer
	last       string // who sent the last answer; only the sender uses it
}

type h1Answer struct {
	resp   *http.Response
	n      int64
	err    error
	nobyte bool // not one byte of an answer arrived
}

func dialH1(k *key) (*h1, error) {
	d := &tls.Dialer{NetDialer: &net.Dialer{}, Config: &tls.Config{ServerName: k.domain, RootCAs: roots, NextProtos: []string{"http/1.1"}}}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	c, err := d.DialContext(ctx, "tcp", net.JoinHostPort(k.ip, "443"))
	if err != nil {
		return nil, err
	}
	h := &h1{conn: c.(*tls.Conn), answers: make(chan h1Answer, 1)}
	go h.read(k)
	return h, nil
}

func (h *h1) read(k *key) {
	br := bufio.NewReader(h.conn)
	for {
		_, err := br.Peek(1)
		h.mu.Lock()
		open := h.open
		if err != nil || !open {
			h.dead = true
		}
		h.mu.Unlock()
		if !open {
			why := "closed with no request open"
			if err != nil && !errors.Is(err, io.EOF) {
				why += ": " + err.Error()
			}
			k.connEnded(why)
			h.conn.Close()
			return
		}
		a := h1Answer{err: err, nobyte: err != nil}
		if a.err == nil {
			a.resp, a.err = http.ReadResponse(br, &http.Request{Method: "POST"})
		}
		if a.err == nil {
			a.n, a.err = io.Copy(io.Discard, a.resp.Body)
		}
		h.mu.Lock()
		h.open = false
		last := a.err != nil || a.resp.Close
		if last {
			h.dead = true
		}
		h.mu.Unlock()
		h.answers <- a
		if last {
			if a.err == nil {
				k.connEnded("Connection: close with an answer")
			}
			h.conn.Close()
			return
		}
	}
}

// send gives false when the server had ended the connection before the request could be written.
func (h *h1) send(k *key, path string, about *lost) (bool, error) {
	h.mu.Lock()
	if h.dead {
		h.mu.Unlock()
		return false, nil
	}
	h.open = true
	// The deadline also ends the reader's wait for an answer that never comes.
	h.conn.SetDeadline(time.Now().Add(timeout))
	h.mu.Unlock()
	about.caddy = h.last == "caddy"
	_, err := fmt.Fprintf(h.conn, "POST %s HTTP/1.1\r\nHost: %s\r\nX-Check-Id: %s\r\nContent-Length: 4\r\n\r\nping", path, k.domain, about.id)
	if err != nil {
		about.nobyte = true
		h.conn.Close()
		return true, fmt.Errorf("cut: write: %w", err)
	}
	a := <-h.answers
	h.mu.Lock()
	h.conn.SetDeadline(time.Time{})
	h.mu.Unlock()
	if a.err != nil {
		about.nobyte = a.nobyte
		return true, fmt.Errorf("cut: the connection ended with the request open: %w", a.err)
	}
	state := h.conn.ConnectionState()
	h.last = k.saw(&state, a.resp)
	if a.resp.StatusCode != 200 || a.n != 1024 {
		return true, fmt.Errorf("status %d, %d bytes", a.resp.StatusCode, a.n)
	}
	return true, nil
}

func kept1(ctx context.Context, k *key, rate float64) {
	const conns = 2
	for i := range conns {
		pending.Add(1)
		go func() {
			defer pending.Done()
			time.Sleep(time.Duration(float64(i) / rate * float64(time.Second)))
			tick := time.NewTicker(time.Duration(conns / rate * float64(time.Second)))
			defer tick.Stop()
			var h *h1
			for {
				select {
				case <-ctx.Done():
					return
				case <-tick.C:
				}
				about := &lost{id: k.id(k.sent.Add(1))}
				start := now()
				var err error
				for {
					if h == nil {
						if h, err = dialH1(k); err != nil {
							err = fmt.Errorf("connect: %w", err)
							break
						}
					}
					var sent bool
					if sent, err = h.send(k, fmt.Sprintf("/?delay=%d", keptDelay), about); sent {
						break
					}
					h = nil // ended between two requests: another connection for this one, which was never written
				}
				if err != nil {
					h = nil
				}
				k.result(start, err, about)
			}
		}()
	}
}

func main() {
	machines := flag.String("machines", "", "name=ip,...")
	domains := flag.String("domains", "", "d,...")
	rootList := flag.String("roots", "", "label=pem,...")
	out := flag.String("out", "events.jsonl", "")
	skip := flag.String("skip", "", "machine/domain,... that get no load")
	newRate := flag.Float64("new", 100, "requests a second on new connections, per machine and domain")
	keptRate := flag.Float64("kept", 10, "requests a second on kept connections, per machine, domain and protocol")
	flag.Parse()

	roots = x509.NewCertPool()
	for _, entry := range strings.Split(*rootList, ",") {
		label, path, _ := strings.Cut(entry, "=")
		data, err := os.ReadFile(path)
		if err != nil {
			panic(err)
		}
		for block, rest := pem.Decode(data); block != nil; block, rest = pem.Decode(rest) {
			cert, err := x509.ParseCertificate(block.Bytes)
			if err != nil {
				panic(err)
			}
			roots.AddCert(cert)
			labels[sha256.Sum256(cert.Raw)] = label
		}
	}
	f, err := os.Create(*out)
	if err != nil {
		panic(err)
	}
	outFile = bufio.NewWriterSize(f, 1<<16)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	var keys []*key
	var streams []string
	skipped := strings.Split(*skip, ",")
	for _, m := range strings.Split(*machines, ",") {
		name, ip, _ := strings.Cut(m, "=")
		for _, d := range strings.Split(*domains, ",") {
			if slices.Contains(skipped, name+"/"+d) {
				continue
			}
			for _, kind := range []string{"new", "kept1", "kept2"} {
				streams = append(streams, name+" "+d+" "+kind)
				keys = append(keys, &key{machine: name, ip: ip, domain: d, kind: kind, secs: map[int64][2]int{}, seen: map[string]*sight{}})
			}
		}
	}
	emit(map[string]any{"k": "start", "new": *newRate, "kept": *keptRate, "streams": streams})
	for _, k := range keys {
		switch k.kind {
		case "new":
			go fresh(ctx, k, *newRate)
		case "kept1":
			kept1(ctx, k, *keptRate)
		case "kept2":
			go kept2(ctx, k, *keptRate)
		}
	}
	// One line a second for each stream, once every request that started in it has ended.
	flush := func(before int64) {
		for _, k := range keys {
			k.mu.Lock()
			for sec, c := range k.secs {
				if sec < before {
					emit(map[string]any{"k": "sec", "t": sec, "m": k.machine, "d": k.domain, "c": k.kind, "ok": c[0], "fail": c[1]})
					delete(k.secs, sec)
				}
			}
			k.mu.Unlock()
		}
		outMu.Lock()
		outFile.Flush()
		outMu.Unlock()
	}
	tick := time.NewTicker(time.Second)
	for running := true; running; {
		select {
		case <-ctx.Done():
			running = false
		case <-tick.C:
			flush(int64(now()) - int64(timeout/time.Second) - 2)
		}
	}
	done := make(chan struct{})
	go func() { pending.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(3 * timeout):
		emit(map[string]any{"k": "stuck"})
	}
	flush(1 << 62)
	for _, k := range keys {
		k.mu.Lock()
		for _, s := range k.seen {
			emit(k.line("total_sight", s))
		}
		emit(map[string]any{"k": "total", "m": k.machine, "d": k.domain, "c": k.kind, "sent": k.sent.Load(), "ok": k.ok.Load(), "fail": k.fail.Load()})
		k.mu.Unlock()
	}
	emit(map[string]any{"k": "stop"})
	outMu.Lock()
	outFile.Flush()
	outMu.Unlock()
}

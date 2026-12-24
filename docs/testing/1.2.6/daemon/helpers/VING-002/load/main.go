// The load client and the pod of VING-002.
//
//	tool pod                  the app: answers on :8080, echoes on /ws, finishes its requests on SIGTERM
//	tool load [flags]         steady load until SIGTERM; one JSON line per failure and one per second
//
// The load uses its own HTTP/1.1 and HTTP/2 connections, not a library's pool, so that nothing is ever
// sent twice without being written down. Every request is a POST: nobody may repeat one on its own.
package main

import (
	"bufio"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

func main() {
	switch os.Args[1] {
	case "pod":
		pod()
	case "load":
		load(os.Args[2:])
	default:
		os.Exit(2)
	}
}

const (
	requestLimit = 10 * time.Second
	bodyText     = "0123456789abcdef"
)

var (
	address  string // the ingress machine
	roots    *x509.CertPool
	clear1   string // host of the plain HTTP route
	secure   string // host of the HTTPS route
	wsClear  string
	wsSecure string
	nextID   atomic.Int64
	stopping atomic.Bool
)

// ───── what is written down ─────

type event map[string]any

var out struct {
	sync.Mutex
	w *bufio.Writer
}

func emit(e event) {
	if _, ok := e["t"]; !ok {
		e["t"] = time.Now().UnixMilli()
	}
	line, _ := json.Marshal(e)
	out.Lock()
	out.w.Write(line)
	out.w.WriteByte('\n')
	out.Unlock()
}

var tally struct {
	sync.Mutex
	n      map[string]int64 // since the last tick
	maxNew float64          // slowest answered request on a new connection, ms
	stamps map[string]bool
}

func count(key string) {
	tally.Lock()
	tally.n[key]++
	tally.Unlock()
}

// ───── one request ─────

// outcome of one try. cause is empty for a good answer.
type outcome struct {
	cause     string // refused, dial, tls, reset, eof, timeout, status, body, crossed, refused-by-goaway, ...
	detail    string
	status    int
	notSent   bool // the connection was found closed before a byte of the request was written
	connected time.Time
}

func causeOf(err error) string {
	var ne net.Error
	switch {
	case errors.Is(err, syscall.ECONNREFUSED):
		return "refused"
	case errors.Is(err, syscall.ECONNRESET), errors.Is(err, syscall.EPIPE):
		return "reset"
	case errors.Is(err, io.EOF), errors.Is(err, io.ErrUnexpectedEOF):
		return "eof"
	case errors.As(err, &ne) && ne.Timeout():
		return "timeout"
	}
	return "error"
}

func dial(proto, host string) (net.Conn, outcome) {
	port, alpn := "80", ""
	switch proto {
	case "h1s", "wss":
		port, alpn = "443", "http/1.1"
	case "h2":
		port, alpn = "443", "h2"
	}
	d := net.Dialer{Timeout: requestLimit}
	raw, err := d.Dial("tcp", net.JoinHostPort(address, port))
	if err != nil {
		c := causeOf(err)
		if c == "error" {
			c = "dial"
		}
		return nil, outcome{cause: c, detail: "dial: " + err.Error()}
	}
	at := time.Now()
	if alpn == "" {
		return raw, outcome{connected: at}
	}
	conn := tls.Client(raw, &tls.Config{ServerName: host, RootCAs: roots, NextProtos: []string{alpn}})
	conn.SetDeadline(time.Now().Add(requestLimit))
	if err := conn.Handshake(); err != nil {
		raw.Close()
		return nil, outcome{cause: "tls-" + causeOf(err), detail: "handshake: " + err.Error(), connected: at}
	}
	conn.SetDeadline(time.Time{})
	if alpn == "h2" && conn.ConnectionState().NegotiatedProtocol != "h2" {
		conn.Close()
		return nil, outcome{cause: "tls-alpn", detail: "no h2", connected: at}
	}
	return conn, outcome{connected: at}
}

// check reads "ok STAMP ID" against what was sent.
func check(status int, body []byte, id int64) outcome {
	if status != 200 {
		return outcome{cause: "status", status: status, detail: strings.TrimSpace(string(body[:min(len(body), 120)]))}
	}
	f := strings.Fields(string(body))
	if len(f) != 3 || f[0] != "ok" || f[2] != fmt.Sprint(id) {
		return outcome{cause: "body", status: status, detail: fmt.Sprintf("%q", body[:min(len(body), 80)])}
	}
	tally.Lock()
	tally.stamps[f[1]] = true
	tally.Unlock()
	return outcome{status: status}
}

// client is one kept or one-shot connection of a protocol.
type client interface {
	do(id int64, path string) outcome
	used() int  // requests already answered on it
	dead() bool // closed, or told that it will be
	close()
}

func connect(proto, host string, kept bool) (client, outcome) {
	conn, o := dial(proto, host)
	if conn == nil {
		return nil, o
	}
	if proto == "h2" {
		c, err := newH2(conn, host, kept)
		if err != nil {
			conn.Close()
			return nil, outcome{cause: causeOf(err), detail: "preface: " + err.Error(), connected: o.connected}
		}
		return c, o
	}
	return newH1(conn, host, kept), o
}

// ───── HTTP/1.1 ─────

type h1 struct {
	conn   net.Conn
	host   string
	kept   bool
	br     *bufio.Reader
	mu     sync.Mutex
	wait   chan h1answer // the request that is out, if any
	req    *http.Request
	gone   bool
	served int
}

type h1answer struct {
	status int
	body   []byte
	err    error
	begun  bool // a byte of the answer had arrived
}

func newH1(conn net.Conn, host string, kept bool) *h1 {
	c := &h1{conn: conn, host: host, kept: kept, br: bufio.NewReader(conn)}
	go c.read()
	return c
}

// read is the only reader: it sees a close the moment it arrives, also while nothing is asked.
func (c *h1) read() {
	for {
		_, err := c.br.Peek(1)
		c.mu.Lock()
		wait, req := c.wait, c.req
		if err != nil || wait == nil {
			c.gone = true
			mine := stopping.Load()
			c.mu.Unlock()
			if wait != nil {
				wait <- h1answer{err: err}
			} else if c.kept && !mine && c.conn != nil && !closedByUs(err) {
				emit(event{"k": "cut", "proto": c.proto(), "why": "closed between two requests without notice", "detail": fmt.Sprint(err), "served": c.served})
			}
			c.conn.Close()
			return
		}
		c.mu.Unlock()
		resp, err := http.ReadResponse(c.br, req)
		var a h1answer
		if err != nil {
			a = h1answer{err: err, begun: true}
		} else {
			body, err := io.ReadAll(resp.Body)
			a = h1answer{status: resp.StatusCode, body: body, err: err, begun: true}
		}
		c.mu.Lock()
		c.wait, c.req = nil, nil
		last := a.err != nil || resp.Close
		if last {
			c.gone = true
		}
		c.mu.Unlock()
		wait <- a
		if last {
			if a.err == nil && c.kept {
				count("notice_close")
			}
			c.conn.Close()
			return
		}
	}
}

func closedByUs(err error) bool { return errors.Is(err, net.ErrClosed) }

func (c *h1) proto() string {
	if _, ok := c.conn.(*tls.Conn); ok {
		return "h1s"
	}
	return "h1"
}

func (c *h1) used() int  { c.mu.Lock(); defer c.mu.Unlock(); return c.served }
func (c *h1) dead() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.gone }
func (c *h1) close() {
	c.mu.Lock()
	c.gone = true
	c.mu.Unlock()
	c.conn.Close()
}

func (c *h1) do(id int64, path string) outcome {
	wait := make(chan h1answer, 1)
	req, _ := http.NewRequest("POST", "http://"+c.host+path, nil)
	c.mu.Lock()
	if c.gone {
		c.mu.Unlock()
		return outcome{notSent: true, cause: "eof", detail: "closed before the request was written"}
	}
	c.wait, c.req = wait, req
	reused := c.served > 0
	c.mu.Unlock()
	msg := fmt.Sprintf("POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n\r\n%s", path, c.host, len(bodyText), bodyText)
	c.conn.SetWriteDeadline(time.Now().Add(requestLimit))
	_, werr := io.WriteString(c.conn, msg)
	timer := time.NewTimer(requestLimit)
	defer timer.Stop()
	select {
	case a := <-wait:
		if a.err != nil {
			o := outcome{cause: causeOf(a.err), detail: a.err.Error()}
			// Sent into a connection that had served before and ended without a byte of an answer.
			if reused && !a.begun && (o.cause == "eof" || o.cause == "reset" || o.cause == "error") {
				o.cause = "crossed"
			}
			return o
		}
		c.mu.Lock()
		c.served++
		c.mu.Unlock()
		return check(a.status, a.body, id)
	case <-timer.C:
		c.close()
		d := "no answer"
		if werr != nil {
			d = "write: " + werr.Error()
		}
		return outcome{cause: "timeout", detail: d}
	}
}

// ───── the request loop ─────

func record(kind, proto, conn string, id int64, start time.Time, o outcome, served int) {
	e := event{"k": kind, "proto": proto, "conn": conn, "id": id, "t": start.UnixMilli(), "ms": time.Since(start).Milliseconds(),
		"cause": o.cause, "detail": o.detail, "served": served}
	if o.status != 0 {
		e["status"] = o.status
	}
	if !o.connected.IsZero() {
		e["connected"] = o.connected.UnixMilli()
	}
	emit(e)
}

// once sends one request, on kept if that is still open, and returns the connection to keep.
// A request that the server's GOAWAY says it never processed is sent once more (RFC 9113, and
// READINGS.md); it has failed only if the second try fails. Nothing else is ever sent twice.
func once(proto, host, kind string, have client, path string) client {
	id := nextID.Add(1)
	start := time.Now()
	path = fmt.Sprintf("%s?id=%d", path, id)
	c := have
	var o outcome
	served := 0
	for try := 1; ; try++ {
		if c != nil && c.dead() {
			c.close()
			c = nil
		}
		if c == nil {
			if c, o = connect(proto, host, kind == "kept"); c == nil {
				break
			}
		}
		connected := o.connected
		served = c.used()
		o = c.do(id, path)
		if o.connected.IsZero() {
			o.connected = connected
		}
		if o.notSent && try < 3 { // never left this client: not a resend
			c.close()
			c = nil
			continue
		}
		if o.cause == "refused-by-goaway" && try == 1 {
			record("resent", proto, kind, id, start, o, served)
			c.close()
			c = nil
			count("resent")
			continue
		}
		break
	}
	count("sent_" + proto + "_" + kind)
	ms := float64(time.Since(start).Microseconds()) / 1000
	if o.cause == "" {
		count("ok_" + proto + "_" + kind)
		if kind == "new" {
			tally.Lock()
			tally.maxNew = max(tally.maxNew, ms)
			tally.Unlock()
		}
		if ms > 1000 {
			record("slow", proto, kind, id, start, o, served)
		}
	} else {
		count("fail")
		record("fail", proto, kind, id, start, o, served)
		if c != nil {
			c.close()
			c = nil
		}
	}
	if kind == "new" && c != nil {
		c.close()
		c = nil
	}
	return c
}

func host(proto string) string {
	if proto == "h1" {
		return clear1
	}
	return secure
}

var protos = []string{"h1", "h1s", "h2"}

func load(args []string) {
	f := flag.NewFlagSet("load", flag.ExitOnError)
	f.StringVar(&address, "address", "", "the ingress machine")
	ca := f.String("ca", "", "root certificate of the uploaded certificates")
	f.StringVar(&clear1, "clear", "plain.test", "")
	f.StringVar(&secure, "tls", "app.test", "")
	f.StringVar(&wsClear, "wsclear", "wsplain.test", "")
	f.StringVar(&wsSecure, "wstls", "ws.test", "")
	newRate := f.Int("newrate", 500, "requests a second, each on its own connection")
	keptRate := f.Int("keptrate", 500, "requests a second on kept connections")
	kept := f.Int("kept", 150, "kept connections")
	sockets := f.Int("ws", 20, "WebSockets")
	outPath := f.String("out", "load.jsonl", "")
	stopFile := f.String("stop", "", "stop when this file exists")
	f.Parse(args)

	pem, err := os.ReadFile(*ca)
	die(err)
	roots = x509.NewCertPool()
	if !roots.AppendCertsFromPEM(pem) {
		die(errors.New("no root in " + *ca))
	}
	file, err := os.Create(*outPath)
	die(err)
	out.w = bufio.NewWriterSize(file, 1<<16)
	tally.n = map[string]int64{}
	tally.stamps = map[string]bool{}
	ctx := make(chan struct{})
	var all sync.WaitGroup
	var keptOpen atomic.Int64

	for i := 0; i < *kept; i++ {
		all.Add(1)
		go func(i int) {
			defer all.Done()
			proto := protos[i%3]
			every := time.Duration(float64(time.Second) * float64(*kept) / float64(*keptRate))
			time.Sleep(every * time.Duration(i) / time.Duration(*kept))
			tick := time.NewTicker(every)
			defer tick.Stop()
			var c client
			was := false
			for n := 0; ; n++ {
				select {
				case <-ctx:
					if c != nil {
						c.close()
					}
					return
				case <-tick.C:
				}
				path := "/load"
				if (n+i)%10 == 0 {
					path = "/slow" // the pod takes 150 ms: something is always in flight
				}
				c = once(proto, host(proto), "kept", c, path)
				if is := c != nil; is != was {
					was = is
					if is {
						keptOpen.Add(1)
					} else {
						keptOpen.Add(-1)
					}
				}
			}
		}(i)
	}

	all.Add(1)
	go func() {
		defer all.Done()
		start := time.Now()
		var inflight sync.WaitGroup
		every := time.Second / time.Duration(*newRate)
		for n := 0; ; n++ {
			if d := time.Until(start.Add(every * time.Duration(n))); d > 0 {
				time.Sleep(d)
			}
			select {
			case <-ctx:
				inflight.Wait()
				return
			default:
			}
			proto := protos[n%3]
			path := "/load"
			if n%10 == 7 {
				path = "/slow"
			}
			inflight.Add(1)
			go func() {
				defer inflight.Done()
				once(proto, host(proto), "new", nil, path)
			}()
		}
	}()

	var wsUp atomic.Int64
	for i := 0; i < *sockets; i++ {
		all.Add(1)
		go func(i int) {
			defer all.Done()
			websocket(i, ctx, &wsUp)
		}(i)
	}

	done := make(chan os.Signal, 1)
	signal.Notify(done, syscall.SIGTERM, syscall.SIGINT)
	second := time.NewTicker(time.Second)
	for running := true; running; {
		select {
		case <-done:
			running = false
		case <-second.C:
			tally.Lock()
			n, maxNew := tally.n, tally.maxNew
			tally.n, tally.maxNew = map[string]int64{}, 0
			stamps := []string{}
			for s := range tally.stamps {
				stamps = append(stamps, s)
			}
			tally.stamps = map[string]bool{}
			tally.Unlock()
			emit(event{"k": "tick", "n": n, "max_new_ms": maxNew, "stamps": stamps, "kept_open": keptOpen.Load(), "ws_open": wsUp.Load()})
			out.Lock()
			out.w.Flush()
			out.Unlock()
			if *stopFile != "" {
				if _, err := os.Stat(*stopFile); err == nil {
					running = false
				}
			}
		}
	}
	stopping.Store(true)
	close(ctx)
	finished := make(chan struct{})
	go func() { all.Wait(); close(finished) }()
	select {
	case <-finished:
		emit(event{"k": "end"})
	case <-time.After(2 * requestLimit):
		emit(event{"k": "end", "unfinished": true})
	}
	out.Lock()
	out.w.Flush()
	out.Unlock()
}

func die(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

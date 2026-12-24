// The load generator of VING-004 for what wrk and h2load can't do. Standard library only.
//
//	rate   a fixed rate over kept connections, evenly spaced: no two connections send at the same time
//	shake  new TLS connections without resumption, one request on each
//	sweep  every domain once until all answer with their own certificate
//	until  the moment one domain is first served
//	spread a fixed rate over all domains, every fourth request on a new connection (READINGS)
//
// Every mode prints one line of JSON.
package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"runtime/debug"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

var (
	proto    = flag.String("proto", "h1", "h1 (clear), h1tls or h2")
	addr     = flag.String("addr", "127.0.0.1:443", "where the ingress listens")
	name     = flag.String("name", "tls.ving.test", "domain")
	conns    = flag.Int("conns", 64, "connections")
	rate     = flag.Int("rate", 2000, "requests a second")
	warm     = flag.Duration("warm", 10*time.Second, "not measured")
	dur      = flag.Duration("dur", 30*time.Second, "measured")
	domains  = flag.Int("domains", 10000, "d0 .. d<n-1>.<suffix>")
	suffix   = flag.String("suffix", "ving.test", "")
	extra    = flag.String("extra", "", "one more domain of spread")
	deadline = flag.Duration("deadline", 10*time.Minute, "of sweep and until")
)

const bodyLen = 1024

func say(v map[string]any) {
	b, _ := json.Marshal(v)
	fmt.Println(string(b))
}

func ms(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }

func quantile(v []time.Duration, q float64) float64 {
	if len(v) == 0 {
		return -1
	}
	sort.Slice(v, func(i, j int) bool { return v[i] < v[j] })
	i := int(float64(len(v)) * q)
	if i >= len(v) {
		i = len(v) - 1
	}
	return ms(v[i])
}

func tlsFor(domain string) *tls.Config {
	// No session cache: nothing is ever resumed.
	return &tls.Config{ServerName: domain, InsecureSkipVerify: true}
}

// One client that keeps exactly one connection to the ingress.
func client(kind, domain string, dialled *atomic.Int64) *http.Client {
	t := &http.Transport{
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			dialled.Add(1)
			return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, network, *addr)
		},
		MaxConnsPerHost: 1, MaxIdleConnsPerHost: 1, DisableCompression: true,
		TLSClientConfig: tlsFor(domain), ForceAttemptHTTP2: kind == "h2",
	}
	if kind == "h1tls" {
		t.TLSClientConfig.NextProtos = []string{"http/1.1"}
		t.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	}
	return &http.Client{Transport: t, Timeout: 10 * time.Second}
}

func get(c *http.Client, kind, domain string) (*tls.ConnectionState, error) {
	scheme := "https"
	if kind == "h1" {
		scheme = "http"
	}
	r, err := c.Get(scheme + "://" + domain + "/")
	if err != nil {
		return nil, err
	}
	defer r.Body.Close()
	n, err := io.Copy(io.Discard, r.Body)
	if err != nil {
		return r.TLS, err
	}
	if r.StatusCode != 200 || n != bodyLen {
		return r.TLS, fmt.Errorf("status %d, %d bytes", r.StatusCode, n)
	}
	want := 1
	if kind == "h2" {
		want = 2
	}
	if r.ProtoMajor != want {
		return r.TLS, fmt.Errorf("answered in %s", r.Proto)
	}
	return r.TLS, nil
}

type samples struct {
	sync.Mutex
	took, late, fresh []time.Duration
	failed, sent      int
	first             []string
}

func (s *samples) fail(err error) {
	s.Lock()
	s.failed++
	if len(s.first) < 5 {
		s.first = append(s.first, err.Error())
	}
	s.Unlock()
}

// One lane sends at first, first+every, first+2*every ... A request that had to wait for the one before
// it counts from when it was due, so a stall is not hidden. A timer that woke late does not count.
func lane(first time.Time, every time.Duration, end, counted time.Time, s *samples, send func(k int) (bool, error)) {
	free := time.Now()
	for k := 0; ; k++ {
		due := first.Add(time.Duration(k) * every)
		if !due.Before(end) {
			return
		}
		time.Sleep(time.Until(due))
		from := time.Now()
		if free.After(due) {
			from = due
		}
		late := time.Since(due)
		waited := free.After(due)
		fresh, err := send(k)
		free = time.Now()
		if err != nil {
			s.fail(err)
		}
		if due.Before(counted) {
			continue
		}
		s.Lock()
		s.sent++
		s.took = append(s.took, free.Sub(from))
		if fresh {
			s.fresh = append(s.fresh, free.Sub(from))
		}
		if !waited {
			s.late = append(s.late, late)
		}
		s.Unlock()
	}
}

func runRate() {
	var dialled atomic.Int64
	var s samples
	every := time.Duration(*conns) * time.Second / time.Duration(*rate)
	start := time.Now().Add(time.Second)
	counted := start.Add(*warm)
	end := counted.Add(*dur)
	var w sync.WaitGroup
	for i := 0; i < *conns; i++ {
		w.Add(1)
		c := client(*proto, *name, &dialled)
		go func(i int) {
			defer w.Done()
			if _, err := get(c, *proto, *name); err != nil { // opens the connection before the clock
				s.fail(err)
			}
			first := start.Add(time.Duration(i) * time.Second / time.Duration(*rate))
			lane(first, every, end, counted, &s, func(int) (bool, error) {
				_, err := get(c, *proto, *name)
				return false, err
			})
		}(i)
	}
	w.Wait()
	say(map[string]any{"rps": float64(s.sent) / dur.Seconds(), "requests": s.sent, "failed": s.failed, "p50_ms": quantile(s.took, .5),
		"p99_ms": quantile(s.took, .99), "p999_ms": quantile(s.took, .999), "generator_late_p99_ms": quantile(s.late, .99),
		"connections_opened": dialled.Load(), "errors": s.first})
}

func runShake() {
	var ok atomic.Int64
	var s samples
	counted := time.Now().Add(*warm)
	end := counted.Add(*dur)
	request := []byte("GET / HTTP/1.1\r\nHost: " + *name + "\r\nConnection: close\r\n\r\n")
	var w sync.WaitGroup
	for i := 0; i < *conns; i++ {
		w.Add(1)
		go func() {
			defer w.Done()
			config := tlsFor(*name)
			config.NextProtos = []string{"http/1.1"}
			for time.Now().Before(end) {
				err := func() error {
					raw, err := net.DialTimeout("tcp", *addr, 5*time.Second)
					if err != nil {
						return err
					}
					tcp := raw.(*net.TCPConn)
					defer tcp.Close()
					tcp.SetDeadline(time.Now().Add(10 * time.Second))
					c := tls.Client(tcp, config)
					if err := c.Handshake(); err != nil {
						return err
					}
					if c.ConnectionState().DidResume {
						return fmt.Errorf("resumed")
					}
					if _, err := c.Write(request); err != nil {
						return err
					}
					answer, err := io.ReadAll(c)
					if err != nil {
						return err
					}
					if !strings.HasPrefix(string(answer), "HTTP/1.1 200") || len(answer) < bodyLen {
						return fmt.Errorf("bad answer of %d bytes", len(answer))
					}
					tcp.SetLinger(0) // or the client runs out of ports
					return nil
				}()
				if time.Now().Before(counted) {
					continue
				}
				if err != nil {
					s.fail(err)
				} else if time.Now().Before(end) {
					ok.Add(1)
				}
			}
		}()
	}
	w.Wait()
	say(map[string]any{"new_tls_a_second": float64(ok.Load()) / dur.Seconds(), "failed": s.failed, "errors": s.first})
}

func domain(i int) string {
	if i == *domains {
		return *extra
	}
	return fmt.Sprintf("d%d.%s", i, *suffix)
}

func runSweep() {
	began := time.Now()
	var mu sync.Mutex
	serials := map[string]string{}
	wrong, done := 0, 0
	var next atomic.Int64
	var w sync.WaitGroup
	last := ""
	for i := 0; i < *conns; i++ {
		w.Add(1)
		go func() {
			defer w.Done()
			for {
				n := int(next.Add(1) - 1)
				if n >= *domains {
					return
				}
				d := domain(n)
				for time.Since(began) < *deadline {
					var dialled atomic.Int64
					c := client("h1tls", d, &dialled)
					state, err := get(c, "h1tls", d)
					c.CloseIdleConnections()
					if err == nil {
						leaf := state.PeerCertificates[0]
						mu.Lock()
						done++
						if leaf.VerifyHostname(d) != nil || len(leaf.DNSNames) != 1 {
							wrong++
						}
						serials[leaf.SerialNumber.String()] = d
						mu.Unlock()
						break
					}
					mu.Lock()
					last = err.Error()
					mu.Unlock()
					time.Sleep(time.Second)
				}
			}
		}()
	}
	w.Wait()
	say(map[string]any{"served": done, "of": *domains, "distinct_certificates": len(serials), "not_their_own": wrong,
		"seconds": time.Since(began).Seconds(), "last_error": last})
}

func runUntil() {
	began := time.Now()
	var tries int
	var last string
	for time.Since(began) < *deadline {
		var dialled atomic.Int64
		c := client("h1tls", *name, &dialled)
		c.Timeout = 2 * time.Second
		tries++
		_, err := get(c, "h1tls", *name)
		c.CloseIdleConnections()
		if err == nil {
			say(map[string]any{"served_at_unix_ms": time.Now().UnixMilli(), "tries": tries})
			return
		}
		last = err.Error()
		time.Sleep(10 * time.Millisecond)
	}
	say(map[string]any{"served_at_unix_ms": -1, "tries": tries, "last_error": last})
}

func runSpread() {
	total := *domains
	if *extra != "" {
		total++
	}
	const lanes = 400
	every := time.Duration(lanes) * time.Second / time.Duration(*rate)
	var s samples
	var next, dialled atomic.Int64
	var seen sync.Map
	start := time.Now().Add(time.Second)
	end := start.Add(*dur)
	var w sync.WaitGroup
	for i := 0; i < lanes; i++ {
		w.Add(1)
		go func(i int) {
			defer w.Done()
			var c *http.Client
			var d string
			first := start.Add(time.Duration(i) * time.Second / time.Duration(*rate))
			lane(first, every, end, start, &s, func(k int) (bool, error) {
				fresh := (k+i)%4 == 0 || c == nil
				if fresh {
					if c != nil {
						c.CloseIdleConnections()
					}
					d = domain(int(next.Add(1)-1) % total)
					c = client("h1tls", d, &dialled)
				}
				_, err := get(c, "h1tls", d)
				if err == nil {
					seen.Store(d, true)
				} else {
					c.CloseIdleConnections()
					c = nil
				}
				return fresh, err
			})
		}(i)
	}
	w.Wait()
	visited := 0
	seen.Range(func(_, _ any) bool { visited++; return true })
	say(map[string]any{"requests": s.sent, "rps": float64(s.sent) / dur.Seconds(), "failed": s.failed, "domains_visited": visited,
		"of": total, "p50_ms": quantile(s.took, .5), "p99_ms": quantile(s.took, .99), "new_connection_p99_ms": quantile(s.fresh, .99),
		"generator_late_p99_ms": quantile(s.late, .99), "errors": s.first})
}

func main() {
	debug.SetGCPercent(400)
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "rate|shake|sweep|until|spread [flags]")
		os.Exit(2)
	}
	mode := os.Args[1]
	flag.CommandLine.Parse(os.Args[2:])
	switch mode {
	case "rate":
		runRate()
	case "shake":
		runShake()
	case "sweep":
		runSweep()
	case "until":
		runUntil()
	case "spread":
		runSpread()
	default:
		fmt.Fprintln(os.Stderr, "unknown mode", mode)
		os.Exit(2)
	}
}

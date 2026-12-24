// HTTP/2 over frames, so that what a GOAWAY says is seen and nothing is retried behind the check's back.
package main

import (
	"bufio"
	"bytes"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"sync"
	"time"

	"golang.org/x/net/http2"
	"golang.org/x/net/http2/hpack"
)

type h2 struct {
	conn net.Conn
	host string
	kept bool
	fr   *http2.Framer

	wmu sync.Mutex // frames are written one at a time, and stream numbers go out in order
	enc *hpack.Encoder
	buf bytes.Buffer

	mu      sync.Mutex
	next    uint32
	streams map[uint32]*stream
	goaway  bool
	last    uint32 // the highest stream the GOAWAY says may have been processed
	gone    bool
	served  int
}

type stream struct {
	status int
	body   []byte
	done   chan outcome
}

func newH2(conn net.Conn, host string, kept bool) (*h2, error) {
	bw := conn
	br := bufio.NewReader(conn)
	c := &h2{conn: conn, host: host, kept: kept, next: 1, streams: map[uint32]*stream{}}
	c.fr = http2.NewFramer(bw, br)
	c.fr.ReadMetaHeaders = hpack.NewDecoder(4096, nil)
	c.enc = hpack.NewEncoder(&c.buf)
	conn.SetWriteDeadline(time.Now().Add(requestLimit))
	if _, err := io.WriteString(conn, http2.ClientPreface); err != nil {
		return nil, err
	}
	if err := c.fr.WriteSettings(http2.Setting{ID: http2.SettingEnablePush, Val: 0}, http2.Setting{ID: http2.SettingInitialWindowSize, Val: 1 << 20}); err != nil {
		return nil, err
	}
	if err := c.fr.WriteWindowUpdate(0, 1<<24); err != nil {
		return nil, err
	}
	go c.read()
	return c, nil
}

func (c *h2) write(f func() error) error {
	c.wmu.Lock()
	defer c.wmu.Unlock()
	c.conn.SetWriteDeadline(time.Now().Add(requestLimit))
	return f()
}

func (c *h2) finish(id uint32, o outcome) {
	c.mu.Lock()
	s := c.streams[id]
	delete(c.streams, id)
	if s != nil && o.cause == "" {
		c.served++
	}
	c.mu.Unlock()
	if s == nil {
		return
	}
	o.status = s.status
	if o.cause == "" {
		o.detail = string(s.body)
	}
	s.done <- o
}

func (c *h2) read() {
	for {
		f, err := c.fr.ReadFrame()
		if err != nil {
			c.end(err)
			return
		}
		switch f := f.(type) {
		case *http2.SettingsFrame:
			if !f.IsAck() {
				c.write(c.fr.WriteSettingsAck)
			}
		case *http2.PingFrame:
			if !f.IsAck() {
				c.write(func() error { return c.fr.WritePing(true, f.Data) })
			}
		case *http2.MetaHeadersFrame:
			c.mu.Lock()
			if s := c.streams[f.StreamID]; s != nil {
				if status, err := strconv.Atoi(f.PseudoValue("status")); err == nil && status >= 200 {
					s.status = status
				}
			}
			c.mu.Unlock()
			if f.StreamEnded() {
				c.finish(f.StreamID, outcome{})
			}
		case *http2.DataFrame:
			c.mu.Lock()
			if s := c.streams[f.StreamID]; s != nil {
				s.body = append(s.body, f.Data()...)
			}
			c.mu.Unlock()
			if n := uint32(len(f.Data())); n > 0 {
				c.write(func() error { return c.fr.WriteWindowUpdate(0, n) })
			}
			if f.StreamEnded() {
				c.finish(f.StreamID, outcome{})
			}
		case *http2.RSTStreamFrame:
			cause := "rst-" + f.ErrCode.String()
			if f.ErrCode == http2.ErrCodeRefusedStream {
				cause = "refused-by-goaway" // REFUSED_STREAM says the same: never processed
			}
			c.finish(f.StreamID, outcome{cause: cause, detail: "RST_STREAM " + f.ErrCode.String()})
		case *http2.GoAwayFrame:
			c.mu.Lock()
			first := !c.goaway
			c.goaway, c.last = true, f.LastStreamID
			var never []uint32
			for id := range c.streams {
				if id > f.LastStreamID {
					never = append(never, id)
				}
			}
			c.mu.Unlock()
			if first && c.kept {
				count("notice_goaway")
			}
			if f.ErrCode != http2.ErrCodeNo {
				emit(event{"k": "goaway_error", "code": f.ErrCode.String(), "debug": string(f.DebugData())})
			}
			for _, id := range never {
				c.finish(id, outcome{cause: "refused-by-goaway", detail: fmt.Sprintf("GOAWAY %s, last stream %d, ours %d", f.ErrCode, f.LastStreamID, id)})
			}
		}
	}
}

func (c *h2) end(err error) {
	c.mu.Lock()
	c.gone = true
	goaway := c.goaway
	open := make([]uint32, 0, len(c.streams))
	for id := range c.streams {
		open = append(open, id)
	}
	served := c.served
	c.mu.Unlock()
	c.conn.Close()
	for _, id := range open {
		cause := causeOf(err)
		if !goaway && served > 0 && (cause == "eof" || cause == "reset") {
			cause = "crossed"
		}
		c.finish(id, outcome{cause: cause, detail: "connection ended: " + err.Error()})
	}
	if len(open) == 0 && !goaway && c.kept && !stopping.Load() && !errors.Is(err, net.ErrClosed) {
		emit(event{"k": "cut", "proto": "h2", "why": "closed between two requests without GOAWAY", "detail": err.Error(), "served": served})
	}
}

func (c *h2) used() int { c.mu.Lock(); defer c.mu.Unlock(); return c.served }

func (c *h2) dead() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.gone || c.goaway }

func (c *h2) close() {
	c.mu.Lock()
	gone := c.gone
	c.gone = true
	c.mu.Unlock()
	if !gone {
		c.write(func() error { return c.fr.WriteGoAway(0, http2.ErrCodeNo, nil) })
		c.conn.Close()
	}
}

func (c *h2) do(id int64, path string) outcome {
	s := &stream{done: make(chan outcome, 1)}
	var sid uint32
	err := c.write(func() error {
		c.mu.Lock()
		if c.gone || c.goaway {
			c.mu.Unlock()
			return errNotSent
		}
		sid = c.next
		c.next += 2
		c.streams[sid] = s
		c.mu.Unlock()
		c.buf.Reset()
		for _, h := range [][2]string{{":method", "POST"}, {":scheme", "https"}, {":authority", c.host}, {":path", path},
			{"content-type", "text/plain"}, {"content-length", strconv.Itoa(len(bodyText))}} {
			c.enc.WriteField(hpack.HeaderField{Name: h[0], Value: h[1]})
		}
		if err := c.fr.WriteHeaders(http2.HeadersFrameParam{StreamID: sid, BlockFragment: c.buf.Bytes(), EndHeaders: true}); err != nil {
			return err
		}
		return c.fr.WriteData(sid, true, []byte(bodyText))
	})
	if errors.Is(err, errNotSent) {
		return outcome{notSent: true, cause: "eof", detail: "closed before the request was written"}
	}
	timer := time.NewTimer(requestLimit)
	defer timer.Stop()
	select {
	case o := <-s.done:
		if o.cause != "" {
			return o
		}
		return check(o.status, []byte(o.detail), id)
	case <-timer.C:
		c.close()
		d := "no answer"
		if err != nil {
			d = "write: " + err.Error()
		}
		return outcome{cause: "timeout", detail: d}
	}
}

var errNotSent = errors.New("not sent")

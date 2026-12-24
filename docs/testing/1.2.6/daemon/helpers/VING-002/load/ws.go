// WebSockets (RFC 6455, text frames only) and the pod.
package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
)

func writeFrame(w io.Writer, opcode byte, data []byte, mask bool) error {
	b := []byte{0x80 | opcode}
	bit := byte(0)
	if mask {
		bit = 0x80
	}
	switch n := len(data); {
	case n < 126:
		b = append(b, bit|byte(n))
	case n < 1<<16:
		b = binary.BigEndian.AppendUint16(append(b, bit|126), uint16(n))
	default:
		return errors.New("frame too long")
	}
	if mask {
		var k [4]byte
		rand.Read(k[:])
		b = append(b, k[:]...)
		for i, x := range data {
			b = append(b, x^k[i%4])
		}
	} else {
		b = append(b, data...)
	}
	_, err := w.Write(b)
	return err
}

func readFrame(r *bufio.Reader) (byte, []byte, error) {
	var h [2]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return 0, nil, err
	}
	n := uint64(h[1] & 0x7f)
	switch n {
	case 126:
		var x [2]byte
		if _, err := io.ReadFull(r, x[:]); err != nil {
			return 0, nil, err
		}
		n = uint64(binary.BigEndian.Uint16(x[:]))
	case 127:
		return 0, nil, errors.New("frame too long")
	}
	var k [4]byte
	if h[1]&0x80 != 0 {
		if _, err := io.ReadFull(r, k[:]); err != nil {
			return 0, nil, err
		}
	}
	data := make([]byte, n)
	if _, err := io.ReadFull(r, data); err != nil {
		return 0, nil, err
	}
	if h[1]&0x80 != 0 {
		for i := range data {
			data[i] ^= k[i%4]
		}
	}
	return h[0] & 0x0f, data, nil
}

// One WebSocket that says something every second and waits for the same words. It opens a new one
// when it is cut, so that one cut is counted once and the rest of the run is still watched.
func websocket(i int, stop <-chan struct{}, up *atomic.Int64) {
	proto, host := "ws", wsClear
	if i%2 == 1 {
		proto, host = "wss", wsSecure
	}
	seq := 0
	for {
		select {
		case <-stop:
			return
		default:
		}
		conn, o := dial(proto, host)
		if conn == nil {
			emit(event{"k": "ws", "what": "connect", "i": i, "proto": proto, "detail": o.detail})
			time.Sleep(time.Second)
			continue
		}
		br := bufio.NewReader(conn)
		key := base64.StdEncoding.EncodeToString([]byte(fmt.Sprintf("ving002-%08d", i)))
		conn.SetDeadline(time.Now().Add(requestLimit))
		fmt.Fprintf(conn, "GET /ws HTTP/1.1\r\nHost: %s\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: %s\r\n\r\n", host, key)
		resp, err := http.ReadResponse(br, nil)
		if err != nil || resp.StatusCode != 101 {
			d := fmt.Sprint(err)
			if err == nil {
				d = resp.Status
			}
			emit(event{"k": "ws", "what": "connect", "i": i, "proto": proto, "detail": d})
			conn.Close()
			time.Sleep(time.Second)
			continue
		}
		up.Add(1)
		opened := time.Now()
		tick := time.NewTicker(time.Second)
		for alive := true; alive; {
			select {
			case <-stop:
				tick.Stop()
				conn.Close()
				return
			case <-tick.C:
			}
			seq++
			word := fmt.Sprintf("%d-%d", i, seq)
			conn.SetDeadline(time.Now().Add(5 * time.Second))
			count("ws_sent")
			err := writeFrame(conn, 1, []byte(word), true)
			var op byte
			var data []byte
			for err == nil {
				if op, data, err = readFrame(br); err == nil && op == 9 {
					err = writeFrame(conn, 10, data, true)
					continue
				}
				break
			}
			if err == nil && op == 1 && string(data) == word {
				count("ws_echo")
				continue
			}
			what := "cut"
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() {
				what = "no-echo"
			}
			emit(event{"k": "ws", "what": what, "i": i, "proto": proto, "age_s": int(time.Since(opened).Seconds()), "detail": fmt.Sprintf("op %d %v %.40q", op, err, data)})
			alive = false
		}
		tick.Stop()
		up.Add(-1)
		conn.Close()
	}
}

// pod is a healthy app: on SIGTERM it goes on for a second and then finishes what it has.
func pod() {
	stamp := os.Getenv("STAMP")
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		if strings.HasPrefix(r.URL.Path, "/slow") {
			time.Sleep(150 * time.Millisecond)
		}
		id, _ := strconv.ParseInt(r.URL.Query().Get("id"), 10, 64)
		fmt.Fprintf(w, "ok %s %d\n", stamp, id)
	})
	mux.HandleFunc("/ws", func(w http.ResponseWriter, r *http.Request) {
		conn, rw, err := w.(http.Hijacker).Hijack()
		if err != nil {
			return
		}
		defer conn.Close()
		sum := sha1.Sum([]byte(r.Header.Get("Sec-WebSocket-Key") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
		fmt.Fprintf(rw, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n", base64.StdEncoding.EncodeToString(sum[:]))
		if rw.Flush() != nil {
			return
		}
		for {
			op, data, err := readFrame(rw.Reader)
			if err != nil || op == 8 {
				return
			}
			if op == 1 && writeFrame(conn, 1, data, false) != nil {
				return
			}
		}
	})
	s := &http.Server{Addr: ":8080", Handler: mux}
	done := make(chan os.Signal, 1)
	signal.Notify(done, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		if err := s.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			die(err)
		}
	}()
	<-done
	time.Sleep(time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	s.Shutdown(ctx)
}

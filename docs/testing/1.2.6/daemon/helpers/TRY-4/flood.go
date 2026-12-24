// Opens new TLS connections as fast as it can: flood SECONDS AT_ONCE HOST:PORT NAME. No session is resumed.
package main

import (
	"crypto/tls"
	"fmt"
	"net"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

func main() {
	seconds, _ := strconv.Atoi(os.Args[1])
	atOnce, _ := strconv.Atoi(os.Args[2])
	end := time.Now().Add(time.Duration(seconds) * time.Second)
	var good, bad, slowest atomic.Int64
	var why sync.Map
	var all sync.WaitGroup
	for range atOnce {
		all.Add(1)
		go func() {
			defer all.Done()
			for time.Now().Before(end) {
				began := time.Now()
				c, err := net.DialTimeout("tcp", os.Args[3], 10*time.Second)
				if err == nil {
					c.SetDeadline(time.Now().Add(20 * time.Second))
					t := tls.Client(c, &tls.Config{ServerName: os.Args[4], InsecureSkipVerify: true})
					err = t.Handshake()
					c.(*net.TCPConn).SetLinger(0)
					c.Close()
				}
				if err != nil {
					bad.Add(1)
					n, _ := why.LoadOrStore(fmt.Sprintf("%T", err), new(atomic.Int64))
					n.(*atomic.Int64).Add(1)
				} else {
					good.Add(1)
				}
				if took := time.Since(began).Milliseconds(); took > slowest.Load() {
					slowest.Store(took)
				}
			}
		}()
	}
	all.Wait()
	fmt.Printf("%d at once: %d handshakes, %d a second, %d failed, the slowest %d ms\n", atOnce, good.Load(), good.Load()/int64(seconds), bad.Load(), slowest.Load())
	why.Range(func(k, v any) bool { fmt.Println("  ", k, v.(*atomic.Int64).Load()); return true })
}

// VTM's application-scoped Tailscale service. It never touches the host VPN.
// Only the SSH and media ports on one verified tailnet peer are reachable.
package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"tailscale.com/tailcfg"
	"tailscale.com/tsnet"
)

type config struct {
	Dir, Name, Target, Key string
	Port                   int
}

var vpn = netip.MustParsePrefix("100.64.0.0/10")

type dialer interface {
	Dial(context.Context, string, string) (net.Conn, error)
}

type bridge struct {
	d       dialer
	target  string
	local   string
	closers []io.Closer
}

func (b *bridge) close() {
	for _, c := range b.closers {
		c.Close()
	}
}

func (b *bridge) dial(network string, port int) (net.Conn, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	return b.d.Dial(ctx, network, net.JoinHostPort(b.target, strconv.Itoa(port)))
}

func (b *bridge) tcp(localPort, remotePort int) (int, error) {
	ln, err := net.Listen("tcp4", net.JoinHostPort(b.local, strconv.Itoa(localPort)))
	if err != nil {
		return 0, err
	}
	b.closers = append(b.closers, ln)
	go func() {
		permits := make(chan struct{}, 48)
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			select {
			case permits <- struct{}{}:
			default:
				conn.Close()
				continue
			}
			go func(c net.Conn) {
				defer func() { <-permits }()
				defer c.Close()
				up, err := b.dial("tcp", remotePort)
				if err != nil {
					return
				}
				defer up.Close()
				go func() {
					io.Copy(up, c)
					if w, ok := up.(interface{ CloseWrite() error }); ok {
						w.CloseWrite()
					} else {
						up.Close()
					}
				}()
				io.Copy(c, up)
			}(conn)
		}
	}()
	return ln.Addr().(*net.TCPAddr).Port, nil
}

// Preserve datagram boundaries and separate simultaneous Moonlight receivers
// by their local source ports. Never turn video into a TCP byte stream.
func (b *bridge) udp(port int) error {
	s, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.ParseIP(b.local), Port: port})
	if err != nil {
		return err
	}
	b.closers = append(b.closers, s)
	s.SetReadBuffer(4 << 20)
	s.SetWriteBuffer(4 << 20)
	go func() {
		var mu sync.Mutex
		peers := make(map[netip.AddrPort]net.Conn)
		defer func() {
			mu.Lock()
			defer mu.Unlock()
			for _, c := range peers {
				c.Close()
			}
		}()
		buf := make([]byte, 65536)
		for {
			n, src, err := s.ReadFromUDPAddrPort(buf)
			if err != nil {
				return
			}
			if !src.Addr().IsLoopback() {
				continue
			}
			mu.Lock()
			c := peers[src]
			full := len(peers) >= 16
			mu.Unlock()
			if c == nil {
				if full {
					continue
				}
				c, err = b.dial("udp", port)
				if err != nil {
					continue
				}
				mu.Lock()
				peers[src] = c
				mu.Unlock()
				go func(addr netip.AddrPort, remote net.Conn) {
					defer func() {
						remote.Close()
						mu.Lock()
						delete(peers, addr)
						mu.Unlock()
					}()
					out := make([]byte, 65536)
					for {
						remote.SetReadDeadline(time.Now().Add(35 * time.Second))
						n, err := remote.Read(out)
						if err != nil {
							return
						}
						if _, err := s.WriteToUDPAddrPort(out[:n], addr); err != nil {
							return
						}
					}
				}(src, c)
			}
			c.Write(buf[:n])
		}
	}()
	return nil
}

func (b *bridge) start(port int) (int, error) {
	for _, p := range []int{47984, 48010} {
		if _, err := b.tcp(p, p); err != nil {
			return 0, err
		}
	}
	ports := []int{47999, 48100, 48200}
	for p := 49020; p < 49060; p++ {
		ports = append(ports, p)
	}
	for _, p := range ports {
		if err := b.udp(p); err != nil {
			return 0, err
		}
	}
	return b.tcp(0, port)
}

func loopback() string {
	var v [3]byte
	rand.Read(v[:])
	return fmt.Sprintf("127.%d.%d.%d", 1+v[0]%253, v[1], 1+v[2]%253)
}

func startNode(ctx context.Context, node *tsnet.Server, target string) error {
	ip, err := netip.ParseAddr(target)
	if err != nil || !vpn.Contains(ip) {
		return errors.New("invalid VPN address")
	}
	state, err := node.Up(ctx)
	if err != nil {
		return errors.New("not connected")
	}
	for _, peer := range state.Peer {
		for _, addr := range peer.TailscaleIPs {
			if addr == ip {
				return nil
			}
		}
	}
	return errors.New("peer unavailable")
}

func pathCheck(node *tsnet.Server, target string) string {
	lc, err := node.LocalClient()
	if err != nil {
		return "unknown"
	}
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	path := "unknown"
	for range 3 {
		result, err := lc.Ping(ctx, netip.MustParseAddr(target), tailcfg.PingDisco)
		if err != nil {
			break
		}
		if result.PeerRelay != "" || result.DERPRegionID != 0 {
			path = "relay"
		} else if result.Endpoint != "" {
			return "direct"
		}
		time.Sleep(400 * time.Millisecond)
	}
	return path
}

func run() error {
	input := bufio.NewReaderSize(os.Stdin, 16384)
	line, err := input.ReadSlice('\n')
	var cfg config
	if err != nil || json.Unmarshal(line, &cfg) != nil || !filepath.IsAbs(cfg.Dir) ||
		!strings.HasPrefix(cfg.Name, "vtm-") || cfg.Port < 1 || cfg.Port > 65535 ||
		(cfg.Key != "" && !strings.HasPrefix(cfg.Key, "tskey-auth-")) {
		return errors.New("invalid settings")
	}
	for _, k := range os.Environ() {
		if strings.HasPrefix(k, "TS_") || strings.HasPrefix(k, "TSNET_") {
			os.Unsetenv(strings.SplitN(k, "=", 2)[0])
		}
	}
	silent := func(string, ...any) {}
	node := &tsnet.Server{Dir: cfg.Dir, Hostname: cfg.Name, AuthKey: cfg.Key, Logf: silent, UserLogf: silent}
	defer node.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 26*time.Second)
	defer cancel()
	if err := startNode(ctx, node, cfg.Target); err != nil {
		return err
	}
	b := &bridge{d: node, target: cfg.Target, local: loopback()}
	defer b.close()
	port, err := b.start(cfg.Port)
	if err != nil {
		return err
	}
	fmt.Printf("VTM:network %s %d\n", b.local, port)
	// stdin is a lifetime lease held by the manager. Only accept a path
	// check for the original peer. No arbitrary dial requests are supported.
	for {
		op, err := input.ReadByte()
		if err != nil || op != 'P' {
			break
		}
		fmt.Println("VTM:path", pathCheck(node, cfg.Target))
	}
	return nil
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--check" {
		fmt.Println("VTM:connector 1")
		return
	}
	if len(os.Args) != 1 || run() != nil {
		fmt.Println("VTM:unavailable")
		os.Exit(1)
	}
}

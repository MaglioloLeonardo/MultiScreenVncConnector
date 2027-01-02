package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http/httptest"
	"os"
	"os/exec"
	"testing"
	"time"

	"tailscale.com/tsnet"
	"tailscale.com/tstest/integration"
	"tailscale.com/tstest/integration/testcontrol"
	"tailscale.com/types/logger"
)

// Two real embedded Tailscale nodes with a disposable coordination and DERP
// service on loopback. No real user, SSH password or API credential is used.
func TestPrivateNetwork(t *testing.T) {
	control := &testcontrol.Server{
		DERPMap:        integration.RunDERPAndSTUN(t, logger.Discard, "127.0.0.1"),
		MagicDNSDomain: "test.ts.net",
		Logf:           logger.Discard,
	}
	control.HTTPTestServer = httptest.NewUnstartedServer(control)
	control.HTTPTestServer.Start()
	defer control.HTTPTestServer.Close()
	node := func(name, dir string) *tsnet.Server {
		return &tsnet.Server{Dir: dir, Hostname: name, ControlURL: control.HTTPTestServer.URL, UserLogf: logger.Discard, Logf: logger.Discard}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 80*time.Second)
	defer cancel()
	host := node("server", t.TempDir())
	defer host.Close()
	if _, err := host.Up(ctx); err != nil {
		t.Fatal(err)
	}
	ip, _ := host.TailscaleIPs()
	target := ip.String()
	if os.Getenv("VTM_STREAM_TEST") == "1" {
		checkWolf(t, ctx, host, node("vtm-video", t.TempDir()), target)
		return
	}
	ln, err := host.Listen("tcp", ":44044")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		for {
			c, e := ln.Accept()
			if e != nil {
				return
			}
			fmt.Fprintln(c, "SSH-2.0-test")
			c.Close()
		}
	}()
	for _, p := range []int{47999, 48100, 48200, 49020, 49059} {
		s, err := host.ListenPacket("udp", fmt.Sprintf("%s:%d", target, p))
		if err != nil {
			t.Fatal(err)
		}
		defer s.Close()
		go func() {
			var data [2048]byte
			for {
				n, a, e := s.ReadFrom(data[:])
				if e != nil {
					return
				}
				s.WriteTo(data[:n], a)
			}
		}()
	}
	dir := t.TempDir()
	var previous string
	for i := 0; i < 2; i++ {
		func() {
			client := node("vtm-test", dir)
			defer client.Close()
			if err := startNode(ctx, client, target); err != nil {
				t.Fatal(err)
			}
			ip, _ := client.TailscaleIPs()
			if pathCheck(client, target) == "unknown" {
				t.Fatal("no path through the private network")
			}
			if i > 0 && previous != ip.String() {
				t.Fatal("device changed on restart")
			}
			previous = ip.String()
			b := &bridge{d: client, target: target, local: loopback()}
			defer b.close()
			port, err := b.start(44044)
			if err != nil {
				t.Fatal(err)
			}
			c, err := net.DialTimeout("tcp4", fmt.Sprintf("%s:%d", b.local, port), 8*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			defer c.Close()
			c.SetDeadline(time.Now().Add(10 * time.Second))
			data := make([]byte, len("SSH-2.0-test\n"))
			if _, err := io.ReadFull(c, data); err != nil || string(data) != "SSH-2.0-test\n" {
				t.Fatalf("SSH: %v", err)
			}
			for _, p := range []int{47999, 48100, 48100, 48200, 49020, 49059} {
				d, err := net.Dial("udp4", fmt.Sprintf("%s:%d", b.local, p))
				if err != nil {
					t.Fatal(err)
				}
				defer d.Close()
				d.SetDeadline(time.Now().Add(5 * time.Second))
				for _, packet := range []string{"probe", "second frame"} {
					if _, err := d.Write([]byte(packet)); err != nil {
						t.Fatal(err)
					}
					out := make([]byte, 1500)
					n, err := d.Read(out)
					if err != nil || string(out[:n]) != packet {
						t.Fatalf("UDP %d: %v", p, err)
					}
				}
			}
		}()
	}
}

// On a disposable runner, bridge the second node to the Wolf test host.
// Its dummy interface has a fixed address and never routes to a real tailnet.
func checkWolf(t *testing.T, ctx context.Context, host, client *tsnet.Server, target string) {
	defer client.Close()
	const dummy = "100.100.70.17"
	if os.Getenv("GITHUB_ACTIONS") != "true" || os.Getenv("VTM_TEST_TAIL_IP") != dummy {
		t.Fatal("requires the disposable display fixture")
	}
	for _, port := range []int{47984, 48010} {
		p := fmt.Sprintf(":%d", port)
		ln, err := host.Listen("tcp", p)
		if err != nil {
			t.Fatal(err)
		}
		defer ln.Close()
		go func() {
			for {
				c, err := ln.Accept()
				if err != nil {
					return
				}
				go func(conn net.Conn) {
					defer conn.Close()
					up, err := net.DialTimeout("tcp", dummy+p, 3*time.Second)
					if err != nil {
						return
					}
					defer up.Close()
					go io.Copy(up, conn)
					io.Copy(conn, up)
				}(c)
			}
		}()
	}
	for _, port := range []int{47999, 48100, 48200} {
		p := fmt.Sprintf(":%d", port)
		s, err := host.ListenPacket("udp", target+p)
		if err != nil {
			t.Fatal(err)
		}
		defer s.Close()
		go func() {
			peers := make(map[string]net.Conn)
			defer func() {
				for _, c := range peers {
					c.Close()
				}
			}()
			var data [65536]byte
			for {
				n, a, err := s.ReadFrom(data[:])
				if err != nil {
					return
				}
				c := peers[a.String()]
				if c == nil {
					c, err = net.Dial("udp4", dummy+p)
					if err != nil {
						return
					}
					peers[a.String()] = c
					go func(up net.Conn, addr net.Addr) {
						var out [65536]byte
						for {
							n, err := up.Read(out[:])
							if err != nil {
								return
							}
							s.WriteTo(out[:n], addr)
						}
					}(c, a)
				}
				c.Write(data[:n])
			}
		}()
	}
	if err := startNode(ctx, client, target); err != nil {
		t.Fatal(err)
	}
	b := &bridge{d: client, target: target, local: loopback()}
	defer b.close()
	if _, err := b.start(44044); err != nil {
		t.Fatal(err)
	}
	t.Log("Embedded path:", pathCheck(client, target))
	run := exec.CommandContext(ctx, os.Getenv("RUNNER_TEMP")+"/packaging/venv/bin/python", "-B", "-c",
		"import test_wolf_live as w; t=w.Desktop(); t.exercise(103,3); t.doCleanups()")
	run.Env = append(os.Environ(), "VTM_TEST_BRIDGE_IP="+b.local, "VTM_TEST_RELAY=0")
	run.Stdout, run.Stderr = os.Stdout, os.Stderr
	if err := run.Run(); err != nil {
		t.Fatal(err)
	}
}

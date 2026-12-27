#!/bin/sh
# Builds the plink that goes inside the Linux version of VNC Tunnel Manager.
#
#     build_plink.sh putty-0.85.tar.gz OUTPUT_FOLDER
#
# Run it on Ubuntu 22.04 (packages: build-essential, cmake): a program only runs where the C library is
# about as recent as the one it was built with. This one asks for glibc 2.34. Building it again with the
# same packages gives the same file, byte for byte.
set -eu
tarball=$(realpath "$1")
mkdir -p "$2"
output=$(realpath "$2")
echo "13fd4db2936d03b73812a7bcc2a658e4dd29cc776a56c3670a7fc6f1a0ee8af8  $tarball" | sha256sum -c

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
tar -xzf "$tarball" -C "$work"
cd "$work/putty-0.85"

# Three changes to PuTTY, for things that go differently on Linux:
# 1. when the line dies in silence Linux insists for about 15 minutes, and the tunnel looks open all
#    that time: the connection ends once something sent has had no answer for 20 seconds;
# 2. on computers with IPv6 turned off, opening the local port on ::1 fails: IPv4 alone is enough;
# 3. without a terminal, small messages such as mouse movements waited for the previous one to arrive.
patch -p1 <<'PATCH'
--- a/unix/network.c
+++ b/unix/network.c
@@ -614,6 +614,13 @@
             goto ret;
         }
     }
+
+#ifdef TCP_USER_TIMEOUT
+    if (family != AF_UNIX) {
+        unsigned int ms = 20000;
+        setsockopt(s, IPPROTO_TCP, TCP_USER_TIMEOUT, (void *) &ms, sizeof(ms));
+    }
+#endif
 
     /*
      * Bind to local address.
@@ -946,6 +953,13 @@
 #ifndef NO_IPV6
     if (ai)
         freeaddrinfo(ai);
+    if (retcode < 0 && errno == EADDRNOTAVAIL && address_family == AF_INET6 &&
+        orig_address_family == ADDRTYPE_UNSPEC) {
+        close(fd);
+        sfree(s);
+        return sk_newlistener(srcaddr, port, plug, local_host_only,
+                              ADDRTYPE_IPV4);
+    }
 #endif
 
     if (retcode < 0) {
--- a/unix/plink.c
+++ b/unix/plink.c
@@ -950,8 +950,7 @@
     logctx = log_init(console_cli_logpolicy, conf);
     {
         char *error, *realhost;
-        /* nodelay is only useful if stdin is a terminal device */
-        bool nodelay = conf_get_bool(conf, CONF_tcp_nodelay) && isatty(0);
+        bool nodelay = conf_get_bool(conf, CONF_tcp_nodelay);
 
         /* This is a good place for a fuzzer to fork us. */
 #ifdef __AFL_HAVE_MANUAL_CONTROL
PATCH

# GTK is only for the programs with windows, and Kerberos (GSSAPI) is not used here.
cmake -S . -B "$work/build" -DCMAKE_BUILD_TYPE=Release -DPUTTY_GTK_VERSION=NONE -DPUTTY_GSSAPI=OFF \
    > "$work/log" 2>&1 || { cat "$work/log"; exit 1; }
cmake --build "$work/build" --target plink --parallel 4 > "$work/log" 2>&1 || { tail -50 "$work/log"; exit 1; }
strip -o "$output/plink" "$work/build/plink"
"$output/plink" -V

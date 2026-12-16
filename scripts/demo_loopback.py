"""Expose the two local WSL demo ports on Windows IPv6 loopback only."""
import socketserver
import subprocess
import threading
import socket
import sys

WSL = ["wsl.exe", "-d", "Ubuntu-24.04", "-u", "dramadata",
       "--cd", "/home/dramadata/dramadata-agent", "--"]
PORTS = (18501, 18018)


def guest(port):
    import os

    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(None)

        def upload():
            try:
                while data := os.read(0, 65536):
                    sock.sendall(data)
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        threading.Thread(target=upload, daemon=True).start()
        while data := sock.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


class LocalServer(socketserver.ThreadingTCPServer):
    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        port = self.server.server_address[1]
        self.request.settimeout(10)
        try:
            initial = self.request.recv(65536)
        except OSError:
            return
        if not initial:
            return
        self.request.settimeout(None)
        with subprocess.Popen([*WSL, "python3", "scripts/demo_loopback.py", "guest", str(port)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            def upload():
                try:
                    data = initial
                    while data:
                        child.stdin.write(data)
                        child.stdin.flush()
                        data = self.request.recv(65536)
                except OSError:
                    pass
                finally:
                    child.stdin.close()

            thread = threading.Thread(target=upload, daemon=True)
            thread.start()
            try:
                while data := child.stdout.read1(65536):
                    self.request.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    self.request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                thread.join(2)
                if child.poll() is None:
                    child.terminate()


def serve(action):
    with LocalServer(("::1", PORTS[0]), Relay) as ui, LocalServer(("::1", PORTS[1]), Relay) as api:
        for server in (ui, api):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        print("Windows: http://[::1]:18501/  (keep this window open)", flush=True)
        if action == "bridge":
            threading.Event().wait()
        else:
            raise SystemExit(subprocess.call([*WSL, "bash", "scripts/demo.sh", action]))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "guest" and int(sys.argv[2]) in PORTS:
        guest(int(sys.argv[2]))
    elif len(sys.argv) == 2 and sys.argv[1] in ("start", "serve", "bridge"):
        try:
            serve(sys.argv[1])
        except KeyboardInterrupt:
            pass
    else:
        raise SystemExit("Expected start, serve or bridge")

"""Tests for broken_proxy.py. Standard library only (openssl for the https tests).

    python test_broken_proxy.py
"""
import base64
import os
import queue
import socket
import ssl
import subprocess
import sys
import threading
import time
import unittest

import test_site

HERE = os.path.dirname(os.path.abspath(__file__))


class Proxy:
    """broken_proxy.py as a child process on a free port, with its log."""

    def __init__(self, *args):
        self.process = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "broken_proxy.py"), "--port", "0", *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.log, ready = [], queue.Queue()

        def read():
            for line in self.process.stdout:
                self.log.append(line.rstrip())
                if line.startswith("listening on"):
                    ready.put(int(line.split()[2].rsplit(":", 1)[1]))

        threading.Thread(target=read, daemon=True).start()
        self.port = ready.get(timeout=10)

    def stop(self):
        self.process.terminate()
        self.process.wait(10)
        self.process.stdout.close()


def auth(user, password="x"):
    return "Proxy-Authorization: Basic " + base64.b64encode(f"{user}:{password}".encode()).decode() + "\r\n"


def read_all(sock):
    data = b""
    try:
        while part := sock.recv(65536):
            data += part
    except (ConnectionError, ssl.SSLError):
        pass
    return data


def read_head(sock):
    data = b""
    while not data.endswith(b"\r\n\r\n"):
        part = sock.recv(1)
        if not part:
            break
        data += part
    return data


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = test_site.start()
        cls.proxy = Proxy("--slow-wait", "1", "--slow-rate", "200000", "--hang-max", "3", "--cut-after", "16384")

    @classmethod
    def tearDownClass(cls):
        cls.proxy.stop()

    def connect(self, proxy=None):
        sock = socket.create_connection(("127.0.0.1", (proxy or self.proxy).port), timeout=8)
        self.addCleanup(sock.close)
        return sock

    def get(self, user, path="/", extra="", password="x"):
        sock = self.connect()
        login = auth(user, password) if user else ""
        sock.sendall(f"GET {self.site['http']}{path} HTTP/1.1\r\nHost: t\r\n{login}{extra}Connection: close\r\n\r\n".encode())
        head, _, body = read_all(sock).partition(b"\r\n\r\n")
        return head.decode(), body

    def tunnel(self, user):
        sock = self.connect()
        address = self.site["https"].split("//")[1]
        sock.sendall(f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n{auth(user)}\r\n".encode())
        return sock, read_head(sock).decode()

    def https_get(self, user, path):
        if "https" not in self.site:
            self.skipTest("no openssl")
        sock, head = self.tunnel(user)
        self.assertIn(" 200 ", head)
        context = ssl._create_unverified_context()
        try:
            tls = context.wrap_socket(sock)
            self.addCleanup(tls.close)
            tls.sendall(f"GET {path} HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n".encode())
            return read_all(tls).partition(b"\r\n\r\n")[2]
        except (ConnectionError, ssl.SSLError):
            return b""

    def test_ok(self):
        for user in ("ok", None):
            head, body = self.get(user)
            self.assertIn(" 200 ", head)
            self.assertEqual(body, test_site.SMALL)
        self.assertEqual(self.get("ok", "/big")[1], test_site.BIG)
        self.assertTrue(self.get("ok", "/chunked")[1].endswith(b"0\r\n\r\n"))

    def test_ok_https(self):
        self.assertEqual(self.https_get("ok", "/big"), test_site.BIG)

    def test_status_modes(self):
        for code in (407, 403, 429, 502, 503, 504):
            head, _ = self.get(f"fail-{code}")
            self.assertIn(f" {code} ", head)
            self.assertEqual("Proxy-Authenticate" in head, code == 407)
            if "https" in self.site:
                self.assertIn(f" {code} ", self.tunnel(f"fail-{code}")[1])

    def test_post_bodies_and_reuse(self):
        sock = self.connect()
        url = self.site["http"]
        for user, payload in (("fail-503", b"first"), ("ok", b"second")):
            sock.sendall(f"POST {url}/echo HTTP/1.1\r\nHost: t\r\n{auth(user)}Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
            head = read_head(sock).decode()
            length = int(head.lower().split("content-length:")[1].split()[0])
            body = b""
            while len(body) < length:
                body += sock.recv(length - len(body))
        self.assertEqual(body, b"second")
        sock.sendall(f"POST {url}/echo HTTP/1.1\r\nHost: t\r\n{auth('ok')}Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n".encode())
        read_head(sock)
        self.assertEqual(sock.recv(3), b"abc")

    def test_drop(self):
        self.assertEqual(self.get("drop"), ("", b""))

    def test_hang(self):
        started = time.monotonic()
        self.assertEqual(self.get("hang"), ("", b""))
        self.assertGreater(time.monotonic() - started, 2.5)

    def test_cut(self):
        head, body = self.get("cut", "/big")
        self.assertIn("Content-Length: 100000", head)
        self.assertEqual(len(body), 50000)
        self.assertFalse(self.get("cut", "/chunked")[1].endswith(b"0\r\n\r\n"))

    def test_cut_https(self):
        self.assertLess(len(self.https_get("cut", "/big")), len(test_site.BIG))

    def test_slow(self):
        started = time.monotonic()
        self.assertEqual(self.get("slow", "/big")[1], test_site.BIG)
        self.assertGreater(time.monotonic() - started, 1.4)

    def test_login(self):
        self.assertIn(" 200 ", self.get("login", password="secret")[0])
        self.assertIn(" 407 ", self.get("login", password="wrong")[0])

    def test_unknown_mode_and_nothing_secret_in_log(self):
        self.assertIn(" 400 ", self.get("someone@example.com", "/?key=TOPSECRET", password="hunter2")[0])
        self.get("ok", "/?key=TOPSECRET", password="hunter2", extra="Authorization: Bearer TOPSECRET\r\n")
        time.sleep(0.3)
        log = "\n".join(self.proxy.log)
        for secret in ("TOPSECRET", "hunter2", "someone@example.com", "Bearer"):
            self.assertNotIn(secret, log)

    def test_not_a_proxy_request(self):
        sock = self.connect()
        sock.sendall(b"GET / HTTP/1.1\r\nHost: t\r\n\r\n")
        self.assertIn(b" 400 ", read_all(sock))

    def test_https_url_without_connect_is_not_forwarded(self):
        sock = self.connect()
        sock.sendall(b"GET https://127.0.0.1:1/ HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
        self.assertIn(b"without CONNECT", read_all(sock))

    def test_unreachable(self):
        sock = self.connect()
        sock.sendall(b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
        sock.settimeout(30)
        self.assertIn(b" 502 ", read_all(sock))

    def test_require_login(self):
        proxy = Proxy("--require-login")
        self.addCleanup(proxy.stop)
        sock = self.connect(proxy)
        sock.sendall(f"GET {self.site['http']}/ HTTP/1.1\r\nHost: t\r\n\r\n".encode())
        self.assertIn(b"407", read_head(sock))


if __name__ == "__main__":
    unittest.main(verbosity=2)

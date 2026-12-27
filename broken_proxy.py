#!/usr/bin/env python3
"""broken-proxy: a local HTTP proxy that fails on purpose.

    python broken_proxy.py
    curl -x http://fail-407:x@127.0.0.1:8899 https://example.com

The proxy username picks what happens, so one running proxy shows every mode.
Standard library only, Python 3.10+. MIT License, GeckoProxies.
"""
import argparse
import asyncio
import base64
import ipaddress
import itertools
import sys
import time
from urllib.parse import urlsplit

LOGIN_USER, LOGIN_PASSWORD = "login", "secret"  # fixed test login, not a secret

FAILURES = {
    "fail-407": (407, "Proxy Authentication Required"),
    "fail-403": (403, "Forbidden"),
    "fail-429": (429, "Too Many Requests"),
    "fail-502": (502, "Bad Gateway"),
    "fail-503": (503, "Service Unavailable"),
    "fail-504": (504, "Gateway Timeout"),
}
MODES = {
    "ok": "forward normally",
    **{name: f"answer {code} {text}" for name, (code, text) in FAILURES.items()},
    "hang": "read the request and never answer",
    "drop": "close the connection without any answer",
    "cut": "close the connection partway through the download",
    "slow": "wait before answering, then forward slowly",
    "login": f"forward only with password '{LOGIN_PASSWORD}', otherwise 407",
}
HOP_BY_HOP = {"connection", "proxy-connection", "proxy-authorization", "proxy-authenticate",
              "keep-alive", "te", "trailer", "upgrade", "expect"}
MAX_HEAD = 65536


class Unreachable(Exception):
    """The real destination could not be reached. Not a failure made on purpose."""


def log(number, message):
    message = "".join(c if c.isprintable() else "?" for c in message)
    print(f"{time.strftime('%H:%M:%S')}  conn {number:<3} {message}", flush=True)


def parse_head(data):
    lines = data.decode("latin-1").rstrip("\r\n").split("\r\n")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep:
            raise ValueError("bad header line")
        headers.append((name.strip(), value.strip()))
    return lines[0], headers


def header(headers, name):
    return ", ".join(v for k, v in headers if k.lower() == name)


def credentials(headers):
    scheme, _, value = header(headers, "proxy-authorization").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, _, password = base64.b64decode(value.strip(), validate=True).decode("utf-8", "replace").partition(":")
    except ValueError:
        return None
    return user, password


def content_length(headers):
    values = {v.strip() for v in header(headers, "content-length").split(",") if v.strip()}
    if not values:
        return None
    if len(values) != 1 or not next(iter(values)).isdigit():
        raise ValueError("bad Content-Length")
    return int(next(iter(values)))


def is_chunked(headers):
    return "chunked" in header(headers, "transfer-encoding").lower()


def response(code, reason, text, *extra, close=False):
    body = (text + "\n").encode()
    lines = [f"HTTP/1.1 {code} {reason}", "Content-Type: text/plain", f"Content-Length: {len(body)}", *extra]
    if close:
        lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


async def send(writer, data, slow_rate=0):
    """Write data; with slow_rate, in small pieces at about that many bytes per second."""
    if not slow_rate:
        writer.write(data)
        await writer.drain()
        return
    step = max(1, slow_rate // 10)
    for i in range(0, len(data), step):
        writer.write(data[i:i + step])
        await writer.drain()
        await asyncio.sleep(0.1)


async def read_chunked(reader):
    """Yield a chunked body exactly as it arrives, up to and including the last chunk."""
    while True:
        line = await reader.readuntil(b"\r\n")
        size = int(line.split(b";")[0].strip(), 16)
        yield line
        if size == 0:
            break
        left = size + 2
        while left:
            data = await reader.read(min(left, 65536))
            if not data:
                raise asyncio.IncompleteReadError(b"", left)
            left -= len(data)
            yield data
    while True:  # trailers, ending with an empty line
        line = await reader.readuntil(b"\r\n")
        yield line
        if line == b"\r\n":
            return


async def read_exactly(reader, length):
    while length:
        data = await reader.read(min(length, 65536))
        if not data:
            raise asyncio.IncompleteReadError(b"", length)
        length -= len(data)
        yield data


class BrokenProxy:
    def __init__(self, options):
        self.options = options
        self.numbers = itertools.count(1)

    async def handle(self, reader, writer):
        number = next(self.numbers)
        started, requests = time.monotonic(), 0
        peer = writer.get_extra_info("peername") or ("?", 0)
        log(number, f"opened by {peer[0]}:{peer[1]}")
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError:
                    break
                requests += 1
                if not await self.request(number, requests, head, reader, writer):
                    break
        except asyncio.LimitOverrunError:
            log(number, "request head too large, closing")
        except (ConnectionError, asyncio.IncompleteReadError):
            log(number, "connection broke")
        except (ValueError, OSError) as error:
            log(number, f"error: {type(error).__name__}")
        finally:
            writer.close()
            log(number, f"closed after {requests} request(s), {time.monotonic() - started:.1f}s")

    async def request(self, number, index, head, reader, writer):
        """Deal with one request. True means the connection can take another one."""
        line, headers = parse_head(head)
        method, target, version = line.split(" ", 2)
        tunnel = method == "CONNECT"
        url = urlsplit("//" + target if tunnel else target)
        if not url.hostname or (not tunnel and url.scheme not in ("http", "https")):
            log(number, f"request {index}: not a proxy request -> 400")
            await send(writer, response(400, "Bad Request", "This is a proxy. Set it as your client's proxy.", close=True))
            return False
        port = url.port or (443 if tunnel or url.scheme == "https" else 80)
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        # Never log the query string, userinfo or headers: they can hold secrets.
        shown = f"{host}:{port}" if tunnel else f"{url.scheme}://{host}:{port}{url.path or '/'}{'?...' if url.query else ''}"

        login = credentials(headers)
        if login is None:
            mode = None if self.options.require_login else "ok"
            who = "no login"
        elif login[0] in MODES:
            mode = login[0]
            who = f"mode={mode}"
        else:
            mode = "unknown"
            who = "unknown username (not shown)"

        def note(result):
            log(number, f"request {index}: {method} {shown}  {who} -> {result}")

        length = content_length(headers)
        chunked = is_chunked(headers)
        if chunked and length is not None:
            raise ValueError("both Content-Length and chunked")
        has_body = not tunnel and (chunked or bool(length))
        waits_for_continue = has_body and "100-continue" in header(headers, "expect").lower()
        keep = version == "HTTP/1.1" and "close" not in (header(headers, "connection") + header(headers, "proxy-connection")).lower()

        async def refuse(code, reason, text, *extra):
            stay = keep and not waits_for_continue
            if has_body and stay:  # read the body so the next request starts in the right place
                async for _ in (read_chunked(reader) if chunked else read_exactly(reader, length)):
                    pass
            note(f"{code} {reason}")
            await send(writer, response(code, reason, text, *extra, close=not stay))
            return stay

        challenge = 'Proxy-Authenticate: Basic realm="broken-proxy"'
        if mode is None:
            return await refuse(407, "Proxy Authentication Required", "Send a mode name as the proxy username.", challenge)
        if mode == "unknown":
            return await refuse(400, "Bad Request", "Unknown mode. Use one of: " + ", ".join(MODES))
        if mode == "login" and login[1] != LOGIN_PASSWORD:
            return await refuse(407, "Proxy Authentication Required", "Wrong test password.", challenge)
        if mode in FAILURES:
            code, reason = FAILURES[mode]
            extra = [challenge] if code == 407 else ["Retry-After: 1"] if code in (429, 503) else []
            return await refuse(code, reason, f"broken-proxy: {code} made on purpose", *extra)
        if mode == "drop":
            note("closed without an answer")
            return False
        if mode == "hang":
            note("no answer (hang)")
            await self.hang(number, reader)
            return False

        rate = 0
        if mode == "slow":
            log(number, f"slow: waiting {self.options.slow_wait:g}s, then about {self.options.slow_rate} bytes/s")
            await asyncio.sleep(self.options.slow_wait)
            rate = self.options.slow_rate

        try:
            if tunnel:
                await self.tunnel(number, note, url.hostname, port, mode, rate, reader, writer)
                return False
            if url.scheme == "https":
                return await refuse(400, "Bad Request",
                                    "Your client sent an https URL without CONNECT, so the proxy would see it unencrypted. "
                                    "broken-proxy does not forward that.")
            if waits_for_continue:
                await send(writer, b"HTTP/1.1 100 Continue\r\n\r\n")
            body = (read_chunked(reader) if chunked else read_exactly(reader, length)) if has_body else None
            return await self.forward(note, method, url, port, headers, body, mode, rate, writer) and keep
        except Unreachable:
            note("502: could not reach the destination (a real error, not the mode)")
            await send(writer, response(502, "Bad Gateway", "broken-proxy could not reach the destination", close=True))
            return False

    async def hang(self, number, reader):
        started = time.monotonic()
        try:
            while True:
                left = self.options.hang_max - (time.monotonic() - started)
                if not await asyncio.wait_for(reader.read(65536), max(left, 0)):
                    break
        except asyncio.TimeoutError:
            log(number, f"hang: giving up after {self.options.hang_max:g}s")
            return
        except ConnectionError:
            pass
        log(number, f"hang: client gave up after {time.monotonic() - started:.1f}s")

    async def connect(self, host, port):
        try:
            return await asyncio.wait_for(asyncio.open_connection(host, port, limit=MAX_HEAD), 20)
        except (OSError, asyncio.TimeoutError, UnicodeError) as error:
            raise Unreachable from error

    async def tunnel(self, number, note, host, port, mode, rate, reader, writer):
        far_reader, far_writer = await self.connect(host, port)
        counts = {"up": 0, "down": 0}
        cut_at = self.options.cut_after if mode == "cut" else None

        async def pump(source, sink, way):
            while data := await source.read(16384):
                if way == "down" and cut_at is not None and counts[way] + len(data) >= cut_at:
                    data = data[:cut_at - counts[way]]
                    counts[way] += len(data)
                    await send(sink, data)
                    log(number, f"cut: closed the tunnel after {counts[way]} bytes from the server")
                    return True
                counts[way] += len(data)
                await send(sink, data, rate if way == "down" else 0)
            if sink.can_write_eof():
                sink.write_eof()
            return False

        note("200, tunnel open")
        try:
            await send(writer, b"HTTP/1.1 200 Connection established\r\n\r\n")
            pending = {asyncio.create_task(pump(reader, far_writer, "up")),
                       asyncio.create_task(pump(far_reader, writer, "down"))}
            stop = False
            while pending and not stop:
                # once one direction has ended, give the other one a few seconds
                done, pending = await asyncio.wait(pending, timeout=10 if len(pending) == 1 else None,
                                                   return_when=asyncio.FIRST_COMPLETED)
                stop = not done or any(t.exception() is not None or t.result() for t in done)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            far_writer.close()
            log(number, f"tunnel closed: {counts['up']} bytes to the server, {counts['down']} bytes back")
            if cut_at is not None and counts["down"] < cut_at:
                log(number, f"cut: nothing was cut, the server sent less than {cut_at} bytes (see --cut-after)")

    async def forward(self, note, method, url, port, headers, body, mode, rate, writer):
        """Plain http: send one request on, pass the answer back. True if the client can reuse the connection."""
        far_reader, far_writer = await self.connect(url.hostname, port)
        try:
            named = {t.strip().lower() for t in header(headers, "connection").split(",")}
            path = (url.path or "/") + ("?" + url.query if url.query else "")
            lines = [f"{method} {path} HTTP/1.1"]
            if not header(headers, "host"):
                lines.append(f"Host: {url.netloc.rpartition('@')[2]}")
            lines += [f"{k}: {v}" for k, v in headers if k.lower() not in HOP_BY_HOP | named]
            lines.append("Connection: close")
            far_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            if body:
                async for data in body:
                    far_writer.write(data)
                    await far_writer.drain()
            await far_writer.drain()

            try:
                while True:
                    status, answer = parse_head(await far_reader.readuntil(b"\r\n\r\n"))
                    code = int(status.split()[1])
                    if code >= 200:
                        break
                length = content_length(answer)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError, IndexError) as error:
                raise Unreachable from error
            chunked = is_chunked(answer)
            empty = method == "HEAD" or code in (204, 304)
            framed = empty or chunked or length is not None
            lines = [status] + [f"{k}: {v}" for k, v in answer
                                if k.lower() not in ("connection", "proxy-connection", "keep-alive")]
            if not framed:
                lines.append("Connection: close")
            await send(writer, ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"), rate)

            if mode == "cut":
                if empty or length == 0:
                    note(f"{code}, cut: nothing to cut, the answer has no body")
                    return True
                if length is not None and not chunked:
                    sent = length // 2
                    async for data in read_exactly(far_reader, sent):
                        await send(writer, data)
                    note(f"{code}, cut: sent {sent} of {length} body bytes, then closed")
                else:
                    data = await far_reader.read(65536)
                    await send(writer, data[:len(data) // 2])
                    warning = "" if chunked else " (no length header, so the client may not notice)"
                    note(f"{code}, cut: sent {len(data) // 2} body bytes, then closed{warning}")
                return False

            note(str(code))
            if not empty:
                if chunked:
                    async for data in read_chunked(far_reader):
                        await send(writer, data, rate)
                elif length is not None:
                    async for data in read_exactly(far_reader, length):
                        await send(writer, data, rate)
                else:
                    while data := await far_reader.read(65536):
                        await send(writer, data, rate)
            return framed
        finally:
            far_writer.close()


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(options):
    server = await asyncio.start_server(BrokenProxy(options).handle, options.host, options.port, limit=MAX_HEAD)
    port = server.sockets[0].getsockname()[1]
    shown = f"[{options.host}]" if ":" in options.host else options.host
    if not is_loopback(options.host):
        print(f"WARNING: listening on {options.host or 'every address'}, not only on this computer. Anyone who can reach this "
              "port can use it as an open proxy, and the test login is public. Stop it unless you meant this.",
              file=sys.stderr, flush=True)
    print(f"listening on http://{shown}:{port}   (Ctrl+C to stop)")
    print("The proxy username picks the mode, any password:  http://fail-407:x@" + f"{shown}:{port}")
    for name, text in MODES.items():
        print(f"  {name:<9} {text}")
    print(flush=True)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="A local HTTP proxy that fails on purpose.")
    parser.add_argument("--port", type=int, default=8899, help="default 8899; 0 picks a free port")
    parser.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 (only this computer)")
    parser.add_argument("--require-login", action="store_true",
                        help="answer 407 to requests without a login (for clients that only log in after a 407)")
    parser.add_argument("--slow-wait", type=float, default=5, help="slow: seconds before answering (default 5)")
    parser.add_argument("--slow-rate", type=int, default=10000, help="slow: bytes per second (default 10000)")
    parser.add_argument("--cut-after", type=int, default=16384,
                        help="cut over https: close after this many bytes from the server (default 16384)")
    parser.add_argument("--hang-max", type=float, default=600, help="hang: close after this many seconds (default 600)")
    options = parser.parse_args()
    if options.slow_rate < 1 or options.cut_after < 0:
        parser.error("--slow-rate must be at least 1 and --cut-after not negative")
    try:
        asyncio.run(serve(options))
    except KeyboardInterrupt:
        pass
    except OSError as error:
        sys.exit(f"cannot listen on {options.host}:{options.port}: {error}")


if __name__ == "__main__":
    main()

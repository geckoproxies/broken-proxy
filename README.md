# broken-proxy

A small HTTP proxy for your own computer that fails on purpose, so you can see what your script does when a proxy goes wrong. One Python file, standard library only, Python 3.10 or newer.

```
python broken_proxy.py
```

The proxy username picks the failure (the password can be anything), so one running proxy shows them all:

```
curl -x http://fail-407:x@127.0.0.1:8899 https://example.com
curl -x http://hang:x@127.0.0.1:8899 --max-time 5 https://example.com
```

## Modes

| Username | What the proxy does |
|---|---|
| `ok` | forwards normally (also what happens with no login) |
| `fail-407`, `fail-403`, `fail-429`, `fail-502`, `fail-503`, `fail-504` | answers with that status; 429 and 503 carry `Retry-After: 1` |
| `hang` | reads the request and never answers (gives up after 10 minutes) |
| `drop` | closes the connection without an answer |
| `cut` | closes the connection partway through the download |
| `slow` | waits 5 seconds, then forwards at about 10,000 bytes a second |
| `login` | forwards only with the password `secret`, otherwise 407 |

Options: `--port`, `--require-login`, `--slow-wait`, `--slow-rate`, `--cut-after`, `--hang-max`, `--host`.

Some clients send their login only after the proxy has asked for it. Start with `--require-login` for those: a request without a login then gets 407, and the retry carries the mode name.

## What you see

One line per connection and per request, so you can tell whether your client reused a connection or tried again:

```
03:32:47  conn 10  opened by 127.0.0.1:53098
03:32:47  conn 10  request 1: CONNECT 127.0.0.1:53079  mode=fail-503 -> 503 Service Unavailable
03:32:47  conn 10  closed after 1 request(s), 0.0s
```

Passwords, headers and query strings are not logged. A username that is not a mode name is not logged either. Paths of plain http requests are logged.

## What the tested clients reported

Tested on 28 December 2026 on Windows 11 against a local test site with a 100,000 byte download and a self-signed certificate (certificate checks off). Client timeout 2.5 seconds; the proxy ran with `--slow-wait 1 --slow-rate 400000`. Other versions, systems and TLS libraries may word errors differently. The proxy's own tests also pass on Ubuntu with Python 3.14. Long messages are shortened.

Versions: curl 8.23.0 (the Windows one, Schannel), requests 2.34.2 and httpx 0.29.0 on Python 3.12.0, axios 1.23.0 (built-in `proxy` option) and undici 8.14.1 (`ProxyAgent`, `request`) on Node 24.19.0.

### https URL (the client sends CONNECT)

| Mode | curl (exit code) | requests | httpx | axios | undici |
|---|---|---|---|---|---|
| ok | 0, 200 | 200 | 200 | 200 | 200 |
| fail-407, 403, 429, 502, 503, 504 | 7, `CONNECT tunnel failed, response N` | `ProxyError` ... `Tunnel connection failed: N` | `ProxyError: N <reason>` | `AxiosError`, `response.status` N (`ERR_BAD_REQUEST` for 4xx, `ERR_BAD_RESPONSE` for 5xx) | `UND_ERR_ABORTED`, `Proxy response (N) !== 200 when HTTP Tunneling` |
| hang | 28, `Connection timed out` | `ReadTimeout` | `ReadTimeout` | **its `timeout` did not fire** | `TimeoutError` (from `AbortSignal.timeout`) |
| drop | 56, `Proxy CONNECT aborted` | `ConnectionError`, `RemoteDisconnected` (not `ProxyError`) | `RemoteProtocolError` | **its `timeout` did not fire, no error** | `UND_ERR_PRX_CONN` |
| cut | 56, `server closed abruptly (missing close_notify)` | `ChunkedEncodingError`, `IncompleteRead` | `RemoteProtocolError`, incomplete body | `ERR_BAD_RESPONSE`, `stream has been aborted` | `UND_ERR_SOCKET` |
| slow | 0, 200 | 200 | 200 | 200 | 200 |
| login (right password) | 0, 200 | 200 | 200 | 200 | 200 |

About axios: with `hang` and `drop` on an https URL, `timeout: 2500` produced nothing, neither after 12 seconds in a separate check nor until the test gave up. Passing `signal: AbortSignal.timeout(...)` as well ended the request with `CanceledError`. `https-proxy-agent` 5.0.1 with `proxy: false` behaved the same way for both.

### http URL (the client sends the request to the proxy)

| Mode | curl (exit code) | requests | httpx | axios | undici |
|---|---|---|---|---|---|
| ok | 0, 200 | 200 | 200 | 200 | 200 |
| fail-407 | **0**, status 407 | **no exception**, status 407 | **no exception**, status 407 | `AxiosError`, status 407 | throws `UND_ERR_INVALID_ARG`, `Proxy Authentication Required (407)` |
| fail-403, 429, 502, 503, 504 | **0**, status N | **no exception**, status N | **no exception**, status N | `AxiosError`, status N | **no exception**, status N |
| hang | 28, `Operation timed out` | `ReadTimeout` | `ReadTimeout` | `ECONNABORTED`, `timeout of 2500ms exceeded` | `TimeoutError` (from `AbortSignal.timeout`) |
| drop | 52, `Empty reply from server` | `ProxyError`, `RemoteDisconnected` | `RemoteProtocolError` | `ECONNRESET`, `socket hang up` | `UND_ERR_SOCKET` |
| cut | 18, `end of response with 50000 bytes missing` | `ChunkedEncodingError`, `IncompleteRead` | `RemoteProtocolError`, incomplete body | `ERR_BAD_RESPONSE`, `stream has been aborted` | `UND_ERR_SOCKET` |
| slow | 0, 200 | 200 | 200 | 200 | 200 |
| login (right password) | 0, 200 | 200 | 200 | 200 | 200 |

### More clients, https URL

Tested on 29 December 2026 with a client timeout of 30 seconds, and with `--require-login` for Git, Java `HttpClient` and C#: they ask once without a login first.

| Client | drop | hang |
|---|---|---|
| Git 2.56.1 | `Proxy CONNECT aborted` | no timeout of its own, still waiting after 60 s |
| aiohttp 3.14.5 | `ServerDisconnectedError` | `TimeoutError` |
| Java 25 `HttpClient` | `IOException`, `HTTP/1.1 header parser received no bytes` | `HttpConnectTimeoutException` |
| Java OkHttp 5.5.1 | `IOException`, `unexpected end of stream` | `SocketTimeoutException` |
| Go 1.27.5 | `unexpected EOF` | `context deadline exceeded (Client.Timeout exceeded while awaiting headers)` |
| .NET 10 `HttpClient` | `HttpRequestException`, `The response ended prematurely` | `TaskCanceledException` |
| Ruby 4.1.0 `Net::HTTP` | `EOFError` | `Net::ReadTimeout` |
| Rust reqwest 0.13.5 | `TunnelUnexpectedEof` | `TimedOut` |
| **Node.js 24.19 `fetch` with `--use-env-proxy`** | **no error, connects again without end** | `TimeoutError` (from `AbortSignal.timeout`) |

The last line is worth a look if you use `NODE_USE_ENV_PROXY=1` or `--use-env-proxy`. With `drop`, one `fetch` opened 225,132 connections in 90 seconds on one computer. `AbortSignal.timeout()` ended the request, but new connections kept coming until the process was closed. `https.get` in the same Node.js version and `ProxyAgent` or `EnvHttpProxyAgent` from the undici 8.14.1 package tried once and reported an error. Try it yourself, and stop it with Ctrl+C:

```
HTTPS_PROXY=http://drop:x@127.0.0.1:8899 node --use-env-proxy -e "fetch('https://example.com')"
```

### Retries and reuse

With the settings above, the clients of the first two tables sent one request to each failing mode: none retried by itself.

Two requests in a row with `ok`, connections opened to the proxy:

| | curl (two URLs in one command) | requests `Session` | httpx `Client` | axios | undici |
|---|---|---|---|---|---|
| http | 1 | 1 | 1 | 1 | 1 |
| https | 1 | 1 | 1 | 2 | 1 |

The Node tests paused 0.2 seconds between the two requests. Without a pause undici opened 2 connections. The axios result was with an `https.Agent` that has `keepAlive: true`.

## Run the tests

```
python test_broken_proxy.py
python clients/report.py curl
```

The first needs only Python (and `openssl` for the https tests, which are skipped without it). The second prints what one client reports: `curl`, `requests`, `httpx`, `axios`, `axios-agent` or `undici`. Install what it uses first (`pip install requests httpx`, or `npm install axios undici https-proxy-agent` in this folder). Set `CURL` to test a particular curl.

## Limits

- HTTP proxy only. No SOCKS.
- Inside an https tunnel the proxy sees only encrypted bytes. It cannot send a status code there, and you see one log line per tunnel, not one per request. A reused tunnel shows up as no new `conn` line.
- `cut` on https closes after 16,384 bytes from the server, handshake included, not at half. A smaller answer is not cut, and the log says so. Change it with `--cut-after`.
- `cut` on plain http sends half of a body with a known length. For a chunked answer it sends half of the first piece read.
- An `https://` URL sent without CONNECT gets a 400 and is not forwarded.
- No WebSocket upgrade over plain http.
- It listens on 127.0.0.1 only. With `--host` anyone who can reach the port can use it as an open proxy.
- It is a test tool, not a proxy for real traffic.

## Licence

MIT. Made by GeckoProxies, a proxy shop, with the help of an AI assistant (Claude); what the error codes mean with a real proxy is in [our notes on proxy error codes](https://geckoproxies.com/blog/proxy-error-codes).

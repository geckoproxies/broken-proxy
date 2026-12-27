"""Run one real client through every mode and print what it reported.

    python clients/report.py curl|requests|httpx|axios|axios-agent|undici

Needs for requests / httpx: pip install requests httpx
Needs for node clients:     npm install axios undici https-proxy-agent   (NODE_PATH or a node_modules above this folder)
"""
import json
import os
import shutil
import subprocess
import sys
import time
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import test_site  # noqa: E402
from test_broken_proxy import Proxy  # noqa: E402

MODES = ["ok", "fail-407", "fail-403", "fail-429", "fail-502", "fail-503", "fail-504", "hang", "drop", "cut", "slow", "login"]
TIMEOUT = 2.5
CURL = os.environ.get("CURL") or shutil.which("curl")


def url_for(port, mode):
    password = "secret" if mode == "login" else "x"
    return f"http://{mode}:{password}@127.0.0.1:{port}"


def short(error):
    text = " ".join(str(error).split())
    return f"{type(error).__name__}: {text}"[:200]


def curl(proxy, url, times=1):
    command = [CURL, "-sS", "-k", "--max-time", str(TIMEOUT), "--noproxy", "", "-x", proxy,
               "-w", "%{http_code} %{http_connect} %{size_download}\\n"]
    for _ in range(times):
        command += ["-o", os.devnull, url]
    done = subprocess.run(command, capture_output=True, text=True, timeout=20)
    status, connect, size = done.stdout.split()[:3]
    if done.returncode:
        return f"exit {done.returncode}: {done.stderr.strip()} [code {status}, connect {connect}, {size} bytes]"
    return f"exit 0, status {status}, {size} bytes"


def with_requests(proxy, url, times=1):
    import requests
    session = requests.Session()
    session.trust_env = False
    try:
        for _ in range(times):
            answer = session.get(url, proxies={"http": proxy, "https": proxy}, timeout=TIMEOUT, verify=False)
        return f"status {answer.status_code}, {len(answer.content)} bytes"
    except Exception as error:
        return short(error)


def with_httpx(proxy, url, times=1):
    import httpx
    try:
        with httpx.Client(proxy=proxy, verify=False, timeout=TIMEOUT, trust_env=False) as client:
            for _ in range(times):
                answer = client.get(url)
            return f"status {answer.status_code}, {len(answer.content)} bytes"
    except Exception as error:
        return short(error)


def version(name):
    if name == "curl":
        return subprocess.run([CURL, "--version"], capture_output=True, text=True).stdout.split("\n")[0]
    if name in ("requests", "httpx"):
        return f"{name} {__import__(name).__version__}, Python {sys.version.split()[0]}"
    return ""


def main(name):
    warnings.filterwarnings("ignore")
    site = test_site.start()
    proxy = Proxy("--slow-wait", "1", "--slow-rate", "400000")
    try:
        print(version(name))
        node_env = dict(os.environ)
        if name == "axios-agent":  # https-proxy-agent 5 gets no per-request TLS options from axios
            node_env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"

        def one(job):
            if name in ("curl", "requests", "httpx"):
                call = {"curl": curl, "requests": with_requests, "httpx": with_httpx}[name]
                return call(job["proxy"], job["url"], job["times"])
            run = subprocess.run(["node", os.path.join(HERE, "node_client.mjs"), name, str(int(TIMEOUT * 1000))],
                                 input=json.dumps(job), capture_output=True, env=node_env, text=True, encoding="utf-8", timeout=25)
            return run.stdout.strip() or short(RuntimeError(run.stderr))

        def seen(job):
            before = len(proxy.log)
            started = time.monotonic()
            result = one(job)
            took = time.monotonic() - started
            time.sleep(0.05)
            lines = proxy.log[before:]
            methods = [line.split(": ", 1)[1].split()[0] for line in lines if " request " in line]
            return result, f"{sum('opened by' in x for x in lines)} conn, {'+'.join(methods) or 'none'}, {took:.1f}s"

        for scheme, base in site.items():
            if name == "axios-agent" and scheme == "http":
                continue
            for mode in MODES:
                job = {"mode": mode, "proxy": url_for(proxy.port, mode), "url": base + "/big", "times": 1}
                result, info = seen(job)
                print(f"{scheme} {mode:<9} [{info}] {result}", flush=True)
            for mode in ("ok",):
                job = {"mode": mode, "proxy": url_for(proxy.port, mode), "url": base + "/", "times": 2}
                result, info = seen(job)
                print(f"{scheme} two requests, {mode} [{info}] {result}", flush=True)
    finally:
        proxy.stop()
    print("--- proxy log (last 12 lines) ---")
    print("\n".join(proxy.log[-12:]))


if __name__ == "__main__":
    main(sys.argv[1])

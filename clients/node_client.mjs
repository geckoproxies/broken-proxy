// Called by report.py: reads jobs from stdin, prints one line per job.
import { createRequire } from "node:module";

// looks for packages from the current folder, then from NODE_PATH
const require = createRequire(process.cwd() + "/x.js");
const [client, timeoutText] = process.argv.slice(2);
const timeout = Number(timeoutText);
let input = "";
for await (const part of process.stdin) input += part;

const describe = (e) => {
  const parts = [`${e.name}`, e.code, e.message].filter(Boolean);
  if (e.response) parts.push(`(response status ${e.response.status})`);
  if (e.cause) parts.push(`cause: ${[e.cause.name, e.cause.code, e.cause.message].filter(Boolean).join(" ")}`);
  return parts.join(" ").replace(/\s+/g, " ").slice(0, 220);
};

async function run(job) {
  const proxy = new URL(job.proxy);
  if (client === "undici") {
    const { ProxyAgent, request } = require("undici");
    const agent = new ProxyAgent({ uri: job.proxy, requestTls: { rejectUnauthorized: false } });
    try {
      let text;
      for (let i = 0; i < job.times; i++) {
        if (i) await new Promise((r) => setTimeout(r, 200)); // let the client put the connection back
        const res = await request(job.url, { dispatcher: agent, signal: AbortSignal.timeout(timeout) });
        const body = await res.body.arrayBuffer();
        text = `status ${res.statusCode}, ${body.byteLength} bytes`;
      }
      return text;
    } finally {
      agent.destroy().catch(() => {});
    }
  }
  const axios = require("axios");
  const https = require("node:https");
  // The signal is a backstop: if the error is CanceledError, axios' own timeout did not fire.
  const options = { timeout, responseType: "arraybuffer" };
  if (client === "axios-agent") {
    const agentModule = require("https-proxy-agent");
    const HttpsProxyAgent = agentModule.HttpsProxyAgent ?? agentModule;
    options.proxy = false;
    if (job.url.startsWith("https:")) {
      options.httpsAgent = new HttpsProxyAgent({
        host: proxy.hostname, port: proxy.port, auth: `${proxy.username}:${proxy.password}`, rejectUnauthorized: false,
      });
    }
  } else {
    options.proxy = { protocol: "http", host: proxy.hostname, port: Number(proxy.port),
      auth: { username: proxy.username, password: proxy.password } };
    options.httpsAgent = new https.Agent({ rejectUnauthorized: false, keepAlive: true });
  }
  let text;
  for (let i = 0; i < job.times; i++) {
        if (i) await new Promise((r) => setTimeout(r, 200)); // let the client put the connection back
    const res = await axios.get(job.url, { ...options, signal: AbortSignal.timeout(timeout * 3) });
    text = `status ${res.status}, ${res.data.length} bytes`;
  }
  return text;
}

const job = JSON.parse(input);
// without this timer Node would quit silently while a promise is still unsettled
setTimeout(() => { console.log("still no result and no error after 15 s"); process.exit(0); }, 15000);
try { console.log(await run(job)); } catch (e) { console.log(describe(e)); }
process.exit(0);

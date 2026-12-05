/**
 * 本地 HTTPS 反向代理：把 https://127.0.0.1:8443/api/v1/* 转发到 http://127.0.0.1:8000/api/v1/*
 *
 * 桌面端只接受 HTTPS（并要求路径以 /api/v1 结尾），本地后端是 http，所以用它桥一下。
 *
 * 用法：
 *   node scripts/https-proxy.mjs
 * 校验：
 *   curl -k https://127.0.0.1:8443/api/v1/org/context -H "Authorization: Bearer <token>"
 */
import { createServer } from "node:https";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.PROXY_PORT || 8443);
const TARGET = process.env.PROXY_TARGET || "http://127.0.0.1:8000";

const server = createServer(
  {
    key: readFileSync(join(here, "..", ".certs", "key.pem")),
    cert: readFileSync(join(here, "..", ".certs", "cert.pem")),
  },
  async (request, response) => {
    const url = new URL(request.url, TARGET);
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = chunks.length ? Buffer.concat(chunks) : undefined;

    try {
      const upstream = await fetch(url, {
        method: request.method,
        headers: Object.fromEntries(
          Object.entries(request.headers).filter(
            ([key]) => !["host", "connection", "content-length"].includes(key.toLowerCase()),
          ),
        ),
        body: ["GET", "HEAD"].includes(request.method || "GET") ? undefined : body,
        redirect: "manual",
      });
      response.writeHead(upstream.status, Object.fromEntries(upstream.headers));
      response.end(Buffer.from(await upstream.arrayBuffer()));
    } catch (error) {
      response.writeHead(502, { "content-type": "application/json" });
      response.end(JSON.stringify({ detail: "代理转发失败：" + String(error) }));
    }
  },
);

server.on("error", (error) => {
  if (error.code === "EADDRINUSE") {
    console.error(
      `端口 ${PORT} 已被占用，代理可能已经在运行。\n` +
        "  1) 先确认：curl -k https://127.0.0.1:" + PORT + "/api/v1/expert-market （返回 401 即为正常）\n" +
        "  2) 要自己接管：netstat -ano | findstr :" + PORT + " 找到 PID，再 taskkill /PID <PID> /F\n" +
        "  3) 或换个端口：PROXY_PORT=8444 node scripts/https-proxy.mjs",
    );
    process.exit(1);
  }
  console.error("代理启动失败：", error.message);
  process.exit(1);
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`HTTPS 代理已启动：https://127.0.0.1:${PORT}/api/v1  ->  ${TARGET}/api/v1`);
});

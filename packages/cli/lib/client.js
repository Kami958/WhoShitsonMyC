/**
 * 轻量零依赖本地 HTTP + SSE 客户端（基于 Node 内置 node:http）。
 *
 * 使用 node:http 而非内置 fetch（Undici），以规避 Undici 全局 300s headersTimeout 硬顶，
 * 完整匹配 15–600s 可配置的桌面确认弹窗及首次双重确认链路。
 */

import http from "node:http";

export class BackendHttpError extends Error {
  constructor(code, message, { status = 500, details = null } = {}) {
    super(message || code);
    this.name = "BackendHttpError";
    this.code = code || "HTTP_ERROR";
    this.status = status;
    this.details = details;
  }
}

export const TERMINAL_STREAM_EVENTS = new Set([
  "scan-done",
  "scan-cancelled",
  "scan-error",
  "delete-done",
  "migrate-dir-done",
  "migrate-dir-restore-done",
  "link-find-done",
  "mft-proc-test-done",
  "mft-proc-test-error",
  "mft-proc-test-cancelled",
  "settings-applied",
  "task-finished",
  "task-cancelled",
  "task-failed",
]);

const NETWORK_ERROR_CODES = new Set([
  "ECONNRESET",
  "ECONNREFUSED",
  "EPIPE",
  "UND_ERR_SOCKET",
  "UND_ERR_CLOSED",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
]);

function makeAbortError(message = "The operation was aborted") {
  const err = new Error(message);
  err.name = "AbortError";
  return err;
}

function classifyNetworkError(err, lang = "zh") {
  if (!err || err instanceof BackendHttpError) return null;
  const causeCode = String((err.cause && err.cause.code) || err.code || "").trim().toUpperCase();
  const rawMsg = String(err.message || "");
  const causeMsg = String((err.cause && err.cause.message) || "");
  const isNet =
    (causeCode && NETWORK_ERROR_CODES.has(causeCode)) ||
    /fetch failed|socket hang up|socket|econnreset|econnrefused|epipe|other side closed/i.test(`${rawMsg} ${causeMsg}`);
  if (!isNet) return null;
  const msg =
    lang === "en"
      ? "Connection to the WhoShitsOnMyC backend was lost (the backend may have been closed or restarted). Running a wsmc command again will automatically restart it; use 'wsmc --no-start status' to check without starting."
      : "与 WhoShitsOnMyC 后台的连接已中断（后台可能已被手动关闭或重启）。再次运行 wsmc 命令将自动重新拉起后台；如需仅检查后台是否在线，请运行 wsmc --no-start status。";
  return new BackendHttpError("BACKEND_DISCONNECTED", msg, {
    status: 0,
    details: { reason: causeCode || "connection_lost" },
  });
}

function checkBusinessError(parsed, status, { allowBusinessFalse = false } = {}) {
  if (
    !allowBusinessFalse &&
    parsed &&
    parsed.data &&
    typeof parsed.data === "object" &&
    !Array.isArray(parsed.data) &&
    (parsed.data.error || parsed.data.ok === false)
  ) {
    const d = parsed.data;
    throw new BackendHttpError(
      String(d.code || "ACTION_FAILED"),
      String(d.error || d.message || "Operation failed"),
      { status, details: d }
    );
  }
}

export class BackendClient {
  // 默认总超时 1260s（1260000ms），覆盖首次调用「风险确认 + 高危确认」双窗最大 2×600s + 余量
  constructor(port, { lang = "zh", source = "cli", timeoutMs = 1260000 } = {}) {
    this.port = Number(port);
    this.baseUrl = `http://127.0.0.1:${this.port}`;
    this.lang = lang === "en" ? "en" : "zh";
    this.source = source || "cli";
    this.timeoutMs = timeoutMs;
  }

  _headers(extra = {}) {
    return {
      "Content-Type": "application/json",
      "X-Wsmc-Source": this.source,
      "X-Wsmc-Lang": this.lang,
      ...extra,
    };
  }

  async requestJson(method, apiPath, body = undefined, { signal, timeoutMs, allowBusinessFalse = false, headers = {} } = {}) {
    const ms = timeoutMs ?? this.timeoutMs;
    const payloadStr = body !== undefined && method !== "GET" ? JSON.stringify(body) : "";
    const reqHeaders = this._headers(headers);
    if (payloadStr) {
      reqHeaders["Content-Length"] = String(Buffer.byteLength(payloadStr, "utf8"));
    }

    const { status, rawText } = await new Promise((resolve, reject) => {
      if (signal && signal.aborted) {
        reject(makeAbortError());
        return;
      }
      let settled = false;
      let timedOut = false;
      const done = (fn, val) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        if (signal) signal.removeEventListener("abort", onAbort);
        fn(val);
      };

      const req = http.request(
        {
          hostname: "127.0.0.1",
          port: this.port,
          path: apiPath,
          method,
          headers: reqHeaders,
        },
        (res) => {
          const chunks = [];
          res.on("data", (chunk) => chunks.push(chunk));
          res.on("end", () => {
            if (!res.complete) {
              const err = new Error("socket hang up");
              err.code = "ECONNRESET";
              done(reject, err);
              return;
            }
            done(resolve, {
              status: Number(res.statusCode || 500),
              rawText: Buffer.concat(chunks).toString("utf8"),
            });
          });
          res.on("error", (err) => done(reject, err));
        }
      );

      // 不限制 socket 空闲/响应头超时，总时长由上方 ms 定时器统一控制
      req.setTimeout(0);

      const onAbort = () => {
        const err = makeAbortError();
        req.destroy(err);
        done(reject, err);
      };
      if (signal) {
        signal.addEventListener("abort", onAbort, { once: true });
      }

      const timer =
        ms > 0
          ? setTimeout(() => {
              timedOut = true;
              const err = makeAbortError("Request timed out");
              req.destroy(err);
              done(reject, { __timedOut: true, err });
            }, ms)
          : null;

      req.on("error", (err) => {
        if (timedOut) {
          done(reject, { __timedOut: true, err });
          return;
        }
        done(reject, err);
      });

      if (payloadStr) {
        req.write(payloadStr, "utf8");
      }
      req.end();
    }).catch((err) => {
      if (err && err.__timedOut && !(signal && signal.aborted)) {
        const msg =
          this.lang === "en"
            ? "Timed out waiting for the WhoShitsOnMyC backend. Check for any pending desktop confirmation dialog or run 'wsmc --no-start status'."
            : "等待 WhoShitsOnMyC 后台响应超时，请检查桌面是否有未处理的确认弹窗，或运行 wsmc --no-start status 核对状态。";
        throw new BackendHttpError("REQUEST_TIMEOUT", msg, {
          status: 408,
          details: { timeout_ms: ms },
        });
      }
      if (err instanceof BackendHttpError) throw err;
      if ((signal && signal.aborted) || (err && err.name === "AbortError")) {
        throw err;
      }
      const netErr = classifyNetworkError(err, this.lang);
      if (netErr) throw netErr;
      throw err;
    });

    let parsed = null;
    try {
      parsed = JSON.parse(rawText);
    } catch {
      parsed = null;
    }
    if (status < 200 || status >= 300 || (parsed && parsed.ok === false)) {
      const errObj = (parsed && parsed.error) || {};
      throw new BackendHttpError(
        errObj.code || `HTTP_${status}`,
        errObj.message || `Request failed with HTTP ${status}`,
        { status, details: errObj.details || null }
      );
    }
    checkBusinessError(parsed, status, { allowBusinessFalse });
    return parsed;
  }

  async cmd(action, args = {}, opts = {}) {
    return this.requestJson("POST", `/api/cmd/${action}`, args, opts);
  }

  async getStatus(opts = {}) {
    return this.requestJson("GET", "/api/status", undefined, opts);
  }

  async getHealth(opts = {}) {
    return this.requestJson("GET", "/api/health", undefined, opts);
  }

  async control(endpoint, body = {}, opts = {}) {
    return this.requestJson("POST", `/api/control/${endpoint}`, body, opts);
  }

  /**
   * 发起 SSE 流式长任务请求；断连/AbortController 触发时后端自动精确取消该 task_id。
   */
  async streamPost(apiPath, body = {}, { onEvent, signal } = {}) {
    const payloadStr = JSON.stringify(body ?? {});
    const reqHeaders = this._headers({
      Accept: "text/event-stream",
      "Content-Length": String(Buffer.byteLength(payloadStr, "utf8")),
    });

    try {
      return await new Promise((resolve, reject) => {
        if (signal && signal.aborted) {
          reject(makeAbortError());
          return;
        }
        let settled = false;
        const done = (fn, val) => {
          if (settled) return;
          settled = true;
          if (signal) signal.removeEventListener("abort", onAbort);
          fn(val);
        };

        const req = http.request(
          {
            hostname: "127.0.0.1",
            port: this.port,
            path: apiPath,
            method: "POST",
            headers: reqHeaders,
          },
          (res) => {
            const status = Number(res.statusCode || 500);
            const contentType = String(res.headers["content-type"] || "").toLowerCase();

            if (!contentType.includes("text/event-stream")) {
              const chunks = [];
              res.on("data", (chunk) => chunks.push(chunk));
              res.on("end", () => {
                if (!res.complete) {
                  const err = new Error("socket hang up");
                  err.code = "ECONNRESET";
                  done(reject, err);
                  return;
                }
                const rawText = Buffer.concat(chunks).toString("utf8");
                let parsed = null;
                try {
                  parsed = JSON.parse(rawText);
                } catch {
                  parsed = null;
                }
                if (status < 200 || status >= 300 || (parsed && parsed.ok === false)) {
                  const errObj = (parsed && parsed.error) || {};
                  done(
                    reject,
                    new BackendHttpError(
                      errObj.code || `HTTP_${status}`,
                      errObj.message || `Stream request failed with HTTP ${status}`,
                      { status, details: errObj.details || null }
                    )
                  );
                  return;
                }
                try {
                  checkBusinessError(parsed, status);
                } catch (bizErr) {
                  done(reject, bizErr);
                  return;
                }
                done(resolve, { terminalEvent: "done", receivedTerminal: true, data: parsed ? parsed.data : parsed });
              });
              res.on("error", (err) => done(reject, err));
              return;
            }

            let buf = "";
            let lastEvent = "";
            let lastData = null;
            let receivedTerminal = false;

            const dispatchBlock = (block) => {
              const lines = block.split(/\r?\n/);
              let evName = "message";
              const dataLines = [];
              for (const line of lines) {
                if (!line || line.startsWith(":")) continue;
                if (line.startsWith("event:")) {
                  evName = line.slice(6).trim();
                } else if (line.startsWith("data:")) {
                  dataLines.push(line.slice(5).trim());
                }
              }
              if (!dataLines.length) return;
              const rawData = dataLines.join("\n");
              let parsed = rawData;
              try {
                parsed = JSON.parse(rawData);
              } catch {
                // keep string
              }
              lastEvent = evName;
              lastData = parsed;
              if (TERMINAL_STREAM_EVENTS.has(evName)) {
                receivedTerminal = true;
              }
              if (typeof onEvent === "function") {
                onEvent(evName, parsed);
              }
            };

            res.on("data", (chunk) => {
              buf += chunk.toString("utf8");
              let idx;
              while ((idx = buf.indexOf("\n\n")) !== -1) {
                const block = buf.slice(0, idx);
                buf = buf.slice(idx + 2);
                dispatchBlock(block);
              }
            });
            res.on("end", () => {
              if (!res.complete && !receivedTerminal) {
                const err = new Error("socket hang up");
                err.code = "ECONNRESET";
                done(reject, err);
                return;
              }
              if (buf.trim()) {
                dispatchBlock(buf);
              }
              done(resolve, { terminalEvent: lastEvent, receivedTerminal, data: lastData });
            });
            res.on("error", (err) => done(reject, err));
          }
        );

        req.setTimeout(0);

        const onAbort = () => {
          const err = makeAbortError();
          req.destroy(err);
          done(reject, err);
        };
        if (signal) {
          signal.addEventListener("abort", onAbort, { once: true });
        }

        req.on("error", (err) => done(reject, err));
        req.write(payloadStr, "utf8");
        req.end();
      });
    } catch (err) {
      if (err instanceof BackendHttpError) throw err;
      if ((signal && signal.aborted) || (err && err.name === "AbortError")) {
        throw err;
      }
      const netErr = classifyNetworkError(err, this.lang);
      if (netErr) throw netErr;
      throw err;
    }
  }
}

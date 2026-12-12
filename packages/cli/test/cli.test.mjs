import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { computeGuiActClientTimeoutMs, runCli } from "../lib/commands.js";
import { formatHumanResult, formatTable } from "../lib/format.js";
import { buildHelpJson, displayWidth, renderHelp, resolveHelpTarget } from "../lib/help.js";
import {
  CLI_LAUNCH_FILENAME,
  INSTALL_FILENAME,
  RUNTIME_FILENAME,
  clearCliLaunchState,
  ensureBackend,
  isTaskMatchingLaunchCmd,
  parseAutoStartTaskXml,
  quoteWinArg,
  readCliLaunchState,
  readInstallState,
  readRuntimeState,
  resolveCliLaunchFile,
  resolveInstallFile,
  resolveRuntimeFile,
} from "../lib/discover.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PKG_DIR = path.resolve(__dirname, "..");

function makeTempDir(prefix = "wsmc-cli-test-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function startMockBackend(handler) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        const raw = Buffer.concat(chunks).toString("utf8");
        let body = {};
        if (raw) {
          try {
            body = JSON.parse(raw);
          } catch {
            body = {};
          }
        }
        handler(req, res, body);
      });
    });
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({
        server,
        port: addr.port,
        close: () => new Promise((r) => server.close(() => r())),
      });
    });
  });
}

function captureStreams() {
  let out = "";
  let err = "";
  return {
    stdout: { write: (s) => { out += String(s); } },
    stderr: { write: (s) => { err += String(s); } },
    getOut: () => out,
    getErr: () => err,
  };
}

test("package.json satisfies zero-dependency and naming contract", () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(PKG_DIR, "package.json"), "utf8"));
  assert.equal(pkg.name, "whoshitsonmyc");
  assert.equal(pkg.type, "module");
  assert.equal(pkg.bin.wsmc, "./bin/wsmc.js");
  assert.deepEqual(pkg.dependencies || {}, {});
});

test("discover: connects directly when runtime state is healthy", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            instance_id: "inst-1",
            port: mock.port,
            admin: true,
            app_version: "1.2.1",
            exe_path: "D:\\Tools\\wsmc.exe",
          },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({
        port: mock.port,
        instance_id: "inst-1",
        exe_path: "D:\\Tools\\wsmc.exe",
        admin: true,
      })
    );
    const info = await ensureBackend({ runtimeFile, autoStart: false });
    assert.equal(info.port, mock.port);
    assert.equal(info.instance_id, "inst-1");
    assert.equal(info.admin, true);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover: layered startup uses task when non-admin, default spawn when no task, and elevates on demand", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const installFile = path.join(dir, "WhoShitsOnMyC.install.json");
  const fakeExe = path.join(dir, "wsmc-v1.2.1.exe");
  fs.writeFileSync(fakeExe, "stub");
  fs.writeFileSync(
    installFile,
    JSON.stringify({ exe_path: fakeExe, launch_cmd: [fakeExe], frozen: true })
  );

  let currentAdmin = false;
  let currentInst = "inst-normal";
  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            instance_id: currentInst,
            port: mock.port,
            admin: currentAdmin,
            app_version: "1.2.1",
            exe_path: fakeExe,
          },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    // 场景 1：非管理员终端 + 有免 UAC 计划任务 -> 触发计划任务拉起
    const calls = [];
    const info1 = await ensureBackend({
      runtimeFile,
      installFile,
      hooks: {
        isAdmin: () => false,
        hasAutoStartTask: () => true,
        runAutoStartTask: () => {
          calls.push("task");
          currentAdmin = true;
          currentInst = "inst-task";
          fs.writeFileSync(
            runtimeFile,
            JSON.stringify({ port: mock.port, instance_id: currentInst, admin: true, exe_path: fakeExe })
          );
          return true;
        },
        spawnDetached: () => { calls.push("detached"); },
        spawnElevated: () => { calls.push("elevated"); },
      },
    });
    assert.deepEqual(calls, ["task"]);
    assert.equal(info1.admin, true);

    // 场景 2：非管理员终端 + 无计划任务 -> 默认静默普通权限拉起（不弹 UAC）
    fs.unlinkSync(runtimeFile);
    calls.length = 0;
    const info2 = await ensureBackend({
      runtimeFile,
      installFile,
      hooks: {
        isAdmin: () => false,
        hasAutoStartTask: () => false,
        runAutoStartTask: () => false,
        spawnDetached: (cmd) => {
          calls.push(["detached", cmd]);
          currentAdmin = false;
          currentInst = "inst-user";
          fs.writeFileSync(
            runtimeFile,
            JSON.stringify({ port: mock.port, instance_id: currentInst, admin: false, exe_path: fakeExe })
          );
        },
        spawnElevated: () => { calls.push("elevated"); },
      },
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], "detached");
    assert.equal(info2.admin, false);

    // 场景 3：后台已以普通权限运行，显式 requireAdmin/elevate -> 触发 UAC 提权接管
    calls.length = 0;
    const info3 = await ensureBackend({
      runtimeFile,
      installFile,
      requireAdmin: true,
      hooks: {
        isAdmin: () => false,
        hasAutoStartTask: () => false,
        runAutoStartTask: () => false,
        spawnDetached: () => { calls.push("detached"); },
        spawnElevated: (cmd) => {
          calls.push(["elevated", cmd]);
          currentAdmin = true;
          currentInst = "inst-admin";
          fs.writeFileSync(
            runtimeFile,
            JSON.stringify({ port: mock.port, instance_id: currentInst, admin: true, exe_path: fakeExe })
          );
        },
      },
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], "elevated");
    assert.equal(info3.admin, true);

    // 场景 4：无 runtime、无 install、无 exe -> 返回明确 EXE_NOT_FOUND
    fs.unlinkSync(runtimeFile);
    fs.unlinkSync(installFile);
    await assert.rejects(
      () =>
        ensureBackend({
          runtimeFile,
          installFile,
          hooks: {
            isAdmin: () => false,
            hasAutoStartTask: () => false,
            runAutoStartTask: () => false,
          },
        }),
      (err) => err && err.code === "EXE_NOT_FOUND"
    );
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("commands: routes full backend action set with X-Wsmc-Source=cli and handles danger rejection", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const recorded = [];

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({
      method: req.method,
      url: req.url,
      source: req.headers["x-wsmc-source"],
      body,
    });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-cmd", port: mock.port, admin: true } }));
      return;
    }
    if (req.url === "/api/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { busy: false, active_task: null, runtime: { admin: true, app_version: "1.2.1" } } }));
      return;
    }
    if (req.url === "/api/cmd/compare.delete_path") {
      res.writeHead(403, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: false,
          error: { code: "USER_CANCELLED", message: "用户已在桌面确认窗中取消该高危操作。" },
        })
      );
      return;
    }
    if (req.url === "/api/stream/scan" || req.url.startsWith("/api/stream/cmd/")) {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('event: task-started\ndata: {"task_id":"t-1"}\n\n');
      res.write('event: scan-progress\ndata: {"files":120,"bytes":4096}\n\n');
      res.write('event: scan-done\ndata: {"snapshot":"C:\\\\snaps\\\\s1.dbz","elapsed_s":0.4}\n\n');
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, data: { echoed_url: req.url, echoed_body: body } }));
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-cmd", admin: true, exe_path: "wsmc.exe" })
    );

    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    // 1. status
    let r = await run(["status", "--json"]);
    assert.equal(r.code, 0);
    assert.equal(JSON.parse(r.out).ok, true);

    // 2. scan streaming
    r = await run(["scan", "C:\\Test", "--no-mft", "--json"]);
    assert.equal(r.code, 0);
    const scanJson = JSON.parse(r.out);
    assert.equal(scanJson.ok, true);
    assert.equal(scanJson.data.snapshot, "C:\\snaps\\s1.dbz");

    // 3. snap / diff / schedule / link / migrate / config / perf / raw
    const matrix = [
      [["snap", "list", "--json"], "/api/cmd/snapshots.list"],
      [["snap", "folder", "create", "Work", "--json"], "/api/cmd/snapshots.create_folder"],
      [["diff", "open", "a.dbz", "b.dbz", "--json"], "/api/cmd/compare.open"],
      [["diff", "ls", "Users", "--limit", "15", "--json"], "/api/cmd/compare.children"],
      [["diff", "search", "cache", "--json"], "/api/cmd/compare.search"],
      [["schedule", "list", "--json"], "/api/cmd/schedules.list"],
      [["schedule", "add", "C:\\", "--type", "free_below", "--threshold-gb", "10", "--json"], "/api/cmd/schedules.add"],
      [["link", "list", "--json"], "/api/cmd/links.list"],
      [["migrate", "validate", "C:\\src", "D:\\dst", "--json"], "/api/cmd/migrate.validate"],
      [["config", "set", "cli_auto_approve_danger=true", "--json"], "/api/cmd/settings.apply"],
      [["perf", "drives", "--json"], "/api/cmd/perf.list_drives"],
      [["task", "status", "--json"], "/api/cmd/system.task_status"],
      [["log", "get", "--json"], "/api/cmd/log.get"],
      [["raw", "compare.cache_status", "{}", "--json"], "/api/cmd/compare.cache_status"],
    ];

    for (const [argv, expectedUrl] of matrix) {
      recorded.length = 0;
      const res = await run(argv);
      assert.equal(res.code, 0, `Failed for ${argv.join(" ")}: ${res.err}`);
      const hit = recorded.find((x) => x.url === expectedUrl);
      assert.ok(hit, `Expected request to ${expectedUrl}, got ${recorded.map((x) => x.url)}`);
      assert.equal(hit.source, "cli");
    }

    // 4. 高危命令被桌面确认窗拒绝 -> 非零退出码且输出结构化错误
    r = await run(["diff", "rm", "C:\\", "temp\\a.tmp", "--permanent", "--json"]);
    assert.notEqual(r.code, 0);
    const errObj = JSON.parse(r.out);
    assert.equal(errObj.ok, false);
    assert.equal(errObj.error.code, "USER_CANCELLED");

    // 5. 不存在任何多余的 skill 子命令
    r = await run(["skill", "path"]);
    assert.notEqual(r.code, 0);

    // 6. 缺陷 #2：布尔开关写在位置参数前面时绝不吞掉位置参数
    recorded.length = 0;
    r = await run(["scan", "--no-mft", "C:\\TestDir", "--json"]);
    assert.equal(r.code, 0, r.err);
    const scanReq = recorded.find((x) => x.url === "/api/stream/scan");
    assert.ok(scanReq);
    assert.equal(scanReq.body.root, "C:\\TestDir");
    assert.equal(scanReq.body.no_mft, true);

    recorded.length = 0;
    r = await run(["diff", "rm", "--permanent", "C:\\", "temp\\x.tmp", "--json"]);
    assert.notEqual(r.code, 0);
    const rmReq = recorded.find((x) => x.url === "/api/cmd/compare.delete_path");
    assert.ok(rmReq);
    assert.equal(rmReq.body.root, "C:\\");
    assert.equal(rmReq.body.rel_path, "temp\\x.tmp");
    assert.equal(rmReq.body.permanent, true);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover & commands: prefers install launch_cmd over zombie runtime python.exe and auto-elevates MFT drive scan / task ops", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const installFile = path.join(dir, "WhoShitsOnMyC.install.json");
  const fakePy = path.join(dir, "python.exe");
  const fakeApp = path.join(dir, "app.py");
  fs.writeFileSync(fakePy, "py");
  fs.writeFileSync(fakeApp, "app");

  // 残留僵尸 runtime.json（端口不可达，且只记了 python.exe）+ 持久化 install.json（含完整 launch_cmd）
  fs.writeFileSync(
    runtimeFile,
    JSON.stringify({ port: 1, instance_id: "dead", exe_path: fakePy, admin: false })
  );
  fs.writeFileSync(
    installFile,
    JSON.stringify({ exe_path: fakePy, launch_cmd: [fakePy, fakeApp], frozen: false })
  );

  let currentAdmin = false;
  let currentInst = "inst-user";
  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: currentInst, port: mock.port, admin: currentAdmin } }));
      return;
    }
    if (req.url === "/api/stream/scan") {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('event: scan-done\ndata: {"snapshot":{"path":"C:\\\\s.dbz"},"elapsed_s":0.1}\n\n');
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, data: { ok: true } }));
  });

  try {
    // 1) 离线拉起时应优先采用 install.json 的完整 launch_cmd [python.exe, app.py]
    const spawned = [];
    await ensureBackend({
      runtimeFile,
      installFile,
      hooks: {
        isAdmin: () => false,
        hasAutoStartTask: () => false,
        runAutoStartTask: () => false,
        spawnDetached: (cmd) => {
          spawned.push(cmd);
          currentAdmin = false;
          currentInst = "inst-user";
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, instance_id: currentInst, admin: false }));
        },
      },
    });
    assert.deepEqual(spawned[0], [fakePy, fakeApp]);

    // 2) 当前后台是普通权限，对盘符根执行 MFT 扫描（未带 --no-mft）应按需触发提权接管
    const elevCalls = [];
    const io = captureStreams();
    const code = await runCli(["scan", "C:\\", "--json"], {
      stdout: io.stdout,
      stderr: io.stderr,
      env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile, WSMC_INSTALL_FILE: installFile },
      discoverHooks: {
        isAdmin: () => false,
        hasAutoStartTask: () => false,
        runAutoStartTask: () => false,
        spawnElevated: (cmd) => {
          elevCalls.push(cmd);
          currentAdmin = true;
          currentInst = "inst-admin";
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, instance_id: currentInst, admin: true }));
        },
      },
    });
    assert.equal(code, 0, io.getErr());
    assert.equal(elevCalls.length, 1);

    // 3) 缺陷 #3：流式终态 data.ok === false 时 CLI 必须返回非零退出码
    const badMock = await startMockBackend((req, res) => {
      if (req.url === "/api/health") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-bad", port: badMock.port, admin: true } }));
        return;
      }
      if (req.url.startsWith("/api/stream/cmd/")) {
        res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
        res.write('event: migrate-dir-done\ndata: {"ok":false,"code":"locked","error":"目录被占用"}\n\n');
        res.end();
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { error: "业务失败", code: "BIZ_ERR" } }));
    });
    try {
      const rtBad = path.join(dir, "bad.runtime.json");
      fs.writeFileSync(rtBad, JSON.stringify({ port: badMock.port, instance_id: "inst-bad", admin: true }));
      const io2 = captureStreams();
      const rc2 = await runCli(["migrate", "start", "C:\\a", "D:\\b", "--json"], {
        stdout: io2.stdout,
        stderr: io2.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: rtBad },
      });
      assert.notEqual(rc2, 0);
      assert.equal(JSON.parse(io2.getOut()).ok, false);
    } finally {
      await badMock.close();
    }
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("review round 2: detects truncated SSE stream, rejects invalid --exe, and avoids UAC when old backend is busy", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const installFile = path.join(dir, "WhoShitsOnMyC.install.json");
  const fakeExe = path.join(dir, "wsmc.exe");
  fs.writeFileSync(fakeExe, "stub");
  fs.writeFileSync(installFile, JSON.stringify({ exe_path: fakeExe, launch_cmd: [fakeExe], frozen: true }));

  // 1) 显式 --exe 路径不存在时必须立即报 EXE_NOT_FOUND，绝不静默回退旧 install.json
  await assert.rejects(
    () =>
      ensureBackend({
        runtimeFile,
        installFile,
        exeOverride: path.join(dir, "nonexistent_typo.exe"),
        hooks: {
          isAdmin: () => false,
          hasAutoStartTask: () => false,
          spawnDetached: () => {
            throw new Error("should not fallback to install.json");
          },
        },
      }),
    (err) => err && err.code === "EXE_NOT_FOUND"
  );

  // 2) 旧普通后台正忙时，按需提权应直接返回 BUSY 而不是盲弹 UAC
  const busyMock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-busy", port: busyMock.port, admin: false, busy: true },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });
  try {
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: busyMock.port, instance_id: "inst-busy", admin: false }));
    let uacCalled = false;
    await assert.rejects(
      () =>
        ensureBackend({
          runtimeFile,
          installFile,
          requireAdmin: true,
          hooks: {
            isAdmin: () => false,
            hasAutoStartTask: () => false,
            spawnElevated: () => {
              uacCalled = true;
            },
          },
        }),
      (err) => err && err.code === "BUSY"
    );
    assert.equal(uacCalled, false);
  } finally {
    await busyMock.close();
  }

  // 3) SSE 流在未收到终态事件前异常早断 -> 必须返回 STREAM_INTERRUPTED 且退出码非零
  const truncMock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-trunc", port: truncMock.port, admin: true } }));
      return;
    }
    if (req.url === "/api/stream/scan") {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('event: task-started\ndata: {"task_id":"t-cut"}\n\n');
      res.end(); // 异常早断，无 scan-done / scan-error / scan-cancelled
      return;
    }
    if (req.url === "/api/cmd/settings.storage_status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: false, pointer_invalid: true, app_data_dir: "X:\\bad" } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  try {
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: truncMock.port, instance_id: "inst-trunc", admin: true }));
    const io = captureStreams();
    const rc = await runCli(["scan", "C:\\SubDir", "--no-mft", "--json"], {
      stdout: io.stdout,
      stderr: io.stderr,
      env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
    });
    assert.notEqual(rc, 0);
    const body = JSON.parse(io.getOut());
    assert.equal(body.ok, false);
    assert.equal(body.error.code, "STREAM_INTERRUPTED");

    // 4) 只读诊断 config storage 在 ok=false 时保留完整诊断字段（不被吞成泛泛报错）
    const io2 = captureStreams();
    const rc2 = await runCli(["config", "storage", "--json"], {
      stdout: io2.stdout,
      stderr: io2.stderr,
      env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
    });
    assert.equal(rc2, 0);
    const stBody = JSON.parse(io2.getOut());
    assert.equal(stBody.ok, true);
    assert.equal(stBody.data.pointer_invalid, true);
  } finally {
    await truncMock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover: places runtime.json and install.json inside active data dir and follows .data-dir pointer", () => {
  const dir = makeTempDir();
  const localApp = path.join(dir, "Local");
  const customRoot = path.join(dir, "CustomStore");
  fs.mkdirSync(localApp, { recursive: true });
  fs.mkdirSync(customRoot, { recursive: true });

  try {
    const envDefault = { LOCALAPPDATA: localApp };
    const rtDefault = resolveRuntimeFile(envDefault);
    const insDefault = resolveInstallFile(null, envDefault);
    assert.equal(rtDefault, path.join(localApp, "WhoShitsOnMyC", RUNTIME_FILENAME));
    assert.equal(insDefault, path.join(localApp, "WhoShitsOnMyC", INSTALL_FILENAME));

    fs.writeFileSync(path.join(localApp, "WhoShitsOnMyC.data-dir"), customRoot + "\n", "utf8");
    assert.equal(resolveRuntimeFile(envDefault), path.join(customRoot, "WhoShitsOnMyC", RUNTIME_FILENAME));
    assert.equal(resolveInstallFile(null, envDefault), path.join(customRoot, "WhoShitsOnMyC", INSTALL_FILENAME));

    const exactNamed = path.join(dir, "WhoShitsOnMyC");
    fs.writeFileSync(path.join(localApp, "WhoShitsOnMyC.data-dir"), exactNamed + "\n", "utf8");
    assert.equal(resolveRuntimeFile(envDefault), path.join(exactNamed, RUNTIME_FILENAME));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("review round 3: human formatting, pin persistence, schedule units, migrate/perf aliases", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const recorded = [];
  let pinnedState = ["C:\\snaps\\old_pinned.dbz"];

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({ url: req.url, body });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            instance_id: "inst-r3",
            port: mock.port,
            pid: 43210,
            admin: true,
            app_version: "1.2.1",
            exe_path: "wsmc.exe",
          },
        })
      );
      return;
    }
    if (req.url === "/api/status") {
      // 真实后端 app.status 不返回 runtime 字段，需 CLI 合并 health/backend 运行时
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { busy: false, active_task: null, active_compare: null } }));
      return;
    }
    if (req.url === "/api/cmd/snapshots.list") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: [
            {
              path: "C:\\snaps\\s1.dbz",
              root: "C:\\",
              scanned_at: 1735689600,
              total_size: 2048,
              actual_size_total: 4096,
              trigger_kind: "time",
              note: "baseline",
            },
          ],
        })
      );
      return;
    }
    if (req.url === "/api/cmd/settings.get") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { pinned_snapshots: [...pinnedState] } }));
      return;
    }
    if (req.url === "/api/cmd/snapshots.set_pinned") {
      pinnedState = [...(body.paths || [])];
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, pinned_snapshots: [...pinnedState] } }));
      return;
    }
    if (req.url === "/api/cmd/compare.open") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            summary: {
              total_delta: 3072,
              old: { total_size: 1024 },
              new: { total_size: 4096 },
            },
            nodes: [
              { path: "b\\file.bin", name: "file.bin", is_dir: false, delta: 1024, new_size: 2048 },
              { path: "a\\file.bin", name: "file.bin", is_dir: false, delta: 2048, new_size: 2048 },
            ],
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/schedules.list") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            ok: true,
            rules: [
              { id: "r1", enabled: true, root: "C:\\", kind: "time", mode: "interval", interval_unit: "minute", interval_value: 30 },
              { id: "r2", enabled: true, root: "D:\\", kind: "time", mode: "interval", interval_unit: "day", interval_value: 2 },
            ],
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/schedules.add") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, rule: body } }));
      return;
    }
    if (req.url.startsWith("/api/stream/cmd/migrate.")) {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write(`event: migrate-dir-done\ndata: ${JSON.stringify({ ok: true, received: body })}\n\n`);
      res.end();
      return;
    }
    if (req.url === "/api/stream/cmd/perf.start") {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write(`event: mft-proc-test-done\ndata: ${JSON.stringify({ ok: true, received: body })}\n\n`);
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, data: { ok: true } }));
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-r3", pid: 43210, admin: true, app_version: "1.2.1", exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    // 1) status 人类可读应显示真实版本、管理员权限、端口与 PID
    let r = await run(["status"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /版本:\s*1\.2\.1/);
    assert.match(r.out, /权限:\s*管理员/);
    assert.match(r.out, new RegExp(`端口:\\s*${mock.port}`));
    assert.match(r.out, /PID:\s*43210/);

    // 2) snap list 人类可读应显示真实时间与体积（非 "-" 与 "0 B"）
    r = await run(["snap", "list"]);
    assert.equal(r.code, 0, r.err);
    assert.ok(!r.out.includes("0 B"), `unexpected 0 B in:\n${r.out}`);
    assert.match(r.out, /4\.00 KB|2\.00 KB/);
    assert.match(r.out, /2025-01-01/);

    // 3) diff open 人类可读应显示真实净变化与两侧体积，且 --sort name 按 path 排序
    r = await run(["diff", "open", "a.dbz", "b.dbz", "--sort", "name"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /\+3\.00 KB/);
    assert.match(r.out, /旧\s*1\.00 KB\s*->\s*新\s*4\.00 KB/);
    assert.ok(r.out.indexOf("a\\file.bin") < r.out.indexOf("b\\file.bin"), `wrong sort order:\n${r.out}`);

    // 4) snap pin 应保留原有置顶且 --unpin 生效
    r = await run(["snap", "pin", "C:\\snaps\\new_pin.dbz", "--json"]);
    assert.equal(r.code, 0, r.err);
    assert.deepEqual(pinnedState, ["C:\\snaps\\new_pin.dbz", "C:\\snaps\\old_pinned.dbz"]);
    r = await run(["snap", "pin", "C:\\snaps\\old_pinned.dbz", "--unpin", "--json"]);
    assert.equal(r.code, 0, r.err);
    assert.deepEqual(pinnedState, ["C:\\snaps\\new_pin.dbz"]);

    // 5) schedule add 支持 --unit / --every 且 schedule list 正确格式化分钟与天（无 undefined）
    recorded.length = 0;
    r = await run(["schedule", "add", "C:\\", "--type", "time", "--mode", "interval", "--unit", "minute", "--every", "30", "--json"]);
    assert.equal(r.code, 0, r.err);
    const addReq = recorded.find((x) => x.url === "/api/cmd/schedules.add");
    assert.equal(addReq.body.interval_unit, "minute");
    assert.equal(addReq.body.interval_value, 30);

    r = await run(["schedule", "list"]);
    assert.equal(r.code, 0, r.err);
    assert.ok(!r.out.includes("undefined"), `unexpected undefined in:\n${r.out}`);
    assert.match(r.out, /每 30 分钟/);
    assert.match(r.out, /每 2 天/);

    // 6) migrate start/remigrate 的 trash/permanent 归一化为 recycle/purge
    recorded.length = 0;
    r = await run(["migrate", "start", "C:\\src", "D:\\dst", "--backup", "trash", "--json"]);
    assert.equal(r.code, 0, r.err);
    assert.equal(JSON.parse(r.out).data.received.backup_action, "recycle");

    r = await run(["migrate", "remigrate", "C:\\lnk", "E:\\dst", "--old-target", "permanent", "--json"]);
    assert.equal(r.code, 0, r.err);
    assert.equal(JSON.parse(r.out).data.received.old_target_action, "purge");

    // 7) perf run --mode walk 归一化为 threads
    r = await run(["perf", "run", "C:\\", "--mode", "walk", "--json"]);
    assert.equal(r.code, 0, r.err);
    assert.equal(JSON.parse(r.out).data.received.mode, "threads");
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("help: multi-level offline help never spawns backend, supports aliases, --lang en, and --json", async () => {
  const dir = makeTempDir();
  const missingRuntime = path.join(dir, "missing.runtime.json");
  const missingInstall = path.join(dir, "missing.install.json");
  let spawnTriggered = false;
  const strictHooks = {
    isAdmin: () => false,
    hasAutoStartTask: () => {
      spawnTriggered = true;
      return false;
    },
    runAutoStartTask: () => {
      spawnTriggered = true;
      return false;
    },
    spawnDetached: () => {
      spawnTriggered = true;
    },
    spawnElevated: () => {
      spawnTriggered = true;
    },
  };

  const runOffline = async (argv) => {
    const io = captureStreams();
    const code = await runCli(argv, {
      stdout: io.stdout,
      stderr: io.stderr,
      env: {
        ...process.env,
        WSMC_RUNTIME_FILE: missingRuntime,
        WSMC_INSTALL_FILE: missingInstall,
      },
      discoverHooks: strictHooks,
    });
    return { code, out: io.getOut(), err: io.getErr() };
  };

  try {
    // 1) 顶层 help 与 --help
    let r = await runOffline(["help"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /核心排查与迁移命令/);
    assert.match(r.out, /桌面界面操控命令/);
    assert.match(r.out, /wsmc help <命令>/);

    r = await runOffline(["--help"]);
    assert.equal(r.code, 0);
    assert.match(r.out, /scan/);

    // 2) 子命令及二级子命令详细帮助（两种写法与别名）
    r = await runOffline(["help", "scan"]);
    assert.equal(r.code, 0);
    assert.match(r.out, /--no-mft/);
    assert.match(r.out, /--mft-procs/);

    r = await runOffline(["diff", "search", "--help"]);
    assert.equal(r.code, 0);
    assert.match(r.out, /delta-desc/);
    assert.match(r.out, /--case-sensitive/);

    r = await runOffline(["schedule", "add", "--help"]);
    assert.equal(r.code, 0);
    assert.match(r.out, /--threshold-gb/);
    assert.match(r.out, /5\.\.1440/);

    r = await runOffline(["help", "settings"]);
    assert.equal(r.code, 0);
    assert.match(r.out, /config - /);
    assert.match(r.out, /schema/);
    assert.match(r.out, /wsmc config schema/);

    // 3) 英文帮助与 JSON 结构化帮助（全量枚举所有主题确认英文模式下无中文残留）
    const rootJson = buildHelpJson(resolveHelpTarget([]), { lang: "en" });
    const allTopicPaths = [[]];
    for (const c of rootJson.commands) {
      allTopicPaths.push([c.name]);
      const cJson = buildHelpJson(resolveHelpTarget([c.name]), { lang: "en" });
      for (const s of cJson.subcommands) {
        allTopicPaths.push([c.name, s.name]);
        const sJson = buildHelpJson(resolveHelpTarget([c.name, s.name]), { lang: "en" });
        for (const l of sJson.subcommands) {
          allTopicPaths.push([c.name, s.name, l.name]);
        }
      }
    }
    assert.ok(allTopicPaths.length >= 70);
    for (const topicPath of allTopicPaths) {
      const txt = renderHelp(resolveHelpTarget(topicPath), { lang: "en" });
      assert.ok(
        !/[\u4e00-\u9fff]/.test(txt),
        `unexpected Chinese char in en help (${topicPath.join(" ") || "<root>"}):\n${txt}`
      );
    }
    r = await runOffline(["help", "diff", "open", "--lang", "en"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /Usage: wsmc diff open/);

    // 3.5) 位置参数后追加 --help 仍应展示对应叶子命令帮助而非报 UNKNOWN_COMMAND
    r = await runOffline(["scan", "C:\\", "--help"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /--no-mft/);

    r = await runOffline(["diff", "ls", "Users\\Alice", "--help"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /diff ls - /);

    r = await runOffline(["config", "set", "size_source=actual", "--help"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /config set - /);

    r = await runOffline(["help", "migrate", "start", "--json"]);
    assert.equal(r.code, 0);
    const jsonHelp = JSON.parse(r.out);
    assert.equal(jsonHelp.ok, true);
    assert.equal(jsonHelp.data.topic, "migrate start");
    assert.ok(jsonHelp.data.options.some((o) => o.flag.includes("--backup")));

    // 4) 未知帮助主题直接本地报错且不拉起后台
    r = await runOffline(["help", "not-a-command", "--json"]);
    assert.equal(r.code, 1);
    const errHelp = JSON.parse(r.out);
    assert.equal(errHelp.ok, false);
    assert.equal(errHelp.error.code, "UNKNOWN_COMMAND");

    assert.equal(spawnTriggered, false, "help 命令绝不允许触发任何后台拉起钩子");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("help & config schema: dynamically fetches backend settings.schema when online", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const recorded = [];

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({ url: req.url, body, lang: req.headers["x-wsmc-lang"] });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-schema", port: mock.port, admin: false } }));
      return;
    }
    if (req.url === "/api/cmd/settings.schema") {
      let items = [
        {
          key: "size_source",
          category: "compare",
          category_label: body.lang === "en" ? "Compare & Search" : "对比与检索",
          type: "enum",
          default: "actual",
          current: "logical",
          choices: ["actual", "logical"],
          description: "空间体积统计口径。",
        },
        ...(body.include_ui === false
          ? []
          : [
              {
                key: "ui_tree_guide",
                category: "ui",
                category_label: "桌面界面细节",
                type: "bool",
                default: true,
                current: true,
                description: "对比树是否显示层级缩进引导线。",
              },
            ]),
      ];
      if (body.category) {
        items = items.filter((it) => it.category === body.category);
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, version: "1.2.1", items, total: items.length } }));
      return;
    }
    if (req.url === "/api/cmd/schedules.update") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, updated: body } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-schema", admin: false, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    // 1) wsmc help config 在线时默认拉取非 UI 核心设置项并给出全量提示
    recorded.length = 0;
    let r = await run(["help", "config"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /size_source/);
    assert.ok(!r.out.includes("ui_tree_guide"));
    assert.match(r.out, /wsmc help config set/);
    const schemaReq1 = recorded.find((x) => x.url === "/api/cmd/settings.schema");
    assert.ok(schemaReq1);
    assert.equal(schemaReq1.body.include_ui, false);

    // 2) wsmc help config set 在线时展示包含 UI 项在内的全部设置项
    recorded.length = 0;
    r = await run(["help", "config", "set"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /size_source/);
    assert.match(r.out, /ui_tree_guide/);
    const schemaReq2 = recorded.find((x) => x.url === "/api/cmd/settings.schema");
    assert.ok(schemaReq2);
    assert.equal(schemaReq2.body.include_ui, true);

    // 3) wsmc config schema 子命令支持人类可读表格与 --json 输出
    r = await run(["config", "schema", "--category", "compare", "--json"]);
    assert.equal(r.code, 0, r.err);
    const parsed = JSON.parse(r.out);
    assert.equal(parsed.ok, true);
    assert.equal(parsed.data.items[0].key, "size_source");

    r = await run(["config", "schema"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /可配置设置项/);
    assert.match(r.out, /当前值/);
    assert.match(r.out, /logical/);
    assert.match(r.out, /actual \| logical/);

    // 4) 审查回归：help config --category ui 应展示 ui 项；0 匹配不应谎报后台未运行
    r = await run(["help", "config", "--category", "ui"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /ui_tree_guide/);

    r = await run(["help", "config", "--category", "nonexistent"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /暂无匹配的设置项/);
    assert.ok(!r.out.includes("当前未运行"), `不应谎报后台未运行:\n${r.out}`);

    // 5) 审查回归：config schema --category 缺值应报 INVALID_ARGS；schedule update --disable 应发 enabled=false
    r = await run(["config", "schema", "--category", "--json"]);
    assert.equal(r.code, 1);
    assert.equal(JSON.parse(r.out).error.code, "INVALID_ARGS");

    recorded.length = 0;
    r = await run(["schedule", "update", "rule-1", "--disable", "--json"]);
    assert.equal(r.code, 0, r.err);
    const updReq = recorded.find((x) => x.url === "/api/cmd/schedules.update");
    assert.ok(updReq);
    assert.equal(updReq.body.id, "rule-1");
    assert.equal(updReq.body.enabled, false);

    // 6) 审查回归：常规未知命令返回双语 wsmc help 引导
    r = await run(["boguscmd"]);
    assert.equal(r.code, 1);
    assert.match(r.err, /wsmc help/);

    r = await run(["boguscmd", "--lang", "en", "--json"]);
    assert.equal(r.code, 1);
    const unkObj = JSON.parse(r.out);
    assert.equal(unkObj.error.code, "UNKNOWN_COMMAND");
    assert.match(unkObj.error.message, /wsmc help/);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("help config: distinguishes unsupported legacy backend from offline backend", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");

  const legacyMock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-legacy", port: legacyMock.port, admin: false, app_version: "1.2.0" },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/settings.schema") {
      res.writeHead(400, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: false,
          error: { code: "UNKNOWN_ACTION", message: "Unknown action: settings.schema" },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: legacyMock.port, instance_id: "inst-legacy", admin: false, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    let r = await run(["help", "config"]);
    assert.equal(r.code, 0, r.err);
    assert.match(r.out, /v1\.2\.0/);
    assert.match(r.out, /暂不支持动态设置项查询/);
    assert.ok(!r.out.includes("当前未运行"), `旧版后台在线时不应提示未运行:\n${r.out}`);

    r = await run(["help", "config", "--json"]);
    assert.equal(r.code, 0, r.err);
    const parsed = JSON.parse(r.out);
    assert.equal(parsed.data.settings_schema_status, "unsupported");
    assert.equal(parsed.data.backend_version, "1.2.0");
    assert.equal(parsed.data.settings_schema, null);
  } finally {
    await legacyMock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("help config: sends X-Wsmc-Help-Probe and reports pending_risk when safety risk is unconfirmed", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  let seenProbeHeader = "";

  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-pending", port: mock.port, admin: false, app_version: "1.2.1" },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/settings.schema") {
      seenProbeHeader = String(req.headers["x-wsmc-help-probe"] || "");
      res.writeHead(403, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: false,
          error: { code: "SAFETY_RISK_REJECTED", message: "尚未完成数据安全风险确认。" },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-pending", admin: false, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    let r = await run(["help", "config"]);
    assert.equal(r.code, 0, r.err);
    assert.equal(seenProbeHeader, "1");
    assert.match(r.out, /尚未完成数据安全风险确认/);

    r = await run(["help", "config", "--json"]);
    assert.equal(r.code, 0, r.err);
    const parsed = JSON.parse(r.out);
    assert.equal(parsed.data.settings_schema_status, "pending_risk");
    assert.equal(parsed.data.settings_schema, null);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("cli: classifies mid-request backend socket drop as BACKEND_DISCONNECTED and prints safety_risk_accepted in status", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");

  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-drop", port: mock.port, admin: false, app_version: "1.2.1" },
        })
      );
      return;
    }
    if (req.url === "/api/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { busy: false, safety_risk_accepted: true, active_task: null, active_compare: null },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/compare.delete_path") {
      // 模拟用户在确认期间直接关闭后台，底层连接立刻断开
      req.socket.destroy();
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-drop", admin: false, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    const stRes = await run(["status"]);
    assert.equal(stRes.code, 0, stRes.err);
    assert.match(stRes.out, /风险确认: 已同意/);

    const dropJson = await run(["diff", "rm", "C:\\", "Temp\\x", "--json"]);
    assert.equal(dropJson.code, 1);
    const errBody = JSON.parse(dropJson.out);
    assert.equal(errBody.ok, false);
    assert.equal(errBody.error.code, "BACKEND_DISCONNECTED");
    assert.match(errBody.error.message, /连接已中断/);
    assert.match(errBody.error.message, /自动重新拉起/);

    const dropHuman = await run(["diff", "rm", "C:\\", "Temp\\x"]);
    assert.equal(dropHuman.code, 1);
    assert.match(dropHuman.err, /\[BACKEND_DISCONNECTED\]/);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("cli: supports wsmc migrate reply, status pending_ask display, and SSE ask alerts on stderr", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const replies = [];

  const mock = await startMockBackend((req, res, body) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-ask", port: mock.port, admin: false, app_version: "1.2.1" },
        })
      );
      return;
    }
    if (req.url === "/api/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            busy: true,
            safety_risk_accepted: true,
            active_task: { task_id: "mig-1", action: "migrate.start", state: "waiting_ask" },
            pending_ask: { ask_id: 7, kind: "switch", procs: ["game.exe"], filesTotal: 3 },
            active_compare: null,
          },
        })
      );
      return;
    }
    if (req.url === "/api/control/ask-reply") {
      replies.push(body);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, ask_id: body.ask_id, action: body.action } }));
      return;
    }
    if (req.url === "/api/stream/cmd/migrate.start") {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write(
        'event: migrate-dir-ask\ndata: {"ask_id":7,"kind":"locks","procs":["foo.exe"],"filesTotal":2}\n\n'
      );
      res.write('event: migrate-dir-done\ndata: {"ok":true,"source":"C:\\\\A","dest":"D:\\\\A"}\n\n');
      res.end();
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-ask", admin: false, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const code = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { code, out: io.getOut(), err: io.getErr() };
    };

    const stRes = await run(["status"]);
    assert.equal(stRes.code, 0, stRes.err);
    assert.match(stRes.out, /待确认询问: #7/);
    assert.match(stRes.out, /game\.exe/);
    assert.match(stRes.out, /wsmc migrate reply 7/);

    const helpRes = await run(["help", "migrate", "reply"]);
    assert.equal(helpRes.code, 0, helpRes.err);
    assert.match(helpRes.out, /wsmc migrate reply/);
    assert.match(helpRes.out, /强制弹出高危桌面确认窗/);

    const rJson = await run(["migrate", "reply", "7", "continue", "--json"]);
    assert.equal(rJson.code, 0, rJson.err);
    assert.deepEqual(replies[0], { ask_id: 7, action: "continue" });

    const rHuman = await run(["migrate", "reply", "7", "force"]);
    assert.equal(rHuman.code, 0, rHuman.err);
    assert.match(rHuman.out, /已提交迁移询问回复: #7 -> force/);

    const rCancel = await run(["migrate", "reply", "7", "cancel", "--json"]);
    assert.equal(rCancel.code, 0, rCancel.err);
    assert.deepEqual(replies[2], { ask_id: 7, action: "cancel" });

    const migJson = await run(["migrate", "start", "C:\\A", "D:\\A", "--json"]);
    assert.equal(migJson.code, 0, migJson.err);
    const parsedOut = JSON.parse(migJson.out);
    assert.equal(parsedOut.ok, true);
    assert.match(migJson.err, /migrate-dir-ask/);
    assert.match(migJson.err, /foo\.exe/);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover helpers: parseAutoStartTaskXml, isTaskMatchingLaunchCmd, and quoteWinArg", () => {
  const xml =
    "\ufeff<?xml version=\"1.0\" encoding=\"UTF-16\"?>\n" +
    "<Task version=\"1.2\">\n" +
    "  <Principals><Principal><RunLevel>HighestAvailable</RunLevel></Principal></Principals>\n" +
    "  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy></Settings>\n" +
    "  <Actions><Exec><Command>\"C:\\Program Files\\WSMC &amp; Tools\\wsmc-v1.2.1.exe\"</Command><Arguments>--backend</Arguments></Exec></Actions>\n" +
    "</Task>";
  const parsed = parseAutoStartTaskXml(xml);
  assert.equal(parsed.installed, true);
  assert.equal(parsed.enabled, true);
  assert.equal(parsed.highestPrivileges, true);
  assert.equal(parsed.command, "C:\\Program Files\\WSMC & Tools\\wsmc-v1.2.1.exe");
  assert.equal(parsed.arguments, "--backend");

  const disabledXml = xml.replace("<Settings>", "<Settings><Enabled>false</Enabled>");
  assert.equal(parseAutoStartTaskXml(disabledXml).enabled, false);

  const dir = makeTempDir();
  try {
    const exe1 = path.join(dir, "wsmc-v1.2.1.exe");
    const exe2 = path.join(dir, "wsmc-v1.2.2.exe");
    const appPy = path.join(dir, "app.py");
    fs.writeFileSync(exe1, "stub");
    fs.writeFileSync(exe2, "stub");
    fs.writeFileSync(appPy, "stub");

    assert.deepEqual(
      isTaskMatchingLaunchCmd({ installed: true, enabled: true, command: exe1, arguments: "--backend" }, [exe1]),
      { ok: true, mismatch: false }
    );
    assert.deepEqual(
      isTaskMatchingLaunchCmd({ installed: true, enabled: true, command: exe1, arguments: "--backend" }, [exe2]),
      { ok: false, mismatch: true, reason: "path_mismatch" }
    );
    assert.deepEqual(
      isTaskMatchingLaunchCmd(
        { installed: true, enabled: true, command: path.join(dir, "deleted.exe"), arguments: "--backend" },
        [exe2]
      ),
      { ok: false, mismatch: true, reason: "missing_target" }
    );
    assert.deepEqual(
      isTaskMatchingLaunchCmd(
        { installed: true, enabled: true, command: exe1, arguments: `"${appPy}" --backend` },
        [exe1, appPy]
      ),
      { ok: true, mismatch: false }
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }

  assert.equal(quoteWinArg("--backend"), "--backend");
  assert.equal(quoteWinArg("C:\\Program Files\\中文 目录\\app.py"), '"C:\\Program Files\\中文 目录\\app.py"');
  assert.equal(quoteWinArg('a "b" c\\'), '"a \\"b\\" c\\\\"');
});

test("discover: four-tier launcher and task path drift handling", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const installFile = path.join(dir, INSTALL_FILENAME);
  const cliLaunchFile = resolveCliLaunchFile(runtimeFile);
  const exeOld = path.join(dir, "wsmc-v1.2.0.exe");
  const exeNew = path.join(dir, "wsmc-v1.2.1.exe");
  fs.writeFileSync(exeOld, "stub");
  fs.writeFileSync(exeNew, "stub");
  fs.writeFileSync(installFile, JSON.stringify({ exe_path: exeNew, launch_cmd: [exeNew], frozen: true }));

  let currentAdmin = false;
  let currentInst = "inst-0";
  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            instance_id: currentInst,
            port: mock.port,
            admin: currentAdmin,
            app_version: "1.2.1",
            exe_path: exeNew,
          },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  const writeRt = (inst, admin) => {
    currentInst = inst;
    currentAdmin = admin;
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, pid: 1001, instance_id: inst, admin, exe_path: exeNew })
    );
  };

  try {
    // 1. 管理员终端 + 路径一致的计划任务 -> 仍优先走计划任务
    const calls = [];
    const r1 = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        isAdmin: () => true,
        inspectAutoStartTask: () => ({ installed: true, enabled: true, command: exeNew, arguments: "--backend" }),
        runAutoStartTask: () => {
          calls.push("task");
          writeRt("inst-admin-task", true);
          return true;
        },
        spawnViaExplorer: () => { calls.push("explorer"); return true; },
        spawnBreakaway: () => { calls.push("breakaway"); },
        spawnElevated: () => { calls.push("elevated"); },
      },
    });
    assert.deepEqual(calls, ["task"]);
    assert.equal(r1.admin, true);
    assert.equal(r1.task_path_mismatch, undefined);
    assert.equal(readCliLaunchState(cliLaunchFile).method, "task");

    // 2. 计划任务路径漂移（指向旧 exeOld，但 install 是 exeNew）-> 跳过旧任务，走桌面代启动并标出 task_path_mismatch
    fs.unlinkSync(runtimeFile);
    calls.length = 0;
    const r2 = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        isAdmin: () => false,
        inspectAutoStartTask: () => ({ installed: true, enabled: true, command: exeOld, arguments: "--backend" }),
        runAutoStartTask: () => { calls.push("task"); return true; },
        spawnViaExplorer: () => {
          calls.push("explorer");
          writeRt("inst-explorer", false);
          return true;
        },
        spawnBreakaway: () => { calls.push("breakaway"); },
      },
    });
    assert.deepEqual(calls, ["explorer"]);
    assert.equal(r2.task_path_mismatch, true);
    assert.equal(readCliLaunchState(cliLaunchFile).method, "explorer");

    // 3. 桌面代启动失败时平滑回退 breakaway
    fs.unlinkSync(runtimeFile);
    calls.length = 0;
    const r3 = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        isAdmin: () => false,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnViaExplorer: () => { calls.push("explorer-fail"); return false; },
        spawnBreakaway: () => {
          calls.push("breakaway");
          writeRt("inst-breakaway-fallback", false);
        },
      },
    });
    assert.deepEqual(calls, ["explorer-fail", "breakaway"]);
    assert.equal(r3.instance_id, "inst-breakaway-fallback");
    assert.equal(readCliLaunchState(cliLaunchFile).method, "breakaway");

    // 4. 无计划任务 + requireAdmin + 管理员终端 -> 走 spawnBreakaway
    fs.unlinkSync(runtimeFile);
    calls.length = 0;
    const r4 = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      requireAdmin: true,
      hooks: {
        isAdmin: () => true,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnViaExplorer: () => { calls.push("explorer"); return true; },
        spawnBreakaway: () => {
          calls.push("breakaway-admin");
          writeRt("inst-breakaway-admin", true);
        },
        spawnElevated: () => { calls.push("elevated"); },
      },
    });
    assert.deepEqual(calls, ["breakaway-admin"]);
    assert.equal(r4.admin, true);

    // 5. 无计划任务 + requireAdmin + 普通终端 -> 走 spawnElevated
    fs.unlinkSync(runtimeFile);
    calls.length = 0;
    const r5 = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      requireAdmin: true,
      hooks: {
        isAdmin: () => false,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnElevated: () => {
          calls.push("elevated");
          writeRt("inst-elevated", true);
        },
      },
    });
    assert.deepEqual(calls, ["elevated"]);
    assert.equal(r5.admin, true);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover: short-window host-kill detection circuit breaker prevents popup loops", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const installFile = path.join(dir, INSTALL_FILENAME);
  const cliLaunchFile = resolveCliLaunchFile(runtimeFile);
  const exe = path.join(dir, "wsmc-v1.2.1.exe");
  fs.writeFileSync(exe, "stub");
  fs.writeFileSync(installFile, JSON.stringify({ exe_path: exe, launch_cmd: [exe], frozen: true }));

  let alive = false;
  let curInst = "inst-alive";
  const mock = await startMockBackend((req, res) => {
    if (!alive) {
      res.writeHead(503);
      res.end();
      return;
    }
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: curInst, port: mock.port, admin: true, exe_path: exe } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    let nowMs = 1_000_000;
    const spawnCalls = [];
    // 场景 A：刚拉起（30 秒前），runtime.json 残留但端口离线 -> 熔断报错 BACKEND_KILLED_BY_HOST
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 2222, instance_id: "inst-killed" }));
    fs.writeFileSync(
      cliLaunchFile,
      JSON.stringify({ instance_id: "inst-killed", launched_at: nowMs - 30_000, method: "breakaway" })
    );
    await assert.rejects(
      () =>
        ensureBackend({
          runtimeFile,
          installFile,
          cliLaunchFile,
          hooks: {
            now: () => nowMs,
            inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
            spawnViaExplorer: () => { spawnCalls.push("explorer"); return true; },
            spawnBreakaway: () => { spawnCalls.push("breakaway"); },
          },
        }),
      (err) => err && err.code === "BACKEND_KILLED_BY_HOST" && /双击打开/.test(err.message)
    );
    assert.deepEqual(spawnCalls, []);

    // 场景 B：不同 instance_id（历史僵尸文件）或超过时间窗 -> 不误判熔断，允许拉起
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 1111, instance_id: "inst-old-zombie" }));
    alive = true;
    const rZombie = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        now: () => nowMs,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnViaExplorer: () => {
          spawnCalls.push("explorer");
          curInst = "inst-fresh";
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 3333, instance_id: curInst }));
          return true;
        },
      },
    });
    assert.deepEqual(spawnCalls, ["explorer"]);
    assert.equal(rZombie.instance_id, "inst-fresh");

    // 场景 C：超时间窗残留 -> 不误判熔断
    alive = false;
    spawnCalls.length = 0;
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 3333, instance_id: "inst-fresh" }));
    fs.writeFileSync(
      cliLaunchFile,
      JSON.stringify({ instance_id: "inst-fresh", launched_at: nowMs - 200_000, method: "breakaway" })
    );
    const rExpiredWin = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        now: () => nowMs,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnViaExplorer: () => {
          spawnCalls.push("explorer");
          alive = true;
          curInst = "inst-after-window";
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 4444, instance_id: curInst }));
          return true;
        },
      },
    });
    assert.deepEqual(spawnCalls, ["explorer"]);
    assert.equal(rExpiredWin.instance_id, "inst-after-window");

    // 场景 D：熔断条件满足，但用户已开启有效计划任务 -> 允许通过计划任务恢复
    alive = false;
    spawnCalls.length = 0;
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 4444, instance_id: "inst-breakaway-died" }));
    fs.writeFileSync(
      cliLaunchFile,
      JSON.stringify({ instance_id: "inst-breakaway-died", launched_at: nowMs - 5_000, method: "breakaway" })
    );
    const rTaskRecover = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        now: () => nowMs,
        inspectAutoStartTask: () => ({ installed: true, enabled: true, command: exe, arguments: "--backend" }),
        runAutoStartTask: () => {
          spawnCalls.push("task");
          alive = true;
          curInst = "inst-task-recovered";
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 5555, instance_id: curInst, admin: true }));
          return true;
        },
      },
    });
    assert.deepEqual(spawnCalls, ["task"]);
    assert.equal(rTaskRecover.instance_id, "inst-task-recovered");

    // 场景 E：用户手动打开桌面软件（健康实例在线）-> 自动连接并清除 cli-launch.json
    assert.ok(fs.existsSync(cliLaunchFile));
    const rManual = await ensureBackend({ runtimeFile, installFile, cliLaunchFile });
    assert.equal(rManual.instance_id, "inst-task-recovered");
    assert.equal(fs.existsSync(cliLaunchFile), false);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("commands: shutdown clears cli-launch state and surfaces task_path_mismatch tip", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const installFile = path.join(dir, INSTALL_FILENAME);
  const cliLaunchFile = path.join(dir, CLI_LAUNCH_FILENAME);
  const exeOld = path.join(dir, "wsmc-v1.2.0.exe");
  const exeNew = path.join(dir, "wsmc-v1.2.1.exe");
  fs.writeFileSync(exeOld, "stub");
  fs.writeFileSync(exeNew, "stub");
  fs.writeFileSync(installFile, JSON.stringify({ exe_path: exeNew, launch_cmd: [exeNew], frozen: true }));

  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-sd", port: mock.port, admin: false, exe_path: exeNew } }));
      return;
    }
    if (req.url === "/api/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { busy: false, runtime: { admin: false, app_version: "1.2.1" } } }));
      return;
    }
    if (req.url === "/api/control/shutdown") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { shutting_down: true } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    const io = captureStreams();
    const code1 = await runCli(["status"], {
      stdout: io.stdout,
      stderr: io.stderr,
      env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile, WSMC_INSTALL_FILE: installFile, WSMC_CLI_LAUNCH_FILE: cliLaunchFile },
      discoverHooks: {
        isAdmin: () => false,
        inspectAutoStartTask: () => ({ installed: true, enabled: true, command: exeOld, arguments: "--backend" }),
        spawnViaExplorer: () => {
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 777, instance_id: "inst-sd", admin: false, exe_path: exeNew }));
          return true;
        },
      },
    });
    assert.equal(code1, 0, io.getErr());
    assert.match(io.getErr(), /开机自动启动任务路径与当前程序位置不一致/);
    assert.ok(fs.existsSync(cliLaunchFile));

    const io2 = captureStreams();
    const code2 = await runCli(["shutdown", "--json"], {
      stdout: io2.stdout,
      stderr: io2.stderr,
      env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile, WSMC_INSTALL_FILE: installFile, WSMC_CLI_LAUNCH_FILE: cliLaunchFile },
    });
    assert.equal(code2, 0, io2.getErr());
    assert.equal(fs.existsSync(cliLaunchFile), false);
    clearCliLaunchState(cliLaunchFile);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover: zero powershell usage in discover.js and default breakaway path", async () => {
  const discoverSrc = fs.readFileSync(path.join(PKG_DIR, "lib", "discover.js"), "utf8");
  assert.doesNotMatch(discoverSrc, /powershell/i);

  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const installFile = path.join(dir, INSTALL_FILENAME);
  const cliLaunchFile = path.join(dir, CLI_LAUNCH_FILENAME);
  const exe = path.join(dir, "wsmc-v1.2.1.exe");
  fs.writeFileSync(exe, "stub");
  fs.writeFileSync(installFile, JSON.stringify({ exe_path: exe, launch_cmd: [exe], frozen: true }));

  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-native-breakaway", port: mock.port, admin: false, exe_path: exe } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    const calls = [];
    const res = await ensureBackend({
      runtimeFile,
      installFile,
      cliLaunchFile,
      hooks: {
        isAdmin: () => false,
        inspectAutoStartTask: () => ({ installed: false, enabled: false, command: "", arguments: "" }),
        spawnBreakaway: () => {
          calls.push("breakaway");
          fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: 888, instance_id: "inst-native-breakaway", admin: false, exe_path: exe }));
        },
      },
    });
    assert.deepEqual(calls, ["breakaway"]);
    assert.equal(res.instance_id, "inst-native-breakaway");
    assert.equal(readCliLaunchState(cliLaunchFile).method, "breakaway");
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("gui: help gui, rejects old ui alias, and routes gui snapshot/point/click/input/scroll/act/done/stop", async () => {
  // 1) help gui 离线帮助与 ui 兼容屏蔽
  const ioHelp = captureStreams();
  const rcHelp = await runCli(["help", "gui", "--json"], { stdout: ioHelp.stdout, stderr: ioHelp.stderr });
  assert.equal(rcHelp, 0);
  const helpJson = JSON.parse(ioHelp.getOut());
  assert.equal(helpJson.ok, true);
  assert.equal(helpJson.data.topic, "gui");
  assert.ok(helpJson.data.subcommands.some((s) => s.name === "snapshot"));
  assert.ok(helpJson.data.subcommands.some((s) => s.name === "done"));

  const ioOld = captureStreams();
  const rcOld = await runCli(["help", "ui", "--json"], { stdout: ioOld.stdout, stderr: ioOld.stderr });
  assert.notEqual(rcOld, 0);

  // 2) gui 子命令路由与 GUI_INTERRUPTED 透传
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const recorded = [];
  let forceInterrupt = false;

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({ url: req.url, body });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-gui-cli", port: mock.port, admin: false } }));
      return;
    }
    if (req.url === "/api/control/open-gui") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { opened: true } }));
      return;
    }
    if (req.url === "/api/cmd/gui.snapshot") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            context: { active_modal: null, compare: { compared: false }, tool_panel: { open: false } },
            focus: { selected_tree_paths: [], pending_delete: { count: 0 } },
            elements: [{ ref: "e1", role: "button", area: "sidebar", label: "新建扫描" }],
            element_count: 1,
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/gui.act") {
      if (forceInterrupt) {
        res.writeHead(409, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            ok: false,
            error: {
              code: "GUI_INTERRUPTED",
              message: "用户已接手停止",
              details: { interrupted: true, interrupted_by: "user_esc", completed_steps: 0 },
            },
          })
        );
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { ok: true, interrupted: false, completed_steps: (body.steps || []).length, results: [] },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/gui.done") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, done: true, summary: body.summary || "" } }));
      return;
    }
    if (req.url === "/api/cmd/gui.stop") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, stopped: true } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, instance_id: "inst-gui-cli", admin: false }));
    const run = async (argv) => {
      const io = captureStreams();
      const rc = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { rc, out: io.getOut(), err: io.getErr() };
    };

    const rLegacy = await run(["ui", "snapshot", "--json"]);
    assert.notEqual(rLegacy.rc, 0);
    assert.equal(JSON.parse(rLegacy.out).error.code, "UNKNOWN_COMMAND");

    const rSnap = await run(["gui", "snapshot", "--max-elements", "50", "--timeout-ms", "8000", "--json"]);
    assert.equal(rSnap.rc, 0);
    assert.equal(JSON.parse(rSnap.out).data.element_count, 1);
    const snapCall = recorded.find((x) => x.url === "/api/cmd/gui.snapshot");
    assert.equal(snapCall.body.timeout_s, 8);

    const rPoint = await run(["gui", "point", "e1", "--label", "看这里", "--danger", "--wait", "400", "--timeout-ms", "9000", "--json"]);
    assert.equal(rPoint.rc, 0);
    const ptCall = recorded.find((x) => x.url === "/api/cmd/gui.act");
    assert.equal(ptCall.body.timeout_s, 9);
    assert.deepEqual(ptCall.body.steps[0], {
      action: "point",
      ref: "e1",
      label: "看这里",
      danger: true,
      wait_ms: 400,
    });

    const rClick = await run(["gui", "click", "--path", "Users\\Alice\\Cache", "--add-pending", "--no-open", "--no-snapshot", "--json"]);
    assert.equal(rClick.rc, 0);
    const clkCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.equal(clkCall.body.open_gui, false);
    assert.equal(clkCall.body.return_snapshot, false);
    assert.equal(clkCall.body.steps[0].add_pending, true);
    assert.equal(clkCall.body.steps[0].path, "Users\\Alice\\Cache");

    const rRangeSelect = await run(["gui", "click", "--path", "Users\\Alice\\Temp", "--select", "--range", "--json"]);
    assert.equal(rRangeSelect.rc, 0);
    const rangeCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.equal(rangeCall.body.steps[0].action, "click");
    assert.equal(rangeCall.body.steps[0].select, true);
    assert.equal(rangeCall.body.steps[0].range, true);
    assert.equal(rangeCall.body.steps[0].path, "Users\\Alice\\Temp");

    const rRightClick = await run(["gui", "right-click", "--path", "Users\\Alice\\Cache", "--label", "打开右键菜单", "--json"]);
    assert.equal(rRightClick.rc, 0);
    const rcCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(rcCall.body.steps[0], {
      action: "right_click",
      path: "Users\\Alice\\Cache",
      label: "打开右键菜单",
    });

    const rInput = await run(["gui", "input", "e5", "Cache", "--enter", "--json"]);
    assert.equal(rInput.rc, 0);
    const inCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(inCall.body.steps[0], { action: "input", ref: "e5", text: "Cache", enter: true });

    const rScroll = await run(["gui", "scroll", "--area", "tree", "--delta-y", "-240", "--json"]);
    assert.equal(rScroll.rc, 0);
    const scrCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(scrCall.body.steps[0], { action: "scroll", area: "tree", delta_y: -240 });

    const rAct = await run(["gui", "act", '[{"action":"click","ref":"e2"}]', "--json"]);
    assert.equal(rAct.rc, 0);

    const rDone = await run(["gui", "done", "--summary", "完成定位", "--json"]);
    assert.equal(rDone.rc, 0);
    assert.equal(JSON.parse(rDone.out).data.done, true);
    assert.equal(JSON.parse(rDone.out).data.summary, "完成定位");

    const rPointLong = await run(["gui", "point", "e1", "--label", "讲解停留", "--wait", "15000", "--json"]);
    assert.equal(rPointLong.rc, 0);
    const ptLongCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.equal(ptLongCall.body.steps[0].wait_ms, 15000);
    assert.ok(computeGuiActClientTimeoutMs(ptLongCall.body.steps, null) >= 45000);
    assert.ok(
      computeGuiActClientTimeoutMs(
        [{ action: "point", wait_ms: 25000 }, { action: "point", wait_ms: 25000 }],
        null
      ) >= 70000
    );

    const rDrag = await run(["gui", "drag", "--id", "sidebarResizer", "--dx", "80", "--wait", "300", "--json"]);
    assert.equal(rDrag.rc, 0);
    const dragCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(dragCall.body.steps[0], {
      action: "drag",
      id: "sidebarResizer",
      dx: 80,
      wait_ms: 300,
    });
    const rDragSem = await run([
      "gui", "drag", "e4", "--to-ref", "e6", "--position", "AFTER", "--wait", "200", "--json",
    ]);
    assert.equal(rDragSem.rc, 0, rDragSem.err);
    const dragSemCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(dragSemCall.body.steps[0], {
      action: "drag",
      ref: "e4",
      to_ref: "e6",
      position: "after",
      wait_ms: 200,
    });
    const rDragFolder = await run([
      "gui", "drag", "--path", "C:\\snaps\\a.dbz", "--to-folder=", "--json",
    ]);
    assert.equal(rDragFolder.rc, 0, rDragFolder.err);
    const dragFolderCall = recorded.filter((x) => x.url === "/api/cmd/gui.act").at(-1);
    assert.deepEqual(dragFolderCall.body.steps[0], {
      action: "drag",
      path: "C:\\snaps\\a.dbz",
      to_folder: "",
    });
    for (const badDragArgv of [
      ["gui", "drag", "--id", "sidebarResizer", "--json"],
      ["gui", "drag", "e4", "--to-ref", "e6", "--position", "diagonal", "--json"],
      ["gui", "drag", "e4", "--to-folder", "--json"],
    ]) {
      const rBadDrag = await run(badDragArgv);
      assert.equal(rBadDrag.rc, 1, `Expected failure for ${badDragArgv.join(" ")}`);
      assert.equal(JSON.parse(rBadDrag.out).error.code, "INVALID_ARGS");
    }

    const rGuiOpenJson = await run(["gui", "open", "--json"]);
    assert.equal(rGuiOpenJson.rc, 0);
    assert.equal(JSON.parse(rGuiOpenJson.out).data.opened, true);

    const rGuiOpenHuman = await run(["gui", "open"]);
    assert.equal(rGuiOpenHuman.rc, 0);
    assert.match(rGuiOpenHuman.out, /已打开或前置桌面主窗口/);

    const rStop = await run(["gui", "stop", "--json"]);
    assert.equal(rStop.rc, 0);
    assert.equal(JSON.parse(rStop.out).data.stopped, true);

    forceInterrupt = true;
    const rInt = await run(["gui", "point", "e1", "--json"]);
    assert.equal(rInt.rc, 1);
    assert.equal(JSON.parse(rInt.out).error.code, "GUI_INTERRUPTED");

    for (const badArgv of [
      ["gui", "point", "e1", "--wait", "abc", "--json"],
      ["gui", "scroll", "--area", "tree", "--delta-y", "nope", "--json"],
      ["gui", "snapshot", "--max-elements", "xyz", "--json"],
    ]) {
      const rBad = await run(badArgv);
      assert.equal(rBad.rc, 1);
      assert.equal(JSON.parse(rBad.out).error.code, "INVALID_ARGS");
    }
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("watch / dirwatch commands: payload mapping, bool flags before positional, human formatting, and migrate restore ask stream", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "WhoShitsOnMyC.runtime.json");
  const recorded = [];

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({ url: req.url, body });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-watch", port: mock.port, admin: true } }));
      return;
    }
    if (req.url === "/api/cmd/dirwatch.status" || req.url === "/api/cmd/dirwatch.rules_list") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            running: true,
            mode: "etw",
            etw_active: true,
            active_count: 1,
            enabled_count: 1,
            total_count: 1,
            unread_count: 2,
            rules: [
              {
                id: "rw1",
                path: "C:\\Downloads",
                enabled: true,
                active: true,
                threshold_mb: 100,
                notify: true,
                note: "dl",
              },
            ],
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/dirwatch.events_list") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            events: [
              {
                id: "ev1",
                rule_id: "rw1",
                watch_path: "C:\\Downloads",
                timestamp: 1700000000,
                net_bytes: 120 * 1024 * 1024,
                file_count: 3,
                processes: [{ name: "chrome.exe" }],
              },
            ],
            count: 1,
            total_count: 1,
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/dirwatch.events_clear") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            dry_run: Boolean(body.dry_run),
            mode: body.mode || "all",
            removed: 5,
            remaining: 50,
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/dirwatch.mark_read") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { unread_count: 0 } }));
      return;
    }
    if (req.url === "/api/stream/cmd/migrate.restore") {
      res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8" });
      res.write('event: task-started\ndata: {"task_id":"r-1"}\n\n');
      res.write(
        'event: migrate-dir-ask\ndata: {"ask_id":9,"kind":"switch","procs":["app.exe"],"filesTotal":1}\n\n'
      );
      res.write('event: migrate-dir-restore-done\ndata: {"ok":true,"link":"C:\\\\Link"}\n\n');
      res.end();
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: true,
        data: {
          rule: { id: body.id || "rw2", path: body.path || "C:\\Downloads", threshold_mb: body.threshold_mb ?? 50, enabled: body.enabled ?? true },
          removed: true,
          total_count: 0,
        },
      })
    );
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-watch", admin: true, exe_path: "wsmc.exe" })
    );

    const run = async (argv) => {
      const io = captureStreams();
      const rc = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { rc, out: io.getOut(), err: io.getErr() };
    };

    // 1. 布尔开关置于位置参数之前不吞参数（watch add / watch update / dirwatch 别名）
    recorded.length = 0;
    let r = await run(["watch", "add", "--no-notify", "--disabled", "C:\\Downloads", "--threshold-mb", "120", "--note", "dl", "--json"]);
    assert.equal(r.rc, 0, r.err);
    let call = recorded.find((x) => x.url === "/api/cmd/dirwatch.rules_add");
    assert.ok(call);
    assert.equal(call.body.path, "C:\\Downloads");
    assert.equal(call.body.notify, false);
    assert.equal(call.body.enabled, false);
    assert.equal(call.body.threshold_mb, 120);
    assert.equal(call.body.note, "dl");

    recorded.length = 0;
    r = await run(["dirwatch", "update", "--notify", "--disable", "rw1", "--threshold-mb", "80", "--json"]);
    assert.equal(r.rc, 0, r.err);
    call = recorded.find((x) => x.url === "/api/cmd/dirwatch.rules_update");
    assert.ok(call);
    assert.equal(call.body.id, "rw1");
    assert.equal(call.body.notify, true);
    assert.equal(call.body.enabled, false);
    assert.equal(call.body.threshold_mb, 80);

    // 2. watch clear --mode keep_latest --keep 50 必须发送 keep_count 而非 keep
    recorded.length = 0;
    r = await run(["watch", "clear", "--mode", "keep_latest", "--keep", "50", "--dry-run", "--json"]);
    assert.equal(r.rc, 0, r.err);
    call = recorded.find((x) => x.url === "/api/cmd/dirwatch.events_clear");
    assert.ok(call);
    assert.equal(call.body.mode, "keep_latest");
    assert.equal(call.body.keep_count, 50);
    assert.equal(call.body.keep, undefined);
    assert.equal(call.body.dry_run, true);

    // 3. 人类可读格式化输出分支覆盖（非 JSON 裸串）
    const rStatus = await run(["watch", "status"]);
    assert.equal(rStatus.rc, 0, rStatus.err);
    assert.match(rStatus.out, /监控状态/);
    assert.match(rStatus.out, /C:\\Downloads/);

    const rList = await run(["watch", "list"]);
    assert.equal(rList.rc, 0, rList.err);
    assert.match(rList.out, /记录阈值/);
    assert.match(rList.out, /100 MB/);

    const rEvents = await run(["watch", "events", "--limit", "10"]);
    assert.equal(rEvents.rc, 0, rEvents.err);
    assert.match(rEvents.out, /chrome\.exe/);
    assert.match(rEvents.out, /120\.0 MB/);

    const rClear = await run(["watch", "clear", "--mode", "keep_latest", "--keep", "50"]);
    assert.equal(rClear.rc, 0, rClear.err);
    assert.match(rClear.out, /已清理 5 条/);

    const rRead = await run(["watch", "mark-read"]);
    assert.equal(rRead.rc, 0, rRead.err);
    assert.match(rRead.out, /未读计数/);

    // 4. migrate restore 事件流遇到 migrate-dir-ask 应向 stderr 输出问询提示
    const rRestore = await run(["migrate", "restore", "C:\\Link"]);
    assert.equal(rRestore.rc, 0, rRestore.err);
    assert.match(rRestore.err, /\[ASK #9\]/);
    assert.match(rRestore.err, /wsmc migrate reply 9/);

    // 5. watch events / clear 日期范围与时间筛选参数映射
    recorded.length = 0;
    const rEvRange = await run([
      "watch",
      "events",
      "--since",
      "2026-12-01",
      "--until",
      "2026-12-06",
      "--time-query",
      "14:30",
      "--limit",
      "15",
      "--json",
    ]);
    assert.equal(rEvRange.rc, 0, rEvRange.err);
    const evRangeCall = recorded.find((x) => x.url === "/api/cmd/dirwatch.events_list");
    assert.ok(evRangeCall);
    assert.equal(evRangeCall.body.time_query, "14:30");
    assert.equal(evRangeCall.body.limit, 15);
    assert.equal(
      evRangeCall.body.since_ts,
      new Date(2026, 11, 1, 0, 0, 0, 0).getTime() / 1000
    );
    assert.equal(
      evRangeCall.body.until_ts,
      new Date(2026, 11, 6, 23, 59, 59, 999).getTime() / 1000
    );

    recorded.length = 0;
    const rClrRange = await run([
      "watch",
      "clear",
      "--mode",
      "date_range",
      "--since",
      "1700000000",
      "--until",
      "1700086400",
      "--json",
    ]);
    assert.equal(rClrRange.rc, 0, rClrRange.err);
    const clrRangeCall = recorded.find((x) => x.url === "/api/cmd/dirwatch.events_clear");
    assert.ok(clrRangeCall);
    assert.equal(clrRangeCall.body.mode, "date_range");
    assert.equal(clrRangeCall.body.since_ts, 1700000000);
    assert.equal(clrRangeCall.body.until_ts, 1700086400);

    // 6. watch 数值与日期非法输入必须在前置直接返回 INVALID_ARGS，不得静默发往后端
    for (const badArgv of [
      ["watch", "add", "C:\\Downloads", "--threshold-mb", "abc", "--json"],
      ["watch", "add", "C:\\Downloads", "--threshold-mb", "0", "--json"],
      ["watch", "update", "rw1", "--threshold-mb", "1.5", "--json"],
      ["watch", "events", "--limit", "abc", "--json"],
      ["watch", "events", "--limit", "0", "--json"],
      ["watch", "events", "--since", "bad-date", "--json"],
      ["watch", "clear", "--mode", "date_range", "--until", "2026-02-31", "--json"],
    ]) {
      recorded.length = 0;
      const rBad = await run(badArgv);
      assert.equal(rBad.rc, 1, `Expected failure for ${badArgv.join(" ")}`);
      assert.equal(JSON.parse(rBad.out).error.code, "INVALID_ARGS");
      assert.equal(
        recorded.filter((x) => x.url.startsWith("/api/cmd/dirwatch.")).length,
        0,
        `Should reject before calling backend: ${badArgv.join(" ")}`
      );
    }

    // 7. formatTable 应按终端显示宽度（中文双宽）工整对齐每行
    const tbl = formatTable(["状态", "监控目录", "备注"], [["监控中", "C:\\Downloads", "测试"]]);
    const tblLines = tbl.split("\n");
    assert.equal(tblLines.length, 3);
    assert.equal(displayWidth(tblLines[0]), displayWidth(tblLines[1]));
    assert.equal(displayWidth(tblLines[1]), displayWidth(tblLines[2]));
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("snap sort / snap order 与 gui drag 帮助及参数校验覆盖", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, "runtime.json");
  const recorded = [];
  let sortMode = "time-desc";
  let snapOrder = [];

  const mock = await startMockBackend((req, res, body) => {
    recorded.push({ url: req.url, body });
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-snap-order", port: mock.port, admin: true, app_version: "1.2.5" },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/snapshots.set_sort") {
      sortMode = body.mode || "time-desc";
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, snapshot_sort: sortMode } }));
      return;
    }
    if (req.url === "/api/cmd/snapshots.set_order") {
      snapOrder = Array.isArray(body.paths) ? [...body.paths] : [];
      if (body.sort_mode) sortMode = body.sort_mode;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, snapshot_order: [...snapOrder], snapshot_sort: sortMode } }));
      return;
    }
    if (req.url === "/api/cmd/compare.search") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { nodes: [], total: 0, include_unchanged: !!body.include_unchanged } }));
      return;
    }
    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: { code: "UNKNOWN_ACTION", message: "not found" } }));
  });

  try {
    fs.writeFileSync(
      runtimeFile,
      JSON.stringify({ port: mock.port, instance_id: "inst-snap-order", admin: true, exe_path: "wsmc.exe" })
    );
    const run = async (argv) => {
      const io = captureStreams();
      const rc = await runCli(argv, {
        stdout: io.stdout,
        stderr: io.stderr,
        env: { ...process.env, WSMC_RUNTIME_FILE: runtimeFile },
      });
      return { rc, out: io.getOut(), err: io.getErr() };
    };

    // 1. snap sort 正常与非法枚举校验
    let r = await run(["snap", "sort", "manual", "--json"]);
    assert.equal(r.rc, 0, r.err);
    assert.equal(JSON.parse(r.out).data.snapshot_sort, "manual");
    r = await run(["snap", "sort", "time-asc"]);
    assert.equal(r.rc, 0, r.err);
    assert.match(r.out, /time-asc/);
    r = await run(["snap", "sort", "bogus", "--json"]);
    assert.equal(r.rc, 1);
    assert.equal(JSON.parse(r.out).error.code, "INVALID_ARGS");

    // 2. snap order 设置顺序（默认自动切 manual）、清空与缺参校验
    r = await run(["snap", "order", "C:\\snaps\\b.dbz", "C:\\snaps\\a.dbz", "--json"]);
    assert.equal(r.rc, 0, r.err);
    assert.deepEqual(snapOrder, ["C:\\snaps\\b.dbz", "C:\\snaps\\a.dbz"]);
    assert.equal(sortMode, "manual");

    r = await run(["snap", "order", "--clear", "--mode", "time-desc"]);
    assert.equal(r.rc, 0, r.err);
    assert.deepEqual(snapOrder, []);
    assert.equal(sortMode, "time-desc");
    assert.match(r.out, /共 0 条/);

    r = await run(["snap", "order", "--json"]);
    assert.equal(r.rc, 1);
    assert.equal(JSON.parse(r.out).error.code, "INVALID_ARGS");

    r = await run(["snap", "order", "--clear", "C:\\snaps\\a.dbz", "--json"]);
    assert.equal(r.rc, 1);
    assert.equal(JSON.parse(r.out).error.code, "INVALID_ARGS");

    const rSearchDefault = await run(["diff", "search", "cache", "--json"]);
    assert.equal(rSearchDefault.rc, 0, rSearchDefault.err);
    const searchDefCall = recorded.filter((x) => x.url === "/api/cmd/compare.search").at(-1);
    assert.equal(searchDefCall.body.include_unchanged, false);

    const rSearchInc = await run(["diff", "search", "cache", "--include-unchanged", "--json"]);
    assert.equal(rSearchInc.rc, 0, rSearchInc.err);
    const searchIncCall = recorded.filter((x) => x.url === "/api/cmd/compare.search").at(-1);
    assert.equal(searchIncCall.body.include_unchanged, true);

    assert.ok(computeGuiActClientTimeoutMs([{ action: "point" }], null) >= 90000);

    // 3. 帮助文档中英文完整覆盖新子命令与语义拖放选项
    const hSnap = await run(["help", "snap"]);
    assert.equal(hSnap.rc, 0);
    assert.match(hSnap.out, /sort/);
    assert.match(hSnap.out, /order/);

    const hDragEn = await run(["help", "gui", "drag", "--lang", "en"]);
    assert.equal(hDragEn.rc, 0);
    assert.match(hDragEn.out, /--to-ref/);
    assert.match(hDragEn.out, /--to-folder/);
    assert.match(hDragEn.out, /--position/);
    assert.doesNotMatch(hDragEn.out, /[\u4e00-\u9fff]/);
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("snap.list 人读格式展示定时 #编号并兼容旧自动快照（不再显示空间阈值）", () => {
  const txt = formatHumanResult("snap.list", [
    {
      root: "C:\\",
      scanned_at: 1735689600,
      total_size: 4096,
      trigger_kind: "free_below",
      auto_source: "free_below",
      schedule_run_id: 12,
      path: "C:\\snaps\\run12.dbz",
    },
    {
      root: "D:\\",
      scanned_at: 1735689500,
      total_size: 2048,
      trigger_kind: "free_below",
      auto_source: "free_below",
      schedule_run_id: null,
      path: "C:\\snaps\\legacy.dbz",
    },
    {
      root: "E:\\",
      scanned_at: 1735689400,
      total_size: 1024,
      trigger_kind: "",
      auto_source: "",
      schedule_run_id: null,
      path: "C:\\snaps\\manual.dbz",
    },
  ]);
  assert.match(txt, /定时 #12/);
  assert.doesNotMatch(txt, /空间阈值/);
  assert.match(txt, /定时/);
  assert.match(txt, /手动/);
});

test("discover: ensureBackend reaches readRuntimeState temp-dir fallback when runtimeFile and WSMC_RUNTIME_FILE are omitted", async () => {
  const dir = makeTempDir("wsmc-temp-fallback-");
  const fakeLocalApp = path.join(dir, "localapp");
  const fakeTmpRoot = path.join(dir, "tmp");
  const fallbackDir = path.join(fakeTmpRoot, "WhoShitsOnMyC");
  const fallbackRuntime = path.join(fallbackDir, "runtime.json");
  fs.mkdirSync(fakeLocalApp, { recursive: true });
  fs.mkdirSync(fallbackDir, { recursive: true });

  const mock = await startMockBackend((req, res) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: { instance_id: "inst-temp-fallback", admin: false, busy: false, app_version: "1.2.5" },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  const oldTemp = process.env.TEMP;
  const oldTmp = process.env.TMP;
  const oldTmpDir = process.env.TMPDIR;
  try {
    process.env.TEMP = fakeTmpRoot;
    process.env.TMP = fakeTmpRoot;
    process.env.TMPDIR = fakeTmpRoot;
    fs.writeFileSync(
      fallbackRuntime,
      JSON.stringify({
        port: mock.port,
        instance_id: "inst-temp-fallback",
        exe_path: "D:\\Tools\\wsmc.exe",
        admin: false,
      })
    );

    const cleanEnv = { LOCALAPPDATA: fakeLocalApp };
    const found = await ensureBackend({ autoStart: false, env: cleanEnv });
    assert.equal(found.port, mock.port);
    assert.equal(found.instance_id, "inst-temp-fallback");

    const missingFile = path.join(dir, "missing-runtime.json");
    await assert.rejects(
      () => ensureBackend({ autoStart: false, env: { ...cleanEnv, WSMC_RUNTIME_FILE: missingFile } }),
      (err) => err && err.code === "BACKEND_OFFLINE"
    );
    await assert.rejects(
      () => ensureBackend({ runtimeFile: missingFile, autoStart: false, env: cleanEnv }),
      (err) => err && err.code === "BACKEND_OFFLINE"
    );
  } finally {
    if (oldTemp === undefined) delete process.env.TEMP;
    else process.env.TEMP = oldTemp;
    if (oldTmp === undefined) delete process.env.TMP;
    else process.env.TMP = oldTmp;
    if (oldTmpDir === undefined) delete process.env.TMPDIR;
    else process.env.TMPDIR = oldTmpDir;
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("discover: parseAutoStartTaskXml decodes UTF-8 and explicit Windows codepages without blind guessing", () => {
  const utf8Xml = Buffer.from(
    '<?xml version="1.0" encoding="UTF-16"?><Task><Principals><Principal><RunLevel>HighestAvailable</RunLevel></Principal></Principals><Settings><Enabled>true</Enabled></Settings><Actions><Exec><Command>F:\\个人项目\\日本語\\한글\\wsmc-v1.2.5.exe</Command><Arguments>--backend</Arguments></Exec></Actions></Task>',
    "utf8"
  );
  const parsedUtf8 = parseAutoStartTaskXml(utf8Xml, { codePages: [936] });
  assert.equal(parsedUtf8.command, "F:\\个人项目\\日本語\\한글\\wsmc-v1.2.5.exe");

  const prefix = Buffer.from(
    '<?xml version="1.0" encoding="UTF-16"?><Task><Principals><Principal><RunLevel>HighestAvailable</RunLevel></Principal></Principals><Settings><Enabled>true</Enabled></Settings><Actions><Exec><Command>F:\\',
    "ascii"
  );
  const gbkChinese = Buffer.from([0xb8, 0xf6, 0xc8, 0xcb, 0xcf, 0xee, 0xc4, 0xbf]);
  const suffix = Buffer.from(
    '\\WhoShitsonMyC\\dist\\wsmc-v1.2.5.exe</Command><Arguments>--backend</Arguments></Exec></Actions></Task>',
    "ascii"
  );
  const parsedGbk = parseAutoStartTaskXml(Buffer.concat([prefix, gbkChinese, suffix]), { codePages: [936] });
  assert.equal(parsedGbk.installed, true);
  assert.equal(parsedGbk.enabled, true);
  assert.equal(parsedGbk.highestPrivileges, true);
  assert.equal(parsedGbk.command, "F:\\个人项目\\WhoShitsonMyC\\dist\\wsmc-v1.2.5.exe");

  const sjisTool = Buffer.from([0x83, 0x63, 0x81, 0x5b, 0x83, 0x8b]);
  const parsedSjis = parseAutoStartTaskXml(Buffer.concat([prefix, sjisTool, suffix]), { codePages: [932] });
  assert.equal(parsedSjis.command, "F:\\ツール\\WhoShitsonMyC\\dist\\wsmc-v1.2.5.exe");
});

test("diff history & clear-history: routes delete.history/delete.clear_history, formats table, and provides offline help", async () => {
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const seen = [];
  const mock = await startMockBackend((req, res, body) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-del-hist", port: mock.port, admin: false } }));
      return;
    }
    if (req.url === "/api/cmd/delete.history") {
      seen.push({ url: req.url, body });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            ok: true,
            total: 2,
            matched: 1,
            log_path: "C:\\Users\\Alice\\AppData\\Local\\WhoShitsOnMyC\\delete_history.json",
            items: [
              {
                id: "d_1",
                ts: 1796832000,
                source: "cli",
                op: "batch",
                mode: "recycle",
                status: "failed",
                path: "C:\\Temp\\locked.dat",
                root: "C:\\",
                rel_path: "Temp\\locked.dat",
                size: 2048,
                code: "recycle:120",
                error: "权限被拒绝",
              },
            ],
          },
        })
      );
      return;
    }
    if (req.url === "/api/cmd/delete.clear_history") {
      seen.push({ url: req.url });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          data: {
            ok: true,
            cleared: 2,
            log_path: "C:\\Users\\Alice\\AppData\\Local\\WhoShitsOnMyC\\delete_history.json",
          },
        })
      );
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: process.pid, instance_id: "inst-del-hist" }));
    const oldRt = process.env.WSMC_RUNTIME_FILE;
    process.env.WSMC_RUNTIME_FILE = runtimeFile;
    try {
      const capHelp = captureStreams();
      const rcHelp = await runCli(["help", "diff", "history"], { stdout: capHelp.stdout, stderr: capHelp.stderr });
      assert.equal(rcHelp, 0);
      assert.match(capHelp.getOut(), /delete_history\.json/);

      const capHist = captureStreams();
      const rcHist = await runCli(["diff", "history", "--status", "failed", "--source", "cli", "--limit", "20"], {
        stdout: capHist.stdout,
        stderr: capHist.stderr,
      });
      assert.equal(rcHist, 0);
      assert.match(capHist.getOut(), /delete_history\.json/);
      assert.match(capHist.getOut(), /locked\.dat/);
      assert.match(capHist.getOut(), /recycle:120/);

      const capClear = captureStreams();
      const rcClear = await runCli(["diff", "clear-history"], {
        stdout: capClear.stdout,
        stderr: capClear.stderr,
      });
      assert.equal(rcClear, 0);
      assert.match(capClear.getOut(), /已清空 2 条删除日志/);

      assert.equal(seen.length, 2);
      assert.equal(seen[0].body.status, "failed");
      assert.equal(seen[0].body.source, "cli");
      assert.equal(seen[0].body.limit, 20);
      assert.equal(seen[1].url, "/api/cmd/delete.clear_history");
    } finally {
      if (oldRt === undefined) delete process.env.WSMC_RUNTIME_FILE;
      else process.env.WSMC_RUNTIME_FILE = oldRt;
    }
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("diff --status compatibility (preheat vs history) & history arg validation & client timeout", async () => {
  const { BackendClient } = await import("../lib/client.js");
  const { parseArgv } = await import("../lib/commands.js");

  // 1) BackendClient 默认超时 >= 1260000ms，覆盖双确认窗 2×600s + 余量
  const defaultClient = new BackendClient(12345);
  assert.ok(defaultClient.timeoutMs >= 1260000);

  // 2) --status 向后兼容与上下文消费
  const p1 = parseArgv(["diff", "preheat", "--status"]);
  assert.deepEqual(p1.positional, ["diff", "preheat"]);
  assert.equal(p1.flags.status, true);

  const p2 = parseArgv(["diff", "--status", "preheat"]);
  assert.deepEqual(p2.positional, ["diff", "preheat"]);
  assert.equal(p2.flags.status, true);

  const p3 = parseArgv(["diff", "preheat", "--status", "--old", "a.dbz"]);
  assert.deepEqual(p3.positional, ["diff", "preheat"]);
  assert.equal(p3.flags.status, true);
  assert.equal(p3.flags.old, "a.dbz");

  const p4 = parseArgv(["diff", "history", "--status", "failed", "locked"]);
  assert.deepEqual(p4.positional, ["diff", "history", "locked"]);
  assert.equal(p4.flags.status, "failed");

  // 3) diff history 位置参数 query 透传与非法参数拦截
  const dir = makeTempDir();
  const runtimeFile = path.join(dir, RUNTIME_FILENAME);
  const queries = [];
  const mock = await startMockBackend((req, res, body) => {
    if (req.url === "/api/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { instance_id: "inst-status-val", port: mock.port, admin: false } }));
      return;
    }
    if (req.url === "/api/cmd/delete.history") {
      queries.push(body);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, total: 0, matched: 0, items: [] } }));
      return;
    }
    if (req.url === "/api/cmd/compare.preheat_status") {
      queries.push({ action: "preheat_status" });
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, data: { ok: true, status: "ready", enabled: true } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  try {
    fs.writeFileSync(runtimeFile, JSON.stringify({ port: mock.port, pid: process.pid, instance_id: "inst-status-val" }));
    const env = { ...process.env, WSMC_RUNTIME_FILE: runtimeFile };

    const ioPreheat = captureStreams();
    assert.equal(await runCli(["diff", "--status", "preheat"], { stdout: ioPreheat.stdout, stderr: ioPreheat.stderr, env }), 0);
    assert.equal(queries[0].action, "preheat_status");

    const ioQuery = captureStreams();
    assert.equal(await runCli(["diff", "history", "Temp\\junk"], { stdout: ioQuery.stdout, stderr: ioQuery.stderr, env }), 0);
    assert.equal(queries[1].query, "Temp\\junk");

    for (const badArgs of [
      ["diff", "history", "--status"],
      ["diff", "history", "--status", "badval"],
      ["diff", "history", "--mode", "badmode"],
      ["diff", "history", "--source", "badsrc"],
      ["diff", "history", "--limit", "0"],
      ["diff", "history", "--limit", "abc"],
      ["diff", "history", "--query"],
    ]) {
      const ioBad = captureStreams();
      const rc = await runCli(badArgs, { stdout: ioBad.stdout, stderr: ioBad.stderr, env });
      assert.equal(rc, 1, `expected INVALID_ARGS for ${badArgs.join(" ")}`);
      assert.match(ioBad.getErr(), /\[INVALID_ARGS\]/);
    }
  } finally {
    await mock.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

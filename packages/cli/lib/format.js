/**
 * 人类可读终端输出与结构化 JSON 输出格式化工具。
 */

import { displayWidth, formatSettingsSchemaText, padDisplay } from "./help.js";

export function snapshotDisplaySize(snap) {
  if (!snap || typeof snap !== "object") return 0;
  if (typeof snap.display_size === "number" && Number.isFinite(snap.display_size)) {
    return snap.display_size;
  }
  if (snap.actual_size_recorded && snap.actual_size_total != null) {
    return Number(snap.actual_size_total) || 0;
  }
  return Number(snap.total_size ?? snap.total_bytes ?? snap.size ?? 0) || 0;
}

export function formatBytes(bytes, { signed = false } = {}) {
  const raw = Number(bytes || 0);
  const sign = raw < 0 ? "-" : signed && raw > 0 ? "+" : "";
  let val = Math.abs(raw);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let u = 0;
  while (val >= 1024 && u < units.length - 1) {
    val /= 1024;
    u += 1;
  }
  const num = u === 0 ? String(Math.round(val)) : val < 100 ? val.toFixed(2) : val.toFixed(1);
  return `${sign}${num} ${units[u]}`;
}

export function formatTimestamp(ts) {
  if (!ts) return "-";
  const ms = Number(ts) > 1e12 ? Number(ts) : Number(ts) * 1000;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return String(ts);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export function formatTable(headers, rows) {
  const widths = headers.map((h, i) =>
    Math.max(displayWidth(h), ...rows.map((r) => displayWidth(r[i] ?? "")))
  );
  const line = (cols) => cols.map((c, i) => padDisplay(c ?? "", widths[i])).join("  ");
  return [line(headers), widths.map((w) => "-".repeat(w)).join("  "), ...rows.map(line)].join("\n");
}

export function writeJson(stream, obj) {
  stream.write(`${JSON.stringify(obj, null, 2)}\n`);
}

export function formatHumanResult(kind, data, { lang = "zh" } = {}) {
  if (data == null) return "OK";

  if (kind === "config.schema") {
    return formatSettingsSchemaText(data, { lang });
  }

  if (kind === "status") {
    const rt = data.runtime || {};
    const lines = [
      `状态: ${data.busy ? "忙碌" : "空闲"}`,
      `版本: ${rt.app_version || "-"}`,
      `权限: ${rt.admin ? "管理员" : "普通权限"}`,
      `端口: ${rt.port || "-"}  PID: ${rt.pid || "-"}`,
    ];
    if (typeof data.safety_risk_accepted === "boolean") {
      lines.push(`风险确认: ${data.safety_risk_accepted ? "已同意" : "待确认"}`);
    }
    if (data.active_task) {
      lines.push(`当前任务: ${data.active_task.action} (${data.active_task.state})`);
    }
    if (data.pending_ask && typeof data.pending_ask === "object") {
      const ask = data.pending_ask;
      const askId = ask.ask_id ?? ask.askId ?? "-";
      const askKind = String(ask.kind || "-");
      const procs = Array.isArray(ask.procs) && ask.procs.length ? ask.procs.join(", ") : "无";
      const avail =
        askKind === "switch"
          ? "continue|force|cancel"
          : askKind === "locks" || askKind === "loop"
            ? "continue|cancel"
            : askKind === "nowatch" || askKind === "blocked"
              ? "cancel"
              : "continue|force|cancel";
      lines.push(`待确认询问: #${askId} (类型: ${askKind}  占用进程: ${procs}  回复: wsmc migrate reply ${askId} <${avail}>)`);
    }
    if (data.active_compare) {
      lines.push(`活跃对比: ${data.active_compare.old_path} -> ${data.active_compare.new_path}`);
    }
    return lines.join("\n");
  }

  if (kind === "migrate.reply" && data && typeof data === "object") {
    return `已提交迁移询问回复: #${data.ask_id ?? "-"} -> ${data.action ?? "-"}`;
  }

  if (kind === "scan" && data && typeof data === "object") {
    const snap = data.snapshot;
    const snapPath = snap && typeof snap === "object" ? snap.path : snap;
    const totalBytes = snap && typeof snap === "object" ? snapshotDisplaySize(snap) : 0;
    const files = snap && typeof snap === "object" ? (snap.file_count ?? snap.files ?? "") : "";
    const lines = [
      `扫描完成: ${snapPath || "-"}`,
      `耗时: ${data.elapsed_s ?? "-"}s${totalBytes ? `  总占用: ${formatBytes(totalBytes)}` : ""}${files !== "" ? `  文件数: ${files}` : ""}`,
    ];
    if (data.warning) lines.push(`提示: ${data.warning}`);
    return lines.join("\n");
  }

  if (kind === "snap.list" && Array.isArray(data)) {
    if (!data.length) return "暂无快照记录。";
    const rows = data.map((s) => {
      const runId = Number(s.schedule_run_id);
      const hasAuto = Boolean(String(s.auto_source || s.trigger_kind || "").trim());
      const sourceLabel =
        Number.isInteger(runId) && runId > 0 ? `定时 #${runId}` : hasAuto ? "定时" : "手动";
      return [
        s.root || "-",
        formatTimestamp(s.scanned_at ?? s.created_at ?? s.mtime),
        formatBytes(snapshotDisplaySize(s)),
        sourceLabel,
        s.pinned ? "*" : "",
        s.note || "",
        s.path || "",
      ];
    });
    return formatTable(["路径", "时间", "体积", "来源", "置顶", "备注", "快照文件"], rows);
  }

  if (kind === "snap.sort" && data && typeof data === "object") {
    const mode = data.snapshot_sort || "-";
    return lang === "en" ? `Snapshot sort mode set to: ${mode}` : `已更新快照排序方式: ${mode}`;
  }

  if (kind === "snap.order" && data && typeof data === "object") {
    const cnt = Array.isArray(data.snapshot_order) ? data.snapshot_order.length : 0;
    const mode = data.snapshot_sort || "-";
    return lang === "en"
      ? `Updated snapshot custom order (${cnt} items, sort=${mode}).`
      : `已更新快照自定义顺序（共 ${cnt} 条，当前排序: ${mode}）。`;
  }

  if (kind === "diff.open" || kind === "diff.ls" || kind === "diff.search") {
    const nodes = Array.isArray(data.nodes) ? data.nodes : [];
    const lines = [];
    if (data.summary) {
      const sm = data.summary;
      const totalDelta = sm.total_delta ?? sm.delta_bytes ?? sm.delta ?? 0;
      const oldBytes = (sm.old && sm.old.total_size) ?? sm.old_bytes ?? 0;
      const newBytes = (sm.new && sm.new.total_size) ?? sm.new_bytes ?? 0;
      lines.push(
        `对比汇总: 净变化 ${formatBytes(totalDelta, { signed: true })}  (旧 ${formatBytes(oldBytes)} -> 新 ${formatBytes(newBytes)})`
      );
    }
    if (!nodes.length) {
      lines.push("该目录下无差异项。");
      return lines.join("\n");
    }
    const rows = nodes.map((n) => [
      n.is_dir ? "[DIR]" : "[FILE]",
      formatBytes(n.delta ?? n.delta_bytes ?? 0, { signed: true }),
      formatBytes(n.new_size ?? n.size ?? 0),
      n.path || n.rel_path || n.name || "-",
    ]);
    lines.push(formatTable(["类型", "变化量", "当前体积", "路径"], rows));
    return lines.join("\n");
  }

  if (kind === "diff.history" && data && typeof data === "object") {
    const isEn = lang === "en";
    const items = Array.isArray(data.items) ? data.items : [];
    const total = Number(data.total ?? items.length) || 0;
    const matched = Number(data.matched ?? items.length) || 0;
    const logPath = String(data.log_path || "");
    const lines = [
      isEn
        ? `Delete log: showing ${items.length} of ${matched} matched (${total} total)${logPath ? ` | File: ${logPath}` : ""}`
        : `删除日志: 显示 ${items.length} 条（命中 ${matched} / 总计 ${total} 条）${logPath ? ` | 文件: ${logPath}` : ""}`,
    ];
    if (data.warning) {
      lines.push(`${isEn ? "Warning" : "提示"}: ${data.warning}`);
    }
    if (!items.length) {
      lines.push(isEn ? "No delete log entries." : "暂无删除日志记录。");
      return lines.join("\n");
    }
    const rows = items.map((it) => {
      const srcLabel = it.source === "cli" ? "CLI" : isEn ? "UI" : "界面";
      const modeLabel =
        it.mode === "permanent"
          ? isEn
            ? "Permanent"
            : "彻底删除"
          : isEn
            ? "Recycle"
            : "回收站";
      const statusLabel =
        it.status === "ok"
          ? isEn
            ? "Deleted"
            : "已删除"
          : isEn
            ? `Failed${it.code ? ` (${it.code})` : ""}`
            : `失败${it.code ? ` (${it.code})` : ""}`;
      const sizeText = Number(it.size) > 0 ? formatBytes(it.size) : "-";
      const pathAndErr =
        it.status !== "ok" && it.error
          ? `${it.path || it.rel_path || "-"}  [${it.error}]`
          : it.path || it.rel_path || "-";
      return [
        formatTimestamp(it.ts),
        srcLabel,
        modeLabel,
        statusLabel,
        sizeText,
        pathAndErr,
      ];
    });
    lines.push(
      formatTable(
        isEn
          ? ["Time", "Source", "Mode", "Result", "Size", "Path / Error"]
          : ["时间", "来源", "方式", "结果", "体积", "路径 / 原因"],
        rows
      )
    );
    return lines.join("\n");
  }

  if (kind === "diff.clear-history" && data && typeof data === "object") {
    const isEn = lang === "en";
    const cleared = Number(data.cleared || 0);
    const logPath = String(data.log_path || "");
    return isEn
      ? `Cleared ${cleared} delete log entry(ies)${logPath ? ` (${logPath})` : ""}.`
      : `已清空 ${cleared} 条删除日志${logPath ? `（${logPath}）` : ""}。`;
  }

  if (kind === "schedule.list") {
    const rules = Array.isArray(data.rules) ? data.rules : [];
    if (!rules.length) return "暂无定时扫描任务。";
    const pad2 = (n) => String(Number(n || 0)).padStart(2, "0");
    const wdNames = ["一", "二", "三", "四", "五", "六", "日"];
    const rows = rules.map((r) => {
      const ruleKind = r.kind || r.trigger_type || "time";
      const hhmm = `${pad2(r.hour)}:${pad2(r.minute)}`;
      let desc = "";
      if (ruleKind === "free_below") {
        desc = `剩余 < ${r.threshold_gb} GB`;
      } else if (r.mode === "interval") {
        const unit = String(r.interval_unit || "hour").toLowerCase();
        const unitName = unit === "minute" ? "分钟" : unit === "day" ? "天" : "小时";
        const factor = unit === "minute" ? 1 : unit === "day" ? 1440 : 60;
        const val =
          r.interval_value ??
          r.hours ??
          (r.interval_minutes ? Math.max(1, Math.round(Number(r.interval_minutes) / factor)) : 6);
        desc = `每 ${val} ${unitName}`;
      } else if (r.mode === "weekly") {
        desc = `每周${wdNames[Number(r.weekday || 0)] ?? r.weekday} ${hhmm}`;
      } else {
        desc = `每天 ${hhmm}`;
      }
      return [r.id || "-", r.enabled ? "启用" : "停用", r.root || "-", desc];
    });
    return formatTable(["ID", "状态", "路径", "触发规则"], rows);
  }

  if (kind === "watch.status" && data && typeof data === "object") {
    const isEn = lang === "en";
    const modeLabel =
      data.mode === "etw"
        ? isEn
          ? `Admin ETW (${data.etw_active ? "active" : "standby"})`
          : `管理员 ETW (${data.etw_active ? "运行中" : "待命"})`
        : isEn
          ? "Standard (non-admin)"
          : "普通权限模式";
    const lines = isEn
      ? [
          `Watch Engine: ${data.running ? "running" : "stopped"}`,
          `Attribution: ${modeLabel}`,
          `Rules: ${data.active_count ?? 0} active / ${data.enabled_count ?? 0} enabled / ${data.total_count ?? 0} total  Unread: ${data.unread_count ?? 0}`,
        ]
      : [
          `监控状态: ${data.running ? "运行中" : "未启动"}`,
          `归因模式: ${modeLabel}`,
          `监控规则: 活跃 ${data.active_count ?? 0} / 启用 ${data.enabled_count ?? 0} / 总计 ${data.total_count ?? 0}  未读记录: ${data.unread_count ?? 0}`,
        ];
    const rules = Array.isArray(data.rules) ? data.rules : [];
    if (rules.length) {
      const rows = rules.map((r) => [
        r.id || "-",
        r.enabled ? (r.active ? (isEn ? "active" : "监控中") : isEn ? "enabled" : "已启用") : isEn ? "paused" : "已暂停",
        `${r.threshold_mb ?? "-"} MB`,
        r.notify === false ? (isEn ? "off" : "关") : isEn ? "on" : "开",
        r.path || "-",
        r.note || "",
      ]);
      lines.push(
        formatTable(
          isEn ? ["ID", "Status", "Threshold", "Notify", "Path", "Note"] : ["ID", "状态", "记录阈值", "通知", "监控目录", "备注"],
          rows
        )
      );
    }
    return lines.join("\n");
  }

  if (kind === "watch.list" && data && typeof data === "object") {
    const isEn = lang === "en";
    const rules = Array.isArray(data.rules) ? data.rules : [];
    if (!rules.length) return isEn ? "No watched folders configured." : "暂无目录监控规则。";
    const rows = rules.map((r) => [
      r.id || "-",
      r.enabled ? (r.active ? (isEn ? "active" : "监控中") : isEn ? "enabled" : "已启用") : isEn ? "paused" : "已暂停",
      `${r.threshold_mb ?? "-"} MB`,
      r.notify === false ? (isEn ? "off" : "关") : isEn ? "on" : "开",
      r.path || "-",
      r.note || "",
    ]);
    return formatTable(
      isEn ? ["ID", "Status", "Threshold", "Notify", "Path", "Note"] : ["ID", "状态", "记录阈值", "通知", "监控目录", "备注"],
      rows
    );
  }

  if ((kind === "watch.add" || kind === "watch.update" || kind === "watch.toggle") && data && typeof data === "object") {
    const isEn = lang === "en";
    const r = data.rule || {};
    const verb =
      kind === "watch.add"
        ? isEn
          ? "Added watch rule"
          : "已新增目录监控规则"
        : kind === "watch.update"
          ? isEn
            ? "Updated watch rule"
            : "已更新目录监控规则"
          : r.enabled === false
            ? isEn
              ? "Paused watch rule"
              : "已暂停目录监控规则"
            : isEn
              ? "Enabled watch rule"
              : "已启用目录监控规则";
    return `${verb}: ${r.id || "-"}  ${r.path || ""}  (${isEn ? "threshold" : "阈值"} ${r.threshold_mb ?? "-"} MB)`;
  }

  if (kind === "watch.delete" && data && typeof data === "object") {
    const isEn = lang === "en";
    if (data.removed === false) {
      return isEn ? "Watch rule not found." : "未找到对应的目录监控规则。";
    }
    return isEn
      ? `Deleted watch rule. Remaining rules: ${data.total_count ?? 0}`
      : `已删除目录监控规则，当前剩余规则数: ${data.total_count ?? 0}`;
  }

  if (kind === "watch.events" && data && typeof data === "object") {
    const isEn = lang === "en";
    const events = Array.isArray(data.events) ? data.events : [];
    if (!events.length) return isEn ? "No folder growth events recorded." : "暂无目录增长记录。";
    const rows = events.map((ev) => {
      const procs = Array.isArray(ev.processes)
        ? ev.processes
            .map((p) => (p && p.name ? String(p.name) : ""))
            .filter(Boolean)
            .slice(0, 3)
            .join(", ")
        : "";
      return [
        formatTimestamp(ev.timestamp),
        formatBytes(ev.net_bytes ?? 0, { signed: true }),
        ev.file_count ?? 0,
        procs || (isEn ? "unknown" : "未知"),
        ev.watch_path || "-",
      ];
    });
    return formatTable(
      isEn ? ["Time", "Net Growth", "Files", "Processes", "Folder"] : ["时间", "净增长", "文件数", "写入进程", "监控目录"],
      rows
    );
  }

  if (kind === "watch.clear" && data && typeof data === "object") {
    const isEn = lang === "en";
    if (data.dry_run) {
      return isEn
        ? `[Dry Run] Would remove ${data.removed ?? 0} event(s), ${data.remaining ?? 0} remaining.`
        : `[预览] 将清理 ${data.removed ?? 0} 条记录，保留 ${data.remaining ?? 0} 条。`;
    }
    return isEn
      ? `Cleared ${data.removed ?? 0} watch event(s), ${data.remaining ?? 0} remaining.`
      : `已清理 ${data.removed ?? 0} 条目录增长记录，剩余 ${data.remaining ?? 0} 条。`;
  }

  if (kind === "watch.mark-read" && data && typeof data === "object") {
    return lang === "en" ? "Marked directory watch events as read." : "已清除目录监控未读计数。";
  }

  if (kind === "gui.stop") {
    return lang === "en" ? "AI GUI control stop signal sent." : "已发送停止 AI 界面操控指令。";
  }

  if (kind === "gui.done") {
    return lang === "en" ? "Marked GUI control round as done." : "已标记本轮 GUI 界面操控结束。";
  }

  if (kind === "gui.snapshot" && data && typeof data === "object") {
    const ctx = data.context || {};
    const cmp = ctx.compare || {};
    const tp = ctx.tool_panel || {};
    const focus = data.focus || {};
    const pend = focus.pending_delete || {};
    const elems = Array.isArray(data.elements) ? data.elements : [];
    const lines = [
      `弹窗: ${ctx.active_modal ? `${ctx.active_modal.id || "-"} (${ctx.active_modal.title || "-"})` : "无"}`,
      `对比视图: ${cmp.compared ? `${cmp.mode || "compare"} | 排序=${cmp.sort || "-"} | 筛选=${cmp.filter || "all"} | 根=${cmp.root || "-"}` : "未打开"}`,
      `工具栏: ${tp.open ? `${tp.tab || "-"}` : "收起"}  已勾选: ${Array.isArray(focus.selected_tree_paths) ? focus.selected_tree_paths.length : 0}  待删除: ${pend.count || 0}`,
    ];
    if (elems.length) {
      const rows = elems.map((e) => [
        e.ref || "-",
        e.role || e.tag || "-",
        e.area || "-",
        e.label || "-",
        e.path || e.value || (e.id ? `#${e.id}` : ""),
      ]);
      lines.push(formatTable(["编号", "角色", "区域", "文本", "附加信息"], rows));
    } else {
      lines.push("当前界面无可见可交互元素。");
    }
    return lines.join("\n");
  }

  if (kind === "gui.act" && data && typeof data === "object") {
    const results = Array.isArray(data.results) ? data.results : [];
    const lines = [
      lang === "en"
        ? `Completed GUI steps: ${data.completed_steps ?? results.length}`
        : `已完成界面步骤: ${data.completed_steps ?? results.length}`,
    ];
    if (data.paused_by_user) {
      lines.push(
        lang === "en"
          ? "Paused by user: user is inspecting playback in the desktop window."
          : "用户已暂停演示：正在桌面窗口细看回放内容。"
      );
    }
    for (const r of results) {
      if (!r || typeof r !== "object") continue;
      if (r.requires_user_confirm) {
        lines.push(
          lang === "en"
            ? `- [${r.action}] Protected control (${r.label || "-"}) highlighted for manual confirmation`
            : `- [${r.action}] 命中高危确认保护 (${r.label || "-"})，已标红指向等待用户亲自点击`
        );
      } else {
        const statusWord =
          r.ok === false
            ? lang === "en"
              ? `failed (${r.error || "-"})`
              : `失败 (${r.error || "-"})`
            : lang === "en"
              ? "done"
              : "完成";
        lines.push(`- [${r.action}] ${statusWord}${r.label ? `: ${r.label}` : ""}`);
      }
    }
    if (data.snapshot && typeof data.snapshot === "object") {
      const cnt = data.snapshot.element_count ?? (Array.isArray(data.snapshot.elements) ? data.snapshot.elements.length : 0);
      lines.push(lang === "en" ? `Latest visible elements: ${cnt}` : `最新可见元素数: ${cnt}`);
    }
    return lines.join("\n");
  }

  if (kind === "open-gui" && data && typeof data === "object") {
    if (data.opened === false) {
      return lang === "en" ? "Unable to open desktop window." : "未能打开桌面主窗口。";
    }
    return lang === "en" ? "Desktop window opened or brought to front." : "已打开或前置桌面主窗口。";
  }

  if (typeof data === "string") return data;
  return JSON.stringify(data, null, 2);
}

/* 待删除批量执行（结果归类、逐项进度、二次确认与空间释放汇总） */
"use strict";

/**
 * 把后端 code / 错误文案归成列表状态。
 * @returns {{ status: string, message: string }}
 */
function classifyPendingResult(res, errText) {
  const code = (res && res.code) || "";
  const msg = (res && res.error) || errText || t("deleteFail");
  if (code === "missing") {
    return { status: "missing", message: msg };
  }
  if (code === "blacklist") {
    return { status: "blacklist", message: msg };
  }
  if (
    code === "root" ||
    code === "drive_root" ||
    code === "outside" ||
    code === "invalid" ||
    code === "invalid_root" ||
    code === "root_mismatch" ||
    code === "recycle_unsupported" ||
    code === "recycle_unavailable"
  ) {
    return { status: "blocked", message: msg };
  }
  return { status: "fail", message: msg };
}

/**
 * 卡片上要直接显示的错误详情。
 * 「不存在」的状态标签已把意思说完（后端文案也是同一个意思），不重复一行。
 */
function pendingDetailMessage(it) {
  const res = it && it.result;
  const st = res && res.status;
  if (!st || st === "ok" || st === "missing") return "";
  return String(res.message || "");
}

function pendingStatusLabel(status) {
  if (status === "ok") return t("pendingStatusOk");
  if (status === "missing") return t("pendingStatusMissing");
  if (status === "blacklist") return t("pendingStatusBlacklist");
  if (status === "blocked") return t("pendingStatusBlocked");
  if (status === "fail") return t("pendingStatusFail");
  return "";
}

/** 批量执行的整体进度文案：正在删第几项、已成功与失败各多少。 */
function pendingBatchText() {
  const b = _pending.batch;
  if (!b) return "";
  const cur = Math.min(b.total, b.done + 1);
  let text =
    t("pendingBatchAt", cur, b.total) +
    " | " +
    t("pendingBatchCounts", b.ok, b.fail);
  if (Number(b.released) > 0) {
    text += " | " + t("pendingBatchFreed", fmtBytes(b.released));
  }
  return text;
}

/** 正在删的那一项自己的进度文案：只报它已经删掉多少项；第几项由底部那行负责。 */
function pendingRunningText() {
  const b = _pending.batch;
  if (!b) return "";
  let text = t("pendingDeleting");
  if (Number(b.items) > 0) {
    text += ` | ${t("pendingDeletedItems", Number(b.items).toLocaleString())}`;
  }
  return text;
}

function renderPendingProgress() {
  const box = $("#pendingProgress");
  if (!box) return;
  const rescanBtn = $("#pendingRescanBtn");
  const b = _pending.batch;
  if (!b) {
    // 执行完保留一行汇总（含这次腾出的空间），下一次执行或清空列表时退场
    const last = _pending.lastResult;
    box.classList.toggle("hidden", !last);
    if (!last) {
      if (rescanBtn) rescanBtn.classList.add("hidden");
      return;
    }
    const fillDone = $("#pendingProgressFill");
    if (fillDone) fillDone.style.width = "100%";
    const textDone = $("#pendingProgressText");
    if (textDone) {
      const freed = last.bytes > 0 ? fmtBytes(last.bytes) : "";
      textDone.textContent = t(
        last.finished ? "pendingDoneLine" : "pendingDoneAborted",
        last.ok,
        last.fail,
        freed
      );
    }
    if (rescanBtn) {
      const canRescan = !!(last.ok > 0 && state.compareRoot);
      rescanBtn.classList.toggle("hidden", !canRescan);
      rescanBtn.textContent = t("pendingRescanCurrent");
      rescanBtn.title = canRescan ? t("pendingRescanCurrentTitle", state.compareRoot) : "";
    }
    return;
  }
  if (rescanBtn) rescanBtn.classList.add("hidden");
  box.classList.toggle("hidden", false);
  const fill = $("#pendingProgressFill");
  if (fill) {
    const pct = b.total > 0 ? Math.round((b.done / b.total) * 100) : 0;
    fill.style.width = `${Math.min(100, pct)}%`;
  }
  const text = $("#pendingProgressText");
  if (text) text.textContent = pendingBatchText();
}

let _pendingBatchWaiter = null;
const _pendingEarlyDone = new Map();

function _pendingPathKey(p) {
  if (typeof normWinPathKey === "function") return normWinPathKey(p);
  const s = String(p || "").trim().replace(/\//g, "\\");
  if (!s) return "";
  if (/^[a-zA-Z]:\\*$/.test(s)) return `${s.slice(0, 2).toLowerCase()}\\`;
  return s.replace(/\\+$/, "").toLowerCase();
}

function _pendingSameRoot(a, b) {
  if (!a || !b) return true;
  return _pendingPathKey(a) === _pendingPathKey(b);
}

function _resolveBatchWaiter(payload) {
  const waiter = _pendingBatchWaiter;
  if (!waiter || waiter.settled) return false;
  waiter.settled = true;
  _pendingBatchWaiter = null;
  if (waiter.pollTimer) {
    clearInterval(waiter.pollTimer);
    waiter.pollTimer = null;
  }
  waiter.resolve(payload || {});
  return true;
}

/**
 * 后端推来的逐项进度（既支持彻底删除子树已删项数，也支持 delete.start_batch 逐条状态推进）。
 * 按 task_id 与 root/rel 严格认领，防止前一个任务的尾包串入当前批次。
 */
function onDeleteProgress(payload) {
  const b = _pending.batch;
  if (!b) return;
  const p = payload || {};
  if (b.batchMode) {
    if (b.taskId && p.task_id && String(p.task_id) !== String(b.taskId)) return;
    if (b.itemMap) {
      const relKey = _pendingPathKey(p.rel || p.current || "");
      const list = relKey ? b.itemMap.get(relKey) : null;
      const it = Array.isArray(list) ? list.find((x) => !x._batchSettled) || list[0] : list;
      if (it) {
        if (typeof p.item_ok === "boolean") {
          const targets = Array.isArray(list) ? list : [it];
          for (const target of targets) {
            if (target._batchSettled) continue;
            target._batchSettled = true;
            if (p.item_ok) {
              b.ok += 1;
              if (b.countedIds && b.countedIds.has(target.id)) {
                b.released += Math.max(0, Number(target.size) || 0);
              }
              target.result = {
                status: "ok",
                message: b.permanent ? t("deletedPermanent") : t("deletedRecycle"),
              };
              if (typeof markSessionDeleted === "function") {
                markSessionDeleted(target.root, target.rel, b.permanent);
              }
            } else {
              b.fail += 1;
              target.result = classifyPendingResult({
                code: p.item_code || "",
                error: p.item_error || "",
              });
            }
            b.done += 1;
            refreshPendingRow(target);
          }
          b.currentId = "";
          b.items = 0;
          renderPendingProgress();
          return;
        }
        const prevId = b.currentId;
        b.currentId = it.id;
        b.currentRoot = it.root;
        b.currentRel = it.rel;
        b.items = Number(p.items) || 0;
        if (prevId !== it.id) {
          refreshPendingRow(it);
          return;
        }
      }
    }
  }
  if (!b.currentId) return;
  if (!_pendingSameRoot(p.root, b.currentRoot)) return;
  if (_pendingPathKey(p.rel) !== _pendingPathKey(b.currentRel)) return;
  b.items = Number(p.items) || 0;
  // 只动这一行：整表重渲染会把滚动位置与展开态一起抖掉
  const list = $("#pendingList");
  if (!list) return;
  const rows = list.querySelectorAll(".pending-item");
  for (const row of rows) {
    if (row.getAttribute("data-id") !== b.currentId) continue;
    const meta = row.querySelector(".pending-item-meta");
    if (meta) meta.textContent = pendingRunningText();
    return;
  }
}

/** 唯一后端批量删除长任务完成事件回流（按 task_id 精准匹配与早到缓冲）。 */
function onDeleteBatchDone(payload) {
  const p = payload || {};
  const tid = String(p.task_id || "");
  const waiter = _pendingBatchWaiter;
  if (waiter) {
    if (waiter.taskId) {
      if (!tid || tid === waiter.taskId) {
        _resolveBatchWaiter(p);
      }
      return;
    }
    // startRes 尚未返回：按 task_id 缓冲，避免前一个已结束任务的尾包抢先结算本次批次
    if (tid) {
      _pendingEarlyDone.set(tid, p);
      if (_pendingEarlyDone.size > 16) {
        const firstKey = _pendingEarlyDone.keys().next().value;
        _pendingEarlyDone.delete(firstKey);
      }
    } else {
      _resolveBatchWaiter(p);
    }
    return;
  }
  if (tid) {
    _pendingEarlyDone.set(tid, p);
    if (_pendingEarlyDone.size > 16) {
      const firstKey = _pendingEarlyDone.keys().next().value;
      _pendingEarlyDone.delete(firstKey);
    }
  }
}

/** 兜底解除批量删除等待：处理 task-failed / task-cancelled / backend-shutdown 与 SSE 重连 state-snapshot。 */
function onDeleteBatchTaskEvent(event, payload) {
  const waiter = _pendingBatchWaiter;
  if (!waiter || waiter.settled) return;
  const p = payload || {};
  if (event === "backend-shutdown") {
    _resolveBatchWaiter({
      ok: false,
      aborted: true,
      error: t("deleteFail"),
      results: [],
      errors: [],
    });
    return;
  }
  if (event === "task-failed" || event === "task-cancelled") {
    const tid = String(p.task_id || "");
    const termPayload = {
      task_id: tid,
      ok: false,
      cancelled: event === "task-cancelled",
      aborted: event === "task-failed",
      error: String(p.error || p.message || t("deleteFail")),
      results: [],
      errors: [],
    };
    if (waiter.taskId) {
      if (!tid || tid === waiter.taskId) {
        _resolveBatchWaiter(termPayload);
      }
      return;
    }
    if (tid) {
      _pendingEarlyDone.set(tid, termPayload);
      if (_pendingEarlyDone.size > 16) {
        const firstKey = _pendingEarlyDone.keys().next().value;
        _pendingEarlyDone.delete(firstKey);
      }
    } else {
      _resolveBatchWaiter(termPayload);
    }
    return;
  }
  if (event === "state-snapshot" && waiter.taskId) {
    const active = p.active_task;
    if (!active || String(active.task_id || "") !== waiter.taskId) {
      _resolveBatchWaiter({
        ok: false,
        aborted: true,
        error: t("deleteFail"),
        results: [],
        errors: [],
      });
    }
  }
}

async function executePendingDeletes() {
  if (_pending.executing) return;
  if (!state.api || (!state.api.delete_batch && !state.api.delete_path)) {
    toast(t("deleteFail"), true);
    return;
  }
  // 已成功的不再重试；失败/缺失等可再执行。
  // 按当前列表的显示顺序执行，让正在删的那一行与进度看上去对得上
  const items = sortedPendingItems(
    _pending.items.filter((it) => !it.result || it.result.status !== "ok")
  );
  if (!items.length) {
    toast(t("pendingEmpty"));
    return;
  }
  const permanent = !!_pending.permanent;
  const n = items.length;
  if (permanent) {
    const ok1 = await showConfirmDialog({
      title: t("deletePermanentTitle"),
      message: t("pendingExecutePermanentConfirm", n),
      okText: t("deletePermanent"),
      danger: true,
    });
    if (!ok1) return;
    const ok2 = await showConfirmDialog({
      title: t("deletePermanentTitle"),
      message: t("pendingExecutePermanentAgain", n),
      okText: t("deletePermanent"),
      danger: true,
    });
    if (!ok2) return;
  } else {
    const ok = await showConfirmDialog({
      title: t("deleteTitle"),
      message: t("pendingExecuteConfirm", n),
      okText: t("deleteToRecycle"),
      danger: true,
    });
    if (!ok) return;
  }

  _pending.executing = true;
  _pending.lastResult = null;
  // 父项的大小是子树合计，父子同时入队时不能再把子项算一遍，否则腾出量偏大
  const countedIds = new Set(
    items
      .filter((it) => !items.some((o) => pendingPathUnder(it.full, o.full)))
      .map((it) => it.id)
  );
  _pending.batch = {
    total: n,
    done: 0,
    ok: 0,
    fail: 0,
    released: 0,
    currentId: "",
    currentRoot: "",
    currentRel: "",
    items: 0,
    permanent,
    batchMode: false,
    itemMap: null,
    countedIds,
  };
  updatePendingBadge();
  renderPendingProgress();
  let okCount = 0;
  let failCount = 0;
  let released = 0; // 成功项按列表显示的大小汇总，即这次腾出的空间
  // 待删列表能跨多次对比累积；与当前对比根不同的项，后端一定拒绝，
  // 提前一次标记掉，不再逐项发起注定失败的调用。
  // 这里只做跳过，真正允不允许删仍然后端说了算。
  const curRoot = String((state && state.compareRoot) || "");
  const offRoot = curRoot
    ? items.filter((it) => it.root && !_pendingSameRoot(it.root, curRoot))
    : [];
  const runnable = offRoot.length
    ? items.filter((it) => !offRoot.includes(it))
    : items;
  let completed = false;
  try {
    if (offRoot.length) {
      // 先集中标记，不发起调用
      for (const it of offRoot) {
        failCount += 1;
        _pending.batch.done += 1;
        it.result = { status: "blocked", message: t("pendingOffRoot") };
      }
      _pending.batch.fail = failCount;
      for (const it of offRoot) refreshPendingRow(it);
      renderPendingProgress();
      toastWarn(t("pendingOffRootNotice", offRoot.length));
    }

    if (runnable.length && typeof state.api.delete_batch === "function") {
      // 双进程唯一后端模式：走 delete.start_batch 独占长任务锁，严格按 task_id 认领事件并带断线兜底
      const groups = new Map();
      for (const it of runnable) {
        const gKey = _pendingPathKey(it.root || curRoot);
        if (!groups.has(gKey)) {
          groups.set(gKey, { root: it.root || curRoot, items: [] });
        }
        groups.get(gKey).items.push(it);
      }
      const groupList = Array.from(groups.values());
      let anyCancelled = false;
      let anyAborted = false;
      for (let gIdx = 0; gIdx < groupList.length; gIdx += 1) {
        const group = groupList[gIdx];
        const itemMap = new Map();
        for (const it of group.items) {
          delete it._batchSettled;
          const rk = _pendingPathKey(it.rel);
          if (!itemMap.has(rk)) itemMap.set(rk, []);
          itemMap.get(rk).push(it);
        }
        _pending.batch.batchMode = true;
        _pending.batch.taskId = "";
        _pending.batch.itemMap = itemMap;
        _pending.batch.currentRoot = group.root;

        let resolveDone;
        const donePromise = new Promise((resolve) => {
          resolveDone = resolve;
        });
        const waiter = {
          taskId: "",
          settled: false,
          pollTimer: null,
          resolve: resolveDone,
        };
        _pendingBatchWaiter = waiter;

        let startRes;
        try {
          startRes = await state.api.delete_batch(
            group.root,
            group.items.map((it) => ({
              rel_path: it.rel,
              size: Math.max(0, Number(it.size) || 0),
              is_dir: !!it.isDir,
            })),
            permanent
          );
        } catch (err) {
          startRes = { error: String(err || t("deleteFail")) };
        }
        if (!startRes || startRes.error || startRes.ok === false) {
          _pendingBatchWaiter = null;
          anyAborted = true;
          const errMsg = (startRes && startRes.error) || t("deleteFail");
          for (const remGroup of groupList.slice(gIdx)) {
            for (const it of remGroup.items) {
              if (it._batchSettled) continue;
              it._batchSettled = true;
              _pending.batch.fail += 1;
              _pending.batch.done += 1;
              it.result = classifyPendingResult(startRes, errMsg);
              refreshPendingRow(it);
            }
          }
          okCount = _pending.batch.ok;
          failCount = _pending.batch.fail;
          released = _pending.batch.released;
          renderPendingProgress();
          toast(errMsg, true);
          break;
        }

        const taskId = String(startRes.task_id || "");
        waiter.taskId = taskId;
        _pending.batch.taskId = taskId;
        if (taskId && _pendingEarlyDone.has(taskId)) {
          const early = _pendingEarlyDone.get(taskId);
          _pendingEarlyDone.delete(taskId);
          _resolveBatchWaiter(early);
        } else if (
          !waiter.settled &&
          taskId &&
          state.api &&
          typeof state.api.get_backend_status === "function"
        ) {
          // 兜底健康巡检：防止极端 SSE 静默断开导致界面永久挂在执行态
          waiter.pollTimer = setInterval(() => {
            if (waiter.settled) return;
            Promise.resolve(state.api.get_backend_status())
              .then((st) => {
                if (waiter.settled) return;
                if (!st || st.error) return;
                const active = st.active_task;
                if (!active || String(active.task_id || "") !== taskId) {
                  _resolveBatchWaiter({
                    ok: false,
                    aborted: true,
                    error: t("deleteFail"),
                    results: [],
                    errors: [],
                  });
                }
              })
              .catch(() => {});
          }, 5000);
        }

        const donePayload = await donePromise;
        if (taskId) _pendingEarlyDone.delete(taskId);
        const resRows = Array.isArray(donePayload && donePayload.results)
          ? donePayload.results
          : [];
        const byRel = new Map();
        for (const row of resRows) {
          if (row && row.rel_path != null) {
            byRel.set(_pendingPathKey(row.rel_path), row);
          }
        }
        const okRelSet = new Set(
          Array.isArray(donePayload && donePayload.deleted_rels)
            ? donePayload.deleted_rels.map(_pendingPathKey)
            : []
        );
        const errByRel = new Map();
        for (const eRow of Array.isArray(donePayload && donePayload.errors) ? donePayload.errors : []) {
          if (eRow && eRow.rel_path != null) {
            errByRel.set(_pendingPathKey(eRow.rel_path), eRow);
          }
        }
        const fallbackErr = (donePayload && donePayload.error) || t("deleteFail");
        for (const it of group.items) {
          const rk = _pendingPathKey(it.rel);
          if (it._batchSettled) {
            delete it._batchSettled;
            continue;
          }
          const row = byRel.get(rk);
          if ((row && row.ok === true) || okRelSet.has(rk)) {
            _pending.batch.ok += 1;
            if (countedIds.has(it.id)) {
              _pending.batch.released += Math.max(0, Number(it.size) || 0);
            }
            it.result = {
              status: "ok",
              message: permanent ? t("deletedPermanent") : t("deletedRecycle"),
            };
            if (typeof markSessionDeleted === "function") {
              markSessionDeleted(it.root, it.rel, permanent);
            }
            _pending.batch.done += 1;
          } else if (row || errByRel.has(rk)) {
            _pending.batch.fail += 1;
            it.result = classifyPendingResult(row || errByRel.get(rk));
            _pending.batch.done += 1;
          } else if (!(donePayload && donePayload.cancelled)) {
            _pending.batch.fail += 1;
            it.result = classifyPendingResult(null, fallbackErr);
            _pending.batch.done += 1;
          }
          delete it._batchSettled;
          refreshPendingRow(it);
        }
        okCount = _pending.batch.ok;
        failCount = _pending.batch.fail;
        released = _pending.batch.released;
        renderPendingProgress();
        if (donePayload && donePayload.cancelled) {
          anyCancelled = true;
          break;
        }
        if (donePayload && (donePayload.aborted || donePayload.ok === false)) {
          anyAborted = true;
          for (const remGroup of groupList.slice(gIdx + 1)) {
            for (const it of remGroup.items) {
              if (it._batchSettled) {
                delete it._batchSettled;
                continue;
              }
              _pending.batch.fail += 1;
              _pending.batch.done += 1;
              it.result = classifyPendingResult(donePayload, fallbackErr);
              refreshPendingRow(it);
            }
          }
          okCount = _pending.batch.ok;
          failCount = _pending.batch.fail;
          released = _pending.batch.released;
          renderPendingProgress();
          break;
        }
      }
      completed = !anyCancelled && !anyAborted;
    } else {
      for (const it of runnable) {
        _pending.batch.currentId = it.id;
        _pending.batch.currentRoot = it.root;
        _pending.batch.currentRel = it.rel;
        _pending.batch.items = 0;
        // 只重画当前行，不滚动跟随：小文件几十毫秒就过、大目录要几秒，
        // 跟着跳会让人看不出删到哪儿了
        refreshPendingRow(it);
        try {
          const res = await state.api.delete_path(it.root, it.rel, permanent);
          if (res && res.error) {
            failCount += 1;
            it.result = classifyPendingResult(res);
          } else if (!res || res.ok !== true) {
            // 桥接没给出明确结果时不能当成删成功，否则腾出量会虚高
            failCount += 1;
            it.result = classifyPendingResult(null, t("deleteFail"));
          } else {
            okCount += 1;
            if (countedIds.has(it.id)) {
              released += Math.max(0, Number(it.size) || 0);
            }
            it.result = {
              status: "ok",
              message: permanent ? t("deletedPermanent") : t("deletedRecycle"),
            };
            if (typeof markSessionDeleted === "function") {
              markSessionDeleted(it.root, it.rel, permanent);
            }
          }
        } catch (e) {
          failCount += 1;
          it.result = classifyPendingResult(null, String(e) || t("deleteFail"));
        }
        _pending.batch.done += 1;
        _pending.batch.ok = okCount;
        _pending.batch.fail = failCount;
        _pending.batch.released = released;
        renderPendingProgress();
        // 先摘掉「正在删」再重画这一行，让它立刻显示结果与原因
        _pending.batch.currentId = "";
        refreshPendingRow(it);
      }
      completed = true;
    }
  } finally {
    if (_pendingBatchWaiter && _pendingBatchWaiter.pollTimer) {
      clearInterval(_pendingBatchWaiter.pollTimer);
      _pendingBatchWaiter.pollTimer = null;
    }
    _pendingBatchWaiter = null;
    _pending.executing = false;
    _pending.batch = null;
    // 存原始数字而不是已翻译的句子，切语言时能重新生成
    _pending.lastResult =
      okCount > 0 || failCount > 0
        ? { ok: okCount, fail: failCount, bytes: released, finished: completed }
        : null;
    renderPendingProgress();
    renderPendingList();
    if (typeof refreshDeleteHistoryCount === "function") {
      refreshDeleteHistoryCount();
    }
  }
  // 立即提示只讲做了什么，腾出多少由底部那行常驻汇总负责，避免两处说同一件事
  if (okCount > 0 && failCount === 0) {
    toast(t(permanent ? "deletedPermanentNotice" : "deletedRecycleNotice", okCount));
  } else if (okCount > 0 || failCount > 0) {
    const severe = okCount === 0 && failCount > 0;
    toast(
      severe
        ? t("pendingPartial", okCount, failCount)
        : t("pendingPartialNotice", okCount, failCount),
      severe ? "error" : "warn"
    );
  }
}

/* ---- 删除日志视图（待删除面板二级页签，新旧版 UI 共用） ---------------- */

let _pendingViewMode = "queue";
let _deleteHistoryItems = [];
let _deleteHistoryTotal = 0;
let _deleteHistoryTruncated = false;
let _deleteHistoryLogPath = "";
let _deleteHistoryFilter = "all";
let _deleteHistoryQuery = "";
let _deleteHistoryRecoveryWarned = false;
let _deleteHistoryWired = false;
let _deleteHistoryReqSeq = 0;
let _deleteHistorySearchTimer = null;

function _fmtDeleteHistoryTime(ts) {
  if (typeof formatHistoryTime === "function") return formatHistoryTime(ts);
  if (!ts) return "-";
  const d = new Date(Number(ts) > 1e12 ? Number(ts) : Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "-";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function _deleteHistoryParentDir(fullPathStr) {
  const s = String(fullPathStr || "").trim().replace(/[\\/]+$/, "");
  if (!s) return "";
  const idx = Math.max(s.lastIndexOf("\\"), s.lastIndexOf("/"));
  if (idx <= 0) return s;
  if (idx === 2 && s[1] === ":") return `${s.slice(0, 2)}\\`;
  return s.slice(0, idx);
}

function updateDeleteHistoryCount(n) {
  const count = $("#pendingHistoryCount");
  if (count) count.textContent = n > 0 ? `(${n})` : "";
}

function _syncPendingTabsThumb(mode) {
  const bar = $("#pendingTabsBar");
  if (!bar) return;
  const idx = mode === "history" ? 1 : 0;
  if (typeof syncSegThumb === "function") {
    syncSegThumb(bar, idx, 2);
  }
}

function switchPendingView(mode) {
  const next = mode === "history" ? "history" : "queue";
  _pendingViewMode = next;
  const listBtn = $("#pendingViewListBtn");
  const histBtn = $("#pendingViewHistoryBtn");
  const queueView = $("#pendingQueueView");
  const histView = $("#pendingHistoryView");
  const isHist = next === "history";
  if (listBtn) {
    listBtn.classList.toggle("active", !isHist);
    listBtn.setAttribute("aria-selected", !isHist ? "true" : "false");
  }
  if (histBtn) {
    histBtn.classList.toggle("active", isHist);
    histBtn.setAttribute("aria-selected", isHist ? "true" : "false");
  }
  if (queueView) queueView.classList.toggle("hidden", isHist);
  if (histView) histView.classList.toggle("hidden", !isHist);
  _syncPendingTabsThumb(next);
  if (isHist) {
    refreshDeleteHistory();
  }
}

function _deleteHistoryMatchesFilter(rec) {
  if (!rec) return false;
  const f = _deleteHistoryFilter || "all";
  if (f === "ok" && rec.status !== "ok") return false;
  if (f === "failed" && rec.status !== "failed") return false;
  if (f === "recycle" && rec.mode !== "recycle") return false;
  if (f === "permanent" && rec.mode !== "permanent") return false;
  if (f === "cli" && rec.source !== "cli") return false;
  if (f === "gui" && rec.source !== "gui") return false;
  const q = _deleteHistoryQuery.trim().toLowerCase();
  if (q) {
    const hay = [
      String(rec.path || ""),
      String(rec.rel_path || ""),
      String(rec.root || ""),
      String(rec.code || ""),
      String(rec.error || ""),
    ]
      .join(" ")
      .toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}

function _buildDeleteHistoryItem(rec) {
  const isOk = rec.status === "ok";
  const isPerm = rec.mode === "permanent";
  const statusCls = isOk ? "is-success" : "is-failed";
  const opCls = isPerm ? "op-delold" : "op-delbackup";
  const modeLabel = isPerm ? t("deleteHistoryModePermanent") : t("deleteHistoryModeRecycle");
  const statusLabel = isOk ? t("deleteHistoryStatusOk") : t("deleteHistoryStatusFailed");
  const srcLabel = rec.source === "cli" ? t("deleteHistorySourceCli") : t("deleteHistorySourceGui");
  const numBits = [srcLabel];
  if (Number(rec.size) > 0) numBits.push(fmtBytes(Number(rec.size)));
  const numText = numBits.join(" · ");
  const targetPath = String(rec.path || rec.rel_path || "");
  const openDir = rec.path
    ? (_deleteHistoryParentDir(rec.path) || String(rec.root || ""))
    : String(rec.root || "");
  const errText = String(rec.error || "");
  const errLine = !isOk && (errText || rec.code)
    ? `<div class="link-history-item-error" title="${escapeHtml(errText || rec.code)}">${escapeHtml(errText || rec.code)}</div>`
    : "";

  return `<div class="link-history-item ${statusCls} ${opCls}" title="${escapeHtml(errText || targetPath)}">` +
    `<div class="link-history-item-head">` +
      `<span class="link-history-op">${escapeHtml(modeLabel)}</span>` +
      `<span class="link-history-status">${escapeHtml(statusLabel)}</span>` +
      `<span class="link-history-num">${escapeHtml(numText)}</span>` +
      `<span class="link-history-time">${escapeHtml(_fmtDeleteHistoryTime(rec.ts))}</span>` +
    `</div>` +
    `<div class="link-history-item-paths">` +
      `<div class="link-history-pathrow">` +
        `<button type="button" class="link-history-open link-history-path" data-del-open="${escapeHtml(openDir)}" title="${escapeHtml(targetPath)}">${escapeHtml(targetPath)}</button>` +
      `</div>` +
    `</div>` +
    errLine +
    `</div>`;
}

function _syncDeleteHistoryClearBtn() {
  const clearBtn = $("#pendingHistoryClearBtn");
  if (!clearBtn) return;
  const total = Math.max(_deleteHistoryTotal, _deleteHistoryItems.length);
  clearBtn.disabled = total === 0;
}

function renderDeleteHistory(opts) {
  const list = $("#pendingHistoryList");
  const empty = $("#pendingHistoryEmpty");
  if (!list || !empty) return;
  const preserveScroll = !!(opts && opts.preserveScroll);
  const prevScrollTop = preserveScroll ? list.scrollTop : 0;
  const filtered = _deleteHistoryItems.filter(_deleteHistoryMatchesFilter);
  if (!filtered.length) {
    list.innerHTML = "";
    list.classList.add("hidden");
    empty.classList.remove("hidden");
    const filteredOut = _deleteHistoryItems.length > 0 && (_deleteHistoryFilter !== "all" || _deleteHistoryQuery.trim() !== "");
    empty.textContent = filteredOut ? t("deleteHistoryNoMatch") : t("deleteHistoryEmpty");
  } else {
    const shown = _deleteHistoryItems.length;
    const total = Math.max(_deleteHistoryTotal, shown);
    const truncHtml = (_deleteHistoryTruncated || total > shown)
      ? `<div class="link-history-note">${escapeHtml(t("deleteHistoryTruncatedHint", shown, total))}</div>`
      : "";
    list.innerHTML = filtered.map(_buildDeleteHistoryItem).join("") + truncHtml;
    list.classList.remove("hidden");
    empty.classList.add("hidden");
    if (preserveScroll) {
      list.scrollTop = Math.min(prevScrollTop, Math.max(0, list.scrollHeight - list.clientHeight));
    }
  }
  updateDeleteHistoryCount(_deleteHistoryTotal || _deleteHistoryItems.length);
  _syncDeleteHistoryClearBtn();
}

async function refreshDeleteHistory(opts) {
  if (!state.api || !state.api.list_delete_history) return;
  const reqSeq = ++_deleteHistoryReqSeq;
  let res;
  try {
    res = await state.api.list_delete_history({ limit: 1000 });
  } catch (e) {
    return;
  }
  if (reqSeq !== _deleteHistoryReqSeq) return;
  if (res && res.error) {
    toast(String(res.error), true);
    return;
  }
  if (res && res.warning && !_deleteHistoryRecoveryWarned) {
    _deleteHistoryRecoveryWarned = true;
    toastWarn(String(res.warning));
  }
  _deleteHistoryItems = Array.isArray(res && res.items) ? res.items : [];
  _deleteHistoryTotal = Number((res && res.total) ?? _deleteHistoryItems.length) || 0;
  _deleteHistoryTruncated = _deleteHistoryTotal > _deleteHistoryItems.length || !!(res && res.truncated);
  _deleteHistoryLogPath = String((res && res.log_path) || "");
  renderDeleteHistory({ preserveScroll: !opts || opts.preserveScroll !== false });
}

async function refreshDeleteHistoryCount() {
  if (!state.api || !state.api.list_delete_history) return;
  if (_pendingViewMode === "history") {
    return refreshDeleteHistory({ preserveScroll: true });
  }
  const reqSeq = ++_deleteHistoryReqSeq;
  try {
    const res = await state.api.list_delete_history({ limit: 1 });
    if (reqSeq !== _deleteHistoryReqSeq || !res || res.error) return;
    _deleteHistoryTotal = Number(res.total ?? (Array.isArray(res.items) ? res.items.length : 0)) || 0;
    _deleteHistoryLogPath = String(res.log_path || _deleteHistoryLogPath || "");
    updateDeleteHistoryCount(_deleteHistoryTotal);
    const clearBtn = $("#pendingHistoryClearBtn");
    if (clearBtn) clearBtn.disabled = _deleteHistoryTotal === 0;
  } catch (e) {
    // ignore
  }
}

async function clearDeleteHistory() {
  if (!state.api || !state.api.clear_delete_history) return;
  const ok = await showConfirmDialog({
    title: t("deleteHistoryClear"),
    message: t("deleteHistoryClearConfirm"),
    okText: t("deleteHistoryClear"),
    danger: true,
  });
  if (!ok) return;
  let res;
  try {
    res = await state.api.clear_delete_history();
  } catch (e) {
    toast(t("loadFailed", e), true);
    return;
  }
  if (res && res.error) {
    toast(String(res.error), true);
    return;
  }
  toast(t("deleteHistoryCleared", Number(res && res.cleared) || 0));
  refreshDeleteHistory();
}

function wireDeleteHistoryUi() {
  if (_deleteHistoryWired) return;
  _deleteHistoryWired = true;
  const listBtn = $("#pendingViewListBtn");
  const histBtn = $("#pendingViewHistoryBtn");
  if (listBtn) listBtn.onclick = () => switchPendingView("queue");
  if (histBtn) histBtn.onclick = () => switchPendingView("history");
  _syncPendingTabsThumb(_pendingViewMode);

  const filterSel = $("#pendingHistoryFilterSel");
  if (filterSel) {
    filterSel.onchange = () => {
      _deleteHistoryFilter = String(filterSel.value || "all");
      renderDeleteHistory();
    };
  }
  const searchInput = $("#pendingHistorySearchInput");
  const searchClear = $("#pendingHistorySearchClear");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      _deleteHistoryQuery = searchInput.value || "";
      if (searchClear) searchClear.classList.toggle("hidden", !_deleteHistoryQuery.trim());
      clearTimeout(_deleteHistorySearchTimer);
      _deleteHistorySearchTimer = setTimeout(() => {
        _deleteHistorySearchTimer = null;
        renderDeleteHistory();
      }, 150);
    });
  }
  if (searchClear) {
    searchClear.onclick = () => {
      clearTimeout(_deleteHistorySearchTimer);
      _deleteHistorySearchTimer = null;
      if (searchInput) searchInput.value = "";
      _deleteHistoryQuery = "";
      searchClear.classList.add("hidden");
      renderDeleteHistory();
      if (searchInput) searchInput.focus();
    };
  }
  const clearBtn = $("#pendingHistoryClearBtn");
  if (clearBtn) clearBtn.onclick = () => clearDeleteHistory();

  const openDirBtn = $("#pendingHistoryOpenDirBtn");
  if (openDirBtn) {
    openDirBtn.onclick = async () => {
      if (!state.api || !state.api.open_folder) return;
      const dir =
        _deleteHistoryParentDir(_deleteHistoryLogPath) ||
        (state._settings && state._settings.app_data_dir) ||
        "";
      if (!dir) return;
      try {
        const res = await state.api.open_folder(dir);
        if (res && res.error) toast(String(res.error), true);
      } catch (e) {
        toast(String(e), true);
      }
    };
  }

  const listEl = $("#pendingHistoryList");
  if (listEl) {
    listEl.addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-del-open]");
      if (!btn || !state.api || !state.api.open_folder) return;
      const dir = btn.getAttribute("data-del-open") || "";
      if (!dir) return;
      try {
        const res = await state.api.open_folder(dir);
        if (res && res.error) toast(String(res.error), true);
      } catch (e) {
        toast(String(e), true);
      }
    });
  }

  if (typeof wsmcEvents !== "undefined" && wsmcEvents && typeof wsmcEvents.on === "function") {
    wsmcEvents.on((event) => {
      if (event === "delete-history-updated" || event === "paths-deleted") {
        refreshDeleteHistoryCount();
      }
    });
  }
  refreshDeleteHistoryCount();
}

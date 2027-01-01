"""新版快照选择和扫描完成事件的交互回归。"""

import subprocess
from pathlib import Path


def test_v2_snapshot_selection_and_scan_completion():
    probe = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const snapshots = [
  {path: "first", root: "C:\\", scanned_at: 1},
  {path: "second", root: "c:/", scanned_at: 2},
  {path: "other", root: "D:\\", scanned_at: 3},
];
const state = {snapshots, oldPath: "second", newPath: "second"};
const ctx = vm.createContext({
  state, window: {}, t: key => key, requestAnimationFrame() {},
  document: {getElementById: () => null, addEventListener() {}},
});
for (const file of ["util", "snapshots", "pick", "scan"]) {
  vm.runInContext(fs.readFileSync("web_v2/js/" + file + ".js", "utf8"), ctx);
}
const noop = () => {};
const calls = [];
Object.assign(ctx, {
  $: () => null, updatePickers: noop, renderSnapshotList: noop,
  loadSnapshots: async () => {}, flashSnapshot: noop, flushScanProgress: noop,
  hideScanOverlay: noop, formatScanDoneToast: noop, toast: noop,
  browseSnapshot: path => calls.push(path),
  doCompare: () => calls.push([state.oldPath, state.newPath]),
});
ctx.compareWithA(snapshots[0]);
assert.deepEqual(calls, [["second", "first"]]);
assert.equal(ctx.snapshotTitle({...snapshots[0], note: " Before "}), "Before");
assert.equal(ctx.snapshotTitle({...snapshots[0], note: " "}), snapshots[0].root);
ctx.selectSnapshot("old", "other");
ctx.compareWithA(snapshots[2]);
assert.deepEqual([state.oldPath, state.newPath], ["second", "first"]);
assert.equal(calls.length, 1);

async function finish(source) {
  ctx.onPyEvent("scan-done", {source, snapshot: snapshots[2]});
  await new Promise(resolve => setImmediate(resolve));
}
(async () => {
  state.compared = true;
  await finish("manual");
  assert.deepEqual([state.oldPath, state.newPath], ["second", "first"]);
  state.compared = false;
  state.oldPath = state.newPath = "";
  await finish("schedule");
  assert.equal(calls.length, 1);
  await finish("manual");
  assert.deepEqual(calls, [["second", "first"], "other"]);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(
        ["node", "-e", probe], cwd=Path(__file__).resolve().parents[1], check=True
    )

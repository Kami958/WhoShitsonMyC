/**
 * 打包前将仓库唯一技能源文件（skills/whoshitsonmyc）同步进 npm 包目录，
 * 避免仓库内维护两份技能副本造成内容漂移。
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const cliRoot = path.resolve(__dirname, "..");
const repoRoot = path.resolve(cliRoot, "../..");
const srcDir = path.join(repoRoot, "skills", "whoshitsonmyc");
const dstRoot = path.join(cliRoot, "skills");
const dstDir = path.join(dstRoot, "whoshitsonmyc");

const mode = process.argv[2] || "sync";

if (mode === "clean") {
  fs.rmSync(dstRoot, { recursive: true, force: true });
  process.exit(0);
}

if (!fs.existsSync(path.join(srcDir, "SKILL.md"))) {
  console.error(`[sync-skill] Missing skill source: ${path.join(srcDir, "SKILL.md")}`);
  process.exit(1);
}

fs.rmSync(dstRoot, { recursive: true, force: true });
fs.mkdirSync(dstDir, { recursive: true });

const ALLOWED_TOP_ENTRIES = new Set(["SKILL.md", "references", "scripts", "assets", "LICENSE"]);

function copyTree(src, dst) {
  const stat = fs.statSync(src);
  if (stat.isDirectory()) {
    fs.mkdirSync(dst, { recursive: true });
    for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
      copyTree(path.join(src, entry.name), path.join(dst, entry.name));
    }
    return;
  }
  fs.mkdirSync(path.dirname(dst), { recursive: true });
  fs.copyFileSync(src, dst);
}

for (const entry of fs.readdirSync(srcDir, { withFileTypes: true })) {
  if (!ALLOWED_TOP_ENTRIES.has(entry.name)) continue;
  copyTree(path.join(srcDir, entry.name), path.join(dstDir, entry.name));
}

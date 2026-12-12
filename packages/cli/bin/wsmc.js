#!/usr/bin/env node
import { runCli } from "../lib/commands.js";

const controller = new AbortController();
const onSig = () => {
  controller.abort();
};
process.on("SIGINT", onSig);
process.on("SIGTERM", onSig);

const code = await runCli(process.argv.slice(2), { signal: controller.signal });
process.exitCode = code;

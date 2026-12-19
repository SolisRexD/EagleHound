import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
const exe = "C:\\Users\\16585\\.codex\\packages\\app-server-daemon\\releases\\local-552581aee79c77c61080c30a41d5ff5012f92ac24451a3cf6a4387a44bf73ea5-x86_64-pc-windows-msvc\\bin\\codex.exe";
const patch = readFileSync(process.argv[2], "utf8");
const result = spawnSync(exe, ["--codex-run-as-apply-patch", patch], { encoding: "utf8" });
process.stdout.write(result.stdout || "");
process.stderr.write(result.stderr || "");
process.exit(result.status ?? 1);
import { spawn } from "node:child_process";
import { cp, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const preview = await mkdtemp(join(tmpdir(), "fondarkivet-preview-"));
try {
  await cp("dist/worker", preview, { recursive: true });
  try {
    await cp("site/v1", join(preview, "v1"), { recursive: true });
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    throw new Error("Generate site/v1 first with uv run --locked fondarkivet archive site.", { cause: error });
  }

  const server = spawn("uv", [
    "run", "--locked", "python", "-m", "http.server", "--bind", "127.0.0.1",
    "--directory", preview, "8000",
  ], { stdio: "inherit" });
  const stop = () => server.kill();
  process.once("SIGINT", stop);
  process.once("SIGTERM", stop);
  process.exitCode = await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.once("exit", (code) => resolve(code ?? 0));
  });
} finally {
  await rm(preview, { recursive: true, force: true });
}

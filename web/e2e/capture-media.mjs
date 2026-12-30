// Standalone post-authentication presentation screenshot & walkthrough recorder.
// Separated from ordinary Playwright test execution (not matched by playwright test).
//
// Privacy & consistency guarantees:
// - Never starts video capture until unlockConsole() finishes, "Credential active"
//   is visible, #operator-token-input is detached, and browser storage is empty.
// - Writes all screenshots, video, verification frames, and manifest inside a
//   private 0700 staging directory under .cache/browser-evidence/presentation-runs/
//   and atomically publishes a unique capture directory only after every check passes.
// - Never modifies prior capture sets or .cache/browser-evidence/presentation/.
// - Runs FFmpeg strictly asynchronously with bounded shutdown and full decode checks.
//
// Usage:
//   E2E_ALLOW_RESET=1 node web/e2e/capture-media.mjs

import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DEMO_SCRIPT = path.join(REPO_ROOT, "scripts", "demo.sh");
const DEMO_CACHE_ROOT = path.join(REPO_ROOT, ".cache", "managed-demo");
const STATE_FILE = path.join(DEMO_CACHE_ROOT, "state.json");
const EVIDENCE_ROOT = path.join(REPO_ROOT, ".cache", "browser-evidence");
const BASE_URL = "http://127.0.0.1:8000";
const DEMO_PROJECT = "api-debugger-managed-demo";
const DEMO_PG_CONTAINER = "api-debugger-managed-demo-postgres-1";
const DEMO_WORKER_CONTAINER = "api-debugger-managed-demo-worker-1";

const WIDTH = 1440;
const HEIGHT = 900;
const FPS = 5;
const FRAME_MS = 1000 / FPS;
const MIN_DURATION_SEC = 60;
const MAX_DURATION_SEC = 90;
const MAX_STDERR_CHARS = 16_384;
const RUN_REF_RE = /^run-[a-f0-9]+$/i;

function redact(text, secret) {
  const s = String(text ?? "");
  return secret ? s.split(secret).join("[REDACTED]") : s;
}

function appendBounded(current, chunk) {
  const next = current + chunk;
  return next.length > MAX_STDERR_CHARS ? next.slice(next.length - MAX_STDERR_CHARS) : next;
}

export function assertSafeNoSymlinkPath(targetPath, allowedRoot) {
  const resolvedRoot = path.resolve(allowedRoot);
  const resolvedTarget = path.resolve(targetPath);
  const rel = path.relative(resolvedRoot, resolvedTarget);
  if (rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new Error(`Refusing path outside allowed root: ${targetPath}`);
  }
  const checkNode = (nodePath) => {
    try {
      if (fs.lstatSync(nodePath).isSymbolicLink()) {
        throw new Error(`Refusing symlink path component: ${nodePath}`);
      }
    } catch (err) {
      if (err && typeof err === "object" && "code" in err && err.code === "ENOENT") {
        return false;
      }
      throw err;
    }
    return true;
  };
  checkNode(resolvedRoot);
  if (!rel) return resolvedTarget;
  let current = resolvedRoot;
  for (const part of rel.split(path.sep)) {
    current = path.join(current, part);
    checkNode(current);
  }
  return resolvedTarget;
}

function assertSafeRelativeFile(rootDir, relPath) {
  if (typeof relPath !== "string" || !relPath || path.isAbsolute(relPath)) {
    throw new Error(`Manifest path must be non-empty and relative: ${String(relPath)}`);
  }
  const normalized = path.posix.normalize(relPath.replaceAll("\\", "/"));
  if (normalized === "." || normalized === ".." || normalized.startsWith("../")) {
    throw new Error(`Manifest path escapes capture directory: ${relPath}`);
  }
  const fullPath = assertSafeNoSymlinkPath(path.join(rootDir, normalized), rootDir);
  const stat = fs.lstatSync(fullPath);
  if (!stat.isFile()) {
    throw new Error(`Manifest path is not a regular file: ${relPath}`);
  }
  return fullPath;
}

function findBundledFfmpeg() {
  const override = process.env.E2E_FFMPEG_PATH;
  if (override && fs.existsSync(override)) {
    return override;
  }
  const cacheRoot = path.join(os.homedir(), ".cache", "ms-playwright");
  if (fs.existsSync(cacheRoot)) {
    for (const entry of fs.readdirSync(cacheRoot).sort().reverse()) {
      if (entry.startsWith("ffmpeg-")) {
        const candidate = path.join(cacheRoot, entry, "ffmpeg-linux");
        if (fs.existsSync(candidate)) {
          return candidate;
        }
      }
    }
  }
  throw new Error("Playwright bundled ffmpeg-linux binary not found under ~/.cache/ms-playwright.");
}

function readPngDimensions(filePath) {
  const buf = fs.readFileSync(filePath);
  if (buf.length < 24 || buf.toString("ascii", 1, 4) !== "PNG") {
    throw new Error(`Invalid PNG file: ${filePath}`);
  }
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20), bytes: buf.length };
}

export function runProcess(executable, args, { timeoutMs = 120_000, killGraceMs = 2_000, cwd } = {}) {
  return new Promise((resolve, reject) => {
    let child;
    try {
      child = spawn(executable, args, { cwd, stdio: ["ignore", "pipe", "pipe"] });
    } catch (err) {
      reject(err);
      return;
    }

    let stdout = "";
    let stderr = "";
    let settled = false;
    let exited = false;
    let timedOut = false;
    let killTimer = null;

    const timeoutTimer = setTimeout(() => {
      if (exited) return;
      timedOut = true;
      try {
        child.kill("SIGTERM");
      } catch {
        // ignore if already gone
      }
      killTimer = setTimeout(() => {
        if (exited) return;
        try {
          child.kill("SIGKILL");
        } catch {
          // ignore
        }
      }, killGraceMs);
    }, timeoutMs);

    const clearTimers = () => {
      clearTimeout(timeoutTimer);
      if (killTimer) clearTimeout(killTimer);
    };

    const finish = (err, result) => {
      if (settled) return;
      settled = true;
      clearTimers();
      if (err) reject(err);
      else resolve(result);
    };

    child.stdout?.on("data", (chunk) => {
      stdout = appendBounded(stdout, chunk.toString("utf8"));
    });
    child.stderr?.on("data", (chunk) => {
      stderr = appendBounded(stderr, chunk.toString("utf8"));
    });
    child.on("error", (err) => {
      exited = true;
      finish(new Error(`Failed to run ${path.basename(executable)}: ${err.message}`));
    });
    child.on("close", (code, signal) => {
      exited = true;
      if (timedOut) {
        finish(new Error(`${path.basename(executable)} timed out after ${timeoutMs}ms: ${stderr.trim()}`));
        return;
      }
      finish(null, { code, signal, stdout, stderr });
    });
  });
}

export function createPostAuthRecorder(page, token, ffmpegPath, outputPath, opts = {}) {
  const fps = opts.fps ?? FPS;
  const frameMs = 1000 / fps;
  const writeTimeoutMs = opts.writeTimeoutMs ?? 15_000;
  const finishTimeoutMs = opts.finishTimeoutMs ?? 30_000;
  const shutdownTimeoutMs = opts.shutdownTimeoutMs ?? 3_000;
  const killGraceMs = opts.killGraceMs ?? 1_500;
  const ffmpegArgs =
    opts.ffmpegArgs ??
    [
      "-hide_banner",
      "-loglevel",
      "error",
      "-y",
      "-f",
      "image2pipe",
      "-vcodec",
      "mjpeg",
      "-framerate",
      String(fps),
      "-i",
      "pipe:0",
      "-c:v",
      "libvpx-vp9",
      "-crf",
      "26",
      "-b:v",
      "0",
      "-row-mt",
      "1",
      "-pix_fmt",
      "yuv420p",
      "-an",
      outputPath,
    ];

  let proc = null;
  let started = false;
  let endingStdin = false;
  let exited = false;
  let exitError = null;
  let stdinError = null;
  let ffmpegStderr = "";
  let exitedPromise = Promise.resolve({ code: null, signal: null, stderr: "" });
  let abortPromise = null;
  let frameCount = 0;
  let startTimeMs = 0;
  let lastFrameBuf = null;
  const exitListeners = new Set();

  function notifyExit(err) {
    for (const fn of exitListeners) {
      fn(err);
    }
    exitListeners.clear();
  }

  function recordExitError(err) {
    if (!exitError) exitError = err;
    notifyExit(exitError);
  }

  function recordStdinError(err) {
    if (!stdinError) stdinError = err;
    notifyExit(stdinError);
  }

  function currentFailure() {
    return exitError ?? stdinError;
  }

  function throwIfFailed() {
    const err = currentFailure();
    if (err) {
      throw new Error(redact(err.message, token));
    }
  }

  function terminateProcess() {
    if (abortPromise) return abortPromise;
    started = false;
    endingStdin = true;
    abortPromise = (async () => {
      const activeProc = proc;
      if (!activeProc) return;
      try {
        if (activeProc.stdin && !activeProc.stdin.destroyed) {
          activeProc.stdin.destroy();
        }
      } catch {
        // ignore
      }
      if (!exited) {
        try {
          activeProc.kill("SIGTERM");
        } catch {
          // ignore
        }
        let timer;
        try {
          const timedOut = await Promise.race([
            exitedPromise.then(() => false),
            new Promise((resolve) => {
              timer = setTimeout(() => resolve(true), shutdownTimeoutMs);
            }),
          ]);
          if (timedOut && !exited) {
            try {
              activeProc.kill("SIGKILL");
            } catch {
              // ignore
            }
            let killTimer;
            try {
              await Promise.race([
                exitedPromise,
                new Promise((resolve) => {
                  killTimer = setTimeout(resolve, killGraceMs);
                }),
              ]);
            } finally {
              clearTimeout(killTimer);
            }
          }
        } finally {
          clearTimeout(timer);
        }
      } else {
        await exitedPromise;
      }
    })();
    return abortPromise;
  }

  function writeChunk(buf) {
    throwIfFailed();
    if (!proc || exited || !proc.stdin || proc.stdin.destroyed || !proc.stdin.writable) {
      const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
      throw new Error(`Encoder stdin is closed before write completed${detail}`);
    }

    return new Promise((resolve, reject) => {
      const stdin = proc.stdin;
      let done = false;
      let timedOut = false;
      let cbDone = false;
      let needsDrain = false;
      let writeTimer = null;

      const cleanup = () => {
        if (writeTimer) {
          clearTimeout(writeTimer);
          writeTimer = null;
        }
        exitListeners.delete(onFailure);
        stdin.off("error", onStdinError);
        stdin.off("close", onStdinClose);
        stdin.off("drain", onDrain);
      };

      const settle = (err) => {
        if (done) return;
        done = true;
        cleanup();
        if (err) reject(new Error(redact(err.message, token)));
        else resolve();
      };

      const onFailure = (err) => {
        if (done || timedOut) return;
        const detail = ffmpegStderr.trim() ? ` (${ffmpegStderr.trim()})` : "";
        settle(new Error(`${err.message}${detail}`));
      };

      const onStdinError = (err) => {
        if (done || timedOut) return;
        recordStdinError(new Error(`Encoder stdin error: ${err.message}`));
        onFailure(stdinError);
      };

      const onStdinClose = () => {
        if (done || timedOut) return;
        if (!endingStdin && !exited) {
          recordStdinError(new Error("Encoder stdin closed unexpectedly during recording."));
        }
        if (currentFailure()) {
          onFailure(currentFailure());
        } else if (!endingStdin) {
          onFailure(new Error("Encoder stdin closed unexpectedly during recording."));
        }
      };

      const maybeResolve = () => {
        if (cbDone && !needsDrain) {
          const err = currentFailure();
          if (err) onFailure(err);
          else settle(null);
        }
      };

      const onDrain = () => {
        needsDrain = false;
        maybeResolve();
      };

      exitListeners.add(onFailure);
      stdin.on("error", onStdinError);
      stdin.on("close", onStdinClose);
      writeTimer = setTimeout(() => {
        if (done || timedOut) return;
        timedOut = true;
        writeTimer = null;
        cleanup();
        const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
        const timeoutErr = new Error(`Encoder write timed out after ${writeTimeoutMs}ms${detail}`);
        if (!stdinError) stdinError = timeoutErr;
        void terminateProcess().then(() => {
          settle(timeoutErr);
          notifyExit(timeoutErr);
        });
      }, writeTimeoutMs);

      try {
        const ok = stdin.write(buf, (err) => {
          cbDone = true;
          if (done || timedOut) return;
          if (err) {
            recordStdinError(new Error(`Encoder write failed: ${err.message}`));
            onFailure(stdinError);
            return;
          }
          maybeResolve();
        });
        if (!ok) {
          needsDrain = true;
          stdin.once("drain", onDrain);
        }
      } catch (err) {
        const wrapped = err instanceof Error ? err : new Error(String(err));
        recordStdinError(new Error(`Encoder write threw synchronously: ${wrapped.message}`));
        onFailure(stdinError);
      }
    });
  }

  return {
    async start() {
      await assertNoTokenLeak(page, token, "recorder-start");
      proc = spawn(ffmpegPath, ffmpegArgs, { stdio: ["pipe", "ignore", "pipe"] });
      const activeProc = proc;

      exitedPromise = new Promise((resolve) => {
        let resolved = false;
        const finishExit = (code, signal) => {
          if (resolved) return;
          resolved = true;
          exited = true;
          const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
          if (!exitError && !stdinError && (code !== 0 || signal !== null)) {
            recordExitError(new Error(`FFmpeg exited unexpectedly (code=${code}, signal=${signal})${detail}`));
          } else if (!exitError && !stdinError && !endingStdin) {
            recordExitError(new Error(`FFmpeg exited prematurely before recording finished${detail}`));
          }
          resolve({ code, signal, stderr: ffmpegStderr });
        };

        activeProc.stderr?.on("data", (chunk) => {
          ffmpegStderr = appendBounded(ffmpegStderr, chunk.toString("utf8"));
        });
        activeProc.stdin?.on("error", (err) => {
          const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
          recordStdinError(new Error(`Encoder stdin error: ${err.message}${detail}`));
        });
        activeProc.stdin?.on("close", () => {
          if (!endingStdin && !exited) {
            const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
            recordStdinError(new Error(`Encoder stdin closed unexpectedly${detail}`));
          }
        });
        activeProc.on("error", (err) => {
          recordExitError(new Error(`Failed to spawn FFmpeg (${ffmpegPath}): ${err.message}`));
          finishExit(null, null);
        });
        activeProc.on("close", (code, signal) => {
          finishExit(code, signal);
        });
      });

      started = true;
      startTimeMs = Date.now();
      await this.captureFrame();
    },

    async captureFrame() {
      if (!started) return;
      throwIfFailed();
      await assertNoTokenLeak(page, token, `frame-${frameCount}`);
      const buf = await page.screenshot({ type: "jpeg", quality: 92, animations: "disabled" });
      throwIfFailed();
      lastFrameBuf = buf;
      await writeChunk(buf);
      frameCount += 1;
    },

    async syncToWallClock() {
      if (!started || !lastFrameBuf) return;
      throwIfFailed();
      const targetFrames = Math.max(frameCount, Math.round((Date.now() - startTimeMs) / frameMs));
      while (frameCount < targetFrames) {
        await writeChunk(lastFrameBuf);
        frameCount += 1;
      }
    },

    async holdMs(ms) {
      const end = Date.now() + ms;
      await this.captureFrame();
      while (Date.now() < end) {
        throwIfFailed();
        const remaining = end - Date.now();
        await new Promise((r) => setTimeout(r, Math.min(frameMs, remaining)));
        await this.syncToWallClock();
      }
    },

    async waitUntilCondition(waitPromise) {
      let outcome = null;
      // Attach both fulfillment and rejection handlers immediately without creating
      // an unobserved rejecting derived promise (such as waitPromise.finally(...)).
      const settled = Promise.resolve(waitPromise).then(
        () => {
          outcome = { ok: true };
        },
        (err) => {
          outcome = { ok: false, err };
        },
      );
      while (outcome === null) {
        await this.captureFrame();
        if (outcome !== null) break;
        let timer;
        try {
          await Promise.race([
            settled,
            new Promise((resolve) => {
              timer = setTimeout(resolve, frameMs);
            }),
          ]);
        } finally {
          clearTimeout(timer);
        }
        if (outcome === null) {
          await this.syncToWallClock();
        }
      }
      if (!outcome.ok) {
        throw outcome.err;
      }
      await this.captureFrame();
    },

    async finish() {
      if (!started || !proc) {
        throwIfFailed();
        return { frameCount: 0, durationSec: 0 };
      }
      await this.syncToWallClock();
      endingStdin = true;
      if (!exited && proc.stdin && !proc.stdin.destroyed) {
        proc.stdin.end();
      }
      let timer;
      let outcome;
      try {
        outcome = await Promise.race([
          exitedPromise.then((res) => ({ timedOut: false, res })),
          new Promise((resolve) => {
            timer = setTimeout(() => resolve({ timedOut: true, res: null }), finishTimeoutMs);
          }),
        ]);
      } finally {
        clearTimeout(timer);
      }
      if (outcome.timedOut) {
        const detail = ffmpegStderr.trim() ? `: ${ffmpegStderr.trim()}` : "";
        const timeoutErr = new Error(`FFmpeg finalization timed out after ${finishTimeoutMs}ms${detail}`);
        if (!exitError) exitError = timeoutErr;
        await terminateProcess();
        throw new Error(redact(timeoutErr.message, token));
      }
      const result = outcome.res;
      started = false;
      throwIfFailed();
      if (result.code !== 0 || result.signal !== null) {
        throw new Error(
          redact(`FFmpeg exited ${result.code} (signal=${result.signal}): ${result.stderr.trim()}`, token),
        );
      }
      return { frameCount, durationSec: frameCount / fps };
    },

    async abort() {
      await terminateProcess();
    },
  };
}

export async function verifyVideoDecode(ffmpegPath, videoPath, framesDir, opts = {}) {
  const width = opts.width ?? WIDTH;
  const height = opts.height ?? HEIGHT;
  const minDurationSec = opts.minDurationSec ?? MIN_DURATION_SEC;
  const maxDurationSec = opts.maxDurationSec ?? MAX_DURATION_SEC;
  const timeoutMs = opts.timeoutMs ?? 120_000;

  const videoStat = fs.lstatSync(videoPath);
  if (videoStat.isSymbolicLink() || !videoStat.isFile()) {
    throw new Error(`Video path must be a regular non-symlink file: ${videoPath}`);
  }
  fs.mkdirSync(framesDir, { recursive: true, mode: 0o700 });
  assertSafeNoSymlinkPath(framesDir, framesDir);

  // 1. Strict full read-only decode using the bundled FFmpeg's supported encoders/muxers.
  const decodeRes = await runProcess(
    ffmpegPath,
    [
      "-hide_banner",
      "-xerror",
      "-v",
      "error",
      "-i",
      videoPath,
      "-vf",
      "scale=160:-1",
      "-f",
      "image2",
      "-update",
      "1",
      "-y",
      "-vcodec",
      "png",
      "/dev/null",
    ],
    { timeoutMs },
  );
  if (decodeRes.code !== 0 || decodeRes.signal !== null) {
    throw new Error(
      `FFmpeg strict decode failed (code=${decodeRes.code}, signal=${decodeRes.signal}): ${decodeRes.stderr.trim()}`,
    );
  }
  if (decodeRes.stderr.trim() !== "" || decodeRes.stdout.trim() !== "") {
    throw new Error(
      `FFmpeg strict decode emitted unexpected diagnostics: stderr=${decodeRes.stderr.trim()} stdout=${decodeRes.stdout.trim()}`,
    );
  }

  // 2. Metadata probe + initial verification frame extraction (FFmpeg reports stream info on stderr).
  const startPath = path.join(framesDir, "verify-start.png");
  const probeRes = await runProcess(
    ffmpegPath,
    [
      "-hide_banner",
      "-v",
      "info",
      "-i",
      videoPath,
      "-frames:v",
      "1",
      "-f",
      "image2",
      "-update",
      "1",
      "-y",
      "-vcodec",
      "png",
      startPath,
    ],
    { timeoutMs: 30_000 },
  );
  if (probeRes.code !== 0 || probeRes.signal !== null) {
    throw new Error(
      `FFmpeg metadata probe/start frame extraction failed (code=${probeRes.code}, signal=${probeRes.signal}): ${probeRes.stderr.trim()}`,
    );
  }

  const probeText = probeRes.stderr;
  const inputSection = probeText.split(/\r?\nOutput #0\b/)[0] ?? probeText;
  if (!/Input #0,[^\n]*webm/i.test(inputSection)) {
    throw new Error(`Unexpected container format (expected webm):\n${probeText}`);
  }
  if (/^\s*Stream #\d+:\d+.*:\s*Audio:/m.test(inputSection)) {
    throw new Error("Recorded video contains an unexpected audio stream (expected silent).");
  }
  const videoStreams = [...inputSection.matchAll(/^\s*Stream #\d+:\d+.*:\s*Video:\s*([a-z0-9_]+)\b.*?\b(\d+)x(\d+)\b/gim)];
  if (videoStreams.length !== 1) {
    throw new Error(`Expected exactly 1 video stream, found ${videoStreams.length}:\n${probeText}`);
  }
  const codec = (videoStreams[0]?.[1] ?? "").toLowerCase();
  const probedWidth = Number(videoStreams[0]?.[2]);
  const probedHeight = Number(videoStreams[0]?.[3]);
  if (codec !== "vp9" || probedWidth !== width || probedHeight !== height) {
    throw new Error(
      `Unexpected video stream metadata (codec=${codec}, size=${probedWidth}x${probedHeight}; expected vp9 ${width}x${height}).`,
    );
  }
  const durMatch = /Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)/.exec(probeText);
  const probedDuration = durMatch
    ? Number(durMatch[1]) * 3600 + Number(durMatch[2]) * 60 + Number(durMatch[3])
    : null;
  if (probedDuration === null || probedDuration < minDurationSec || probedDuration > maxDurationSec) {
    throw new Error(
      `Recorded duration ${probedDuration === null ? "missing" : `${probedDuration.toFixed(2)}s`} outside target ${minDurationSec}-${maxDurationSec}s.`,
    );
  }
  const startDims = readPngDimensions(startPath);
  if (startDims.width !== width || startDims.height !== height) {
    throw new Error(`verify-start.png dimensions ${startDims.width}x${startDims.height} != ${width}x${height}`);
  }

  // 3. Extract and verify middle and ending frames.
  const midSec = (probedDuration * 0.5).toFixed(2);
  const endSec = Math.max(0.5, probedDuration - 1.5).toFixed(2);
  for (const [label, offset] of [
    ["verify-mid.png", midSec],
    ["verify-end.png", endSec],
  ]) {
    const outPath = path.join(framesDir, label);
    const frameRes = await runProcess(
      ffmpegPath,
      [
        "-hide_banner",
        "-xerror",
        "-v",
        "error",
        "-y",
        "-ss",
        offset,
        "-i",
        videoPath,
        "-frames:v",
        "1",
        "-f",
        "image2",
        "-update",
        "1",
        outPath,
      ],
      { timeoutMs: 30_000 },
    );
    if (frameRes.code !== 0 || frameRes.signal !== null || frameRes.stderr.trim() !== "") {
      throw new Error(
        `Failed to extract ${label} at ${offset}s (code=${frameRes.code}, signal=${frameRes.signal}): ${frameRes.stderr.trim()}`,
      );
    }
    const dims = readPngDimensions(outPath);
    if (dims.width !== width || dims.height !== height) {
      throw new Error(`${label} dimensions ${dims.width}x${dims.height} != ${width}x${height}`);
    }
  }

  return {
    probedDuration,
    width: probedWidth,
    height: probedHeight,
    codec,
    silent: true,
    verifyFrames: [
      "verify-frames/verify-start.png",
      "verify-frames/verify-mid.png",
      "verify-frames/verify-end.png",
    ],
  };
}

export async function stageAndPublishCapture({
  evidenceRoot,
  runCapture,
  cleanupHooks = [],
  capturePrefix = "capture",
}) {
  assertSafeNoSymlinkPath(evidenceRoot, evidenceRoot);
  fs.mkdirSync(evidenceRoot, { recursive: true, mode: 0o700 });
  const runsRoot = assertSafeNoSymlinkPath(path.join(evidenceRoot, "presentation-runs"), evidenceRoot);
  fs.mkdirSync(runsRoot, { recursive: true, mode: 0o700 });
  const stagingDir = fs.mkdtempSync(path.join(runsRoot, ".staging-"));
  fs.chmodSync(stagingDir, 0o700);
  assertSafeNoSymlinkPath(stagingDir, runsRoot);

  let publishedDir = null;
  let primaryError = null;
  const cleanupErrors = [];
  let manifest = null;

  try {
    manifest = await runCapture(stagingDir);
    if (!manifest || typeof manifest !== "object") {
      throw new Error("Capture did not return a manifest object.");
    }
    assertSafeRelativeFile(stagingDir, manifest.video?.path);
    for (const shot of manifest.screenshots ?? []) {
      assertSafeRelativeFile(stagingDir, shot.file);
    }
    for (const frameRel of manifest.video?.verify_frames ?? []) {
      assertSafeRelativeFile(stagingDir, frameRel);
    }
    const manifestPath = assertSafeNoSymlinkPath(path.join(stagingDir, "presentation-manifest.json"), stagingDir);
    fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n", { mode: 0o600 });

    const stamp = new Date().toISOString().replace(/[:.]/g, "-").replace("T", "_").replace("Z", "Z");
    const suffix = crypto.randomBytes(4).toString("hex");
    const finalDir = assertSafeNoSymlinkPath(path.join(runsRoot, `${capturePrefix}-${stamp}-${suffix}`), runsRoot);
    fs.renameSync(stagingDir, finalDir);
    publishedDir = finalDir;
    return { finalDir, manifest };
  } catch (err) {
    primaryError = err;
    throw err;
  } finally {
    for (const hook of cleanupHooks) {
      try {
        await hook();
      } catch (err) {
        cleanupErrors.push(err instanceof Error ? err.message : String(err));
      }
    }
    try {
      if (!publishedDir && fs.existsSync(stagingDir)) {
        fs.rmSync(stagingDir, { recursive: true, force: true });
      }
    } catch (err) {
      cleanupErrors.push(`staging cleanup failed: ${err instanceof Error ? err.message : String(err)}`);
    }
    if (!primaryError && cleanupErrors.length > 0) {
      throw new Error(`Post-capture cleanup errors: ${cleanupErrors.join("; ")}`);
    }
    if (primaryError && cleanupErrors.length > 0) {
      console.error(`Additional cleanup errors: ${cleanupErrors.join("; ")}`);
    }
  }
}

function assertSafeTarget() {
  if (process.env.E2E_ALLOW_RESET !== "1") {
    throw new Error(
      "Refusing managed-demo reset without E2E_ALLOW_RESET=1. " +
        "Run: E2E_ALLOW_RESET=1 node web/e2e/capture-media.mjs",
    );
  }
  const statusOut = execFileSync(DEMO_SCRIPT, ["status"], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 30_000,
  });
  for (const line of [
    "Status: ready",
    `project:    ${DEMO_PROJECT}`,
    "ownership:  passed",
    "ports:      passed",
    "postgres:   running=true, db=passed",
    "mcp:        running=true, check=passed",
    "api:        running=true, ready=passed",
    "console_ui: passed",
    "worker:     running=true, ready=passed",
  ]) {
    if (!statusOut.includes(line)) {
      throw new Error(`Managed demo readiness check failed (missing "${line}").`);
    }
  }
  const workerRaw = execFileSync("docker", ["inspect", DEMO_WORKER_CONTAINER], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 15_000,
  });
  const worker = JSON.parse(workerRaw)[0];
  const labels = worker?.Config?.Labels ?? {};
  if (
    labels["com.docker.compose.project"] !== DEMO_PROJECT ||
    labels["com.api-debugger.demo.managed"] !== "true"
  ) {
    throw new Error("Managed demo worker ownership verification failed.");
  }
  const envMap = new Map(
    (worker?.Config?.Env ?? [])
      .map((entry) => {
        const idx = entry.indexOf("=");
        return idx > 0 ? [entry.slice(0, idx), entry.slice(idx + 1)] : null;
      })
      .filter((pair) => pair !== null && (pair[0] === "AGENT_MODE" || pair[0] === "ARTIFACT_BACKEND")),
  );
  if (envMap.get("AGENT_MODE") !== "stub" || envMap.get("ARTIFACT_BACKEND") !== "local") {
    throw new Error("Managed demo must run with AGENT_MODE=stub and ARTIFACT_BACKEND=local.");
  }
}

function readToken() {
  assertSafeNoSymlinkPath(STATE_FILE, DEMO_CACHE_ROOT);
  const stat = fs.lstatSync(STATE_FILE);
  if (!stat.isFile()) {
    throw new Error("Refusing non-regular managed-demo state file.");
  }
  const parsed = JSON.parse(fs.readFileSync(STATE_FILE, "utf8"));
  const tok = parsed.app_operator_credential;
  if (typeof tok !== "string" || !tok.trim() || !/^[\x20-\x7E]+$/.test(tok)) {
    throw new Error("Missing or invalid app_operator_credential in managed-demo state file.");
  }
  return tok;
}

function queryDbJson(sql) {
  const inspectRaw = execFileSync(
    "docker",
    [
      "inspect",
      "--format",
      '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.api-debugger.demo.managed"}}|{{.State.Running}}',
      DEMO_PG_CONTAINER,
    ],
    { cwd: REPO_ROOT, encoding: "utf8", timeout: 15_000 },
  ).trim();
  if (inspectRaw !== `${DEMO_PROJECT}|true|true`) {
    throw new Error(`Demo PostgreSQL ownership check failed: ${inspectRaw}`);
  }
  const out = execFileSync(
    "docker",
    ["exec", "-i", DEMO_PG_CONTAINER, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "checkpoint", "-d", "checkpoint_probe", "-At"],
    {
      cwd: REPO_ROOT,
      input: `SET default_transaction_read_only = on;\n${sql}\n`,
      encoding: "utf8",
      timeout: 15_000,
    },
  ).trim();
  const lines = out.split(/\r?\n/).filter((l) => l && l !== "SET");
  return JSON.parse(lines[lines.length - 1]);
}

function resetDemo() {
  execFileSync(DEMO_SCRIPT, ["reset"], { cwd: REPO_ROOT, stdio: "inherit", timeout: 180_000 });
  assertSafeTarget();
  const snap = queryDbJson(
    "SELECT json_build_object('seq', (SELECT config_seq::int FROM app.integrations WHERE integration_ref='lab-demo'), 'event_type', (SELECT config->>'event_type' FROM app.integrations WHERE integration_ref='lab-demo'), 'runs', (SELECT count(*)::int FROM app.runs), 'jobs', (SELECT count(*)::int FROM app.jobs));",
  );
  if (snap.seq !== 1 || snap.event_type !== "customer.created" || snap.runs !== 0 || snap.jobs !== 0) {
    throw new Error(`Unexpected post-reset seed state: ${JSON.stringify(snap)}`);
  }
}

async function unlockPostAuth(page, token) {
  await page.goto(BASE_URL, { waitUntil: "domcontentloaded" });
  const input = page.getByLabel("Operator Bearer Credential");
  await input.waitFor({ state: "visible", timeout: 15_000 });
  try {
    await input.fill(token);
    await page.getByRole("button", { name: "Unlock Console", exact: true }).click();
    await page.getByText("Credential active").waitFor({ state: "visible", timeout: 15_000 });
    await input.waitFor({ state: "detached", timeout: 5_000 });
  } catch (err) {
    if ((await input.count()) > 0) {
      await input.fill("").catch(() => undefined);
    }
    throw new Error(redact(err, token));
  }
  const storage = await page.evaluate(() => ({
    local: Object.keys(window.localStorage),
    session: Object.keys(window.sessionStorage),
  }));
  if (storage.local.length || storage.session.length) {
    throw new Error("Unexpected browser storage entries detected after authentication.");
  }
}

async function assertNoTokenLeak(page, token, label) {
  const hasToken = await page.evaluate((t) => document.body.innerText.includes(t), token);
  const inputCount = await page.getByLabel("Operator Bearer Credential").count();
  if (hasToken || inputCount > 0) {
    throw new Error(`Privacy check failed at ${label} (hasToken=${hasToken}, inputCount=${inputCount}).`);
  }
}

async function blurActive(page) {
  await page.evaluate(() => {
    const active = document.activeElement;
    if (active && typeof active.blur === "function") active.blur();
  });
}

async function smoothScrollTo(page, targetY, recorder, durationMs = 700) {
  const startY = await page.evaluate(() => window.scrollY);
  const clamped = await page.evaluate((y) => {
    const maxScroll = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    return Math.min(Math.max(0, y), maxScroll);
  }, targetY);
  const steps = Math.max(2, Math.round(durationMs / FRAME_MS));
  for (let i = 1; i <= steps; i += 1) {
    const t = i / steps;
    const eased = t < 0.5 ? 2 * t * t : 1 - (-2 * t + 2) ** 2 / 2;
    await page.evaluate((y) => window.scrollTo(0, y), startY + (clamped - startY) * eased);
    await recorder.holdMs(FRAME_MS);
  }
}

async function elementTopY(page, selector, offset = 18) {
  return page.evaluate(
    ([sel, off]) => {
      const el = document.querySelector(sel);
      if (!el) return 0;
      const rect = el.getBoundingClientRect();
      return Math.max(0, window.scrollY + rect.top - off);
    },
    [selector, offset],
  );
}

async function saveShot(page, token, stagingDir, relFile, label) {
  await blurActive(page);
  await assertNoTokenLeak(page, token, label);
  const outPath = assertSafeNoSymlinkPath(path.join(stagingDir, relFile), stagingDir);
  await page.screenshot({ path: outPath, fullPage: false, animations: "disabled" });
  const dims = readPngDimensions(outPath);
  return { label, file: relFile, ...dims };
}

async function waitForArtifacts(page) {
  await page.getByText("Loading observation…").waitFor({ state: "detached", timeout: 15_000 });
  await page.getByText("Loading documentation excerpt…").waitFor({ state: "detached", timeout: 15_000 });
  await page.getByText("Loading detailed four-leg trial evidence…").waitFor({ state: "detached", timeout: 15_000 });
}

function parseRunRef(url) {
  const match = /\/runs\/([^/?#]+)/.exec(url);
  const runRef = match?.[1] ? decodeURIComponent(match[1]) : "";
  if (!RUN_REF_RE.test(runRef)) {
    throw new Error(`Could not parse valid run_ref from URL: ${url}`);
  }
  return runRef;
}

async function main() {
  assertSafeTarget();
  const ffmpegPath = findBundledFfmpeg();

  let browser = null;
  let context = null;
  let rejContext = null;
  let recorder = null;

  const { finalDir, manifest } = await stageAndPublishCapture({
    evidenceRoot: EVIDENCE_ROOT,
    cleanupHooks: [
      async () => {
        if (recorder) await recorder.abort();
      },
      async () => {
        if (rejContext) await rejContext.close();
      },
      async () => {
        if (context) await context.close();
      },
      async () => {
        if (browser) await browser.close();
      },
    ],
    runCapture: async (stagingDir) => {
      const consoleErrors = [];
      const shots = [];

      console.log("Resetting managed demo for primary continuous approval walkthrough...");
      resetDemo();
      const token = readToken();

      browser = await chromium.launch({ headless: true });
      context = await browser.newContext({ viewport: { width: WIDTH, height: HEIGHT } });
      const page = await context.newPage();
      page.on("pageerror", (err) => consoleErrors.push(`pageerror: ${redact(err.message, token)}`));
      page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(`console.error: ${redact(msg.text(), token)}`);
      });

      // Authenticate strictly BEFORE starting any video capture.
      await unlockPostAuth(page, token);
      await blurActive(page);
      await page.evaluate(() => window.scrollTo(0, 0));

      const videoRel = "webhook-demo-walkthrough.webm";
      const stagedVideo = assertSafeNoSymlinkPath(path.join(stagingDir, videoRel), stagingDir);
      recorder = createPostAuthRecorder(page, token, ffmpegPath, stagedVideo);
      await recorder.start();
      const t0 = Date.now();
      const logMark = (name) => console.log(`[${((Date.now() - t0) / 1000).toFixed(1)}s] ${name}`);

      // 0-15s: Start view, fill webhook preset, leave expected event unspecified, start run.
      logMark("Start view (unlocked, zero credential input)");
      await recorder.holdMs(2600);
      await page.getByRole("button", { name: "Fill webhook demo", exact: true }).click();
      await blurActive(page);
      logMark("Webhook demo preset populated (unspecified event)");
      await recorder.holdMs(5400);
      await page.locator("main").getByRole("button", { name: "Start Investigation", exact: true }).click();
      await blurActive(page);

      // 15-30s: Wait for clarification_required, capture 01-clarification.png, select customer.updated.
      await recorder.waitUntilCondition(
        page.getByTestId("run-status-badge").filter({ hasText: "Clarification required" }).waitFor({ timeout: 30_000 }),
      );
      await page.getByTestId("decision-source-model").filter({ hasText: "scripted-gemini" }).waitFor({ timeout: 10_000 });
      const approvedRunRef = parseRunRef(page.url());
      await blurActive(page);
      await smoothScrollTo(page, await elementTopY(page, ".stepper-card", 14), recorder, 500);
      shots.push(await saveShot(page, token, stagingDir, "01-clarification.png", "01-clarification"));
      logMark(`Clarification required (${approvedRunRef})`);
      await recorder.holdMs(6000);

      await page.getByRole("radio", { name: /customer\.updated/i }).check();
      await blurActive(page);
      logMark("Selected customer.updated");
      await recorder.holdMs(4200);
      await page.getByRole("button", { name: "Submit Clarification", exact: true }).click();
      await blurActive(page);

      // 30-50s: Candidate ready for review -> show rationale, diff, receipt, and contract citation.
      await recorder.waitUntilCondition(
        page.getByRole("button", { name: /^Review Proposed Change/i }).waitFor({ state: "visible", timeout: 45_000 }),
      );
      await page.getByRole("button", { name: /^Review Proposed Change/i }).click();
      await page.getByTestId("review-status-badge").waitFor({ state: "visible", timeout: 15_000 });
      await waitForArtifacts(page);
      await blurActive(page);
      await smoothScrollTo(page, await elementTopY(page, ".stepper-card", 12), recorder, 500);
      // Temporarily enlarge static screenshot viewport so lower contract evidence fits cleanly.
      await page.setViewportSize({ width: WIDTH, height: 1180 });
      await page.evaluate((y) => window.scrollTo(0, y), await elementTopY(page, ".stepper-card", 12));
      shots.push(await saveShot(page, token, stagingDir, "02-review-proposal.png", "02-review-proposal"));
      await page.setViewportSize({ width: WIDTH, height: HEIGHT });
      await page.evaluate((y) => window.scrollTo(0, y), await elementTopY(page, ".stepper-card", 12));
      logMark("Proposal review (rationale, diff, observed receipt, contract citation)");
      await recorder.holdMs(9500);

      await smoothScrollTo(page, await elementTopY(page, ".evidence-summary-grid", 24), recorder, 700);
      await recorder.holdMs(6500);

      // 50-70s: Show four isolated trial legs & approve.
      await smoothScrollTo(page, await elementTopY(page, ".trial-section", 20), recorder, 700);
      // Temporarily enlarge static screenshot viewport for comfortable top/bottom button margins.
      await page.setViewportSize({ width: WIDTH, height: 980 });
      await page.evaluate((y) => window.scrollTo(0, y), await elementTopY(page, ".trial-section", 20));
      shots.push(await saveShot(page, token, stagingDir, "03-trial-legs.png", "03-trial-legs"));
      await page.setViewportSize({ width: WIDTH, height: HEIGHT });
      await page.evaluate((y) => window.scrollTo(0, y), await elementTopY(page, ".trial-section", 20));
      logMark("Four-leg isolated trial evidence");
      await recorder.holdMs(10000);

      await smoothScrollTo(page, await elementTopY(page, ".decision-card", 16), recorder, 650);
      await recorder.holdMs(3200);
      await page.getByRole("button", { name: "Approve & Apply", exact: true }).click();
      await blurActive(page);
      logMark("Approved proposal");

      // 70-90s: Open persisted report & show resolved_verified, config_seq 1 -> 2, and both checks.
      await recorder.waitUntilCondition(
        page.getByRole("button", { name: /^Open Report & Export/i }).waitFor({ state: "visible", timeout: 30_000 }),
      );
      await page.getByRole("button", { name: /^Open Report & Export/i }).click();
      await recorder.waitUntilCondition(
        page.getByTestId("report-status-badge").filter({ hasText: "Verified resolution" }).waitFor({ timeout: 45_000 }),
      );
      await page.getByTestId("verification-status-badge").waitFor({ state: "visible", timeout: 15_000 });
      await waitForArtifacts(page);
      await blurActive(page);
      await smoothScrollTo(page, await elementTopY(page, ".stepper-card", 12), recorder, 600);
      logMark("Verified outcome header (resolved_verified, config_seq 1 -> 2)");
      await recorder.holdMs(6500);
      await smoothScrollTo(page, await elementTopY(page, ".verif-ref-strip", 210), recorder, 650);
      logMark("Applied diff, verification refs, and both persisted checks");
      await recorder.holdMs(7500);

      // Finish the single continuous recording before resizing for final static shots or switching runs.
      const { frameCount } = await recorder.finish();
      recorder = null;
      logMark(`Recording stopped (${frameCount} frames)`);

      await page.setViewportSize({ width: WIDTH, height: 1100 });
      await page.evaluate((y) => window.scrollTo(0, y), await elementTopY(page, ".stepper-card", 12));
      shots.push(await saveShot(page, token, stagingDir, "04-verified-outcome.png", "04-verified-outcome"));
      await page.setViewportSize({ width: WIDTH, height: HEIGHT });

      const verifDetails = page.locator("details", { hasText: "View verification check matrix & full revisions" });
      await verifDetails.locator("summary").click();
      await page.evaluate((el) => el.scrollIntoView({ block: "start" }), await verifDetails.elementHandle());
      await page.evaluate(() => window.scrollBy(0, -18));
      shots.push(await saveShot(page, token, stagingDir, "06-evidence-detail.png", "06-evidence-detail"));
      await verifDetails.locator("summary").click();

      await page.setViewportSize({ width: 1920, height: 1080 });
      await page.evaluate(() => window.scrollTo(0, 0));
      const overflow1920 = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      if (overflow1920 > 1) throw new Error(`1920x1080 horizontal overflow: ${overflow1920}px`);
      shots.push(await saveShot(page, token, stagingDir, "diagnostic-1920x1080-report.png", "diagnostic-1920x1080-report"));
      await page.setViewportSize({ width: WIDTH, height: HEIGHT });

      // Confirm persisted DB state for the recorded approval run.
      const dbApproved = queryDbJson(`
        SELECT json_build_object(
          'run_ref', r.run_ref,
          'status', r.status,
          'agent_backend', r.agent_backend,
          'model_id', r.model_id,
          'resolved_revision', r.resolved_revision,
          'config_seq', (SELECT config_seq::int FROM app.integrations WHERE integration_ref='lab-demo'),
          'event_type', (SELECT config->>'event_type' FROM app.integrations WHERE integration_ref='lab-demo'),
          'operations', (SELECT count(*)::int FROM app.operations WHERE run_ref=r.run_ref),
          'verifications', (SELECT count(*)::int FROM app.verification_results WHERE run_ref=r.run_ref),
          'operation_id', (SELECT operation_id FROM app.operations WHERE run_ref=r.run_ref LIMIT 1),
          'verification_ref', (SELECT verification_ref FROM app.verification_results WHERE run_ref=r.run_ref LIMIT 1)
        ) FROM app.runs r WHERE r.run_ref = '${approvedRunRef}';
      `);
      if (
        dbApproved.status !== "resolved_verified" ||
        dbApproved.agent_backend !== "stub" ||
        dbApproved.model_id !== "scripted-gemini" ||
        dbApproved.config_seq !== 2 ||
        dbApproved.event_type !== "customer.updated" ||
        dbApproved.operations !== 1 ||
        dbApproved.verifications !== 1
      ) {
        throw new Error(`Approved run DB check failed: ${JSON.stringify(dbApproved)}`);
      }

      // Strictly decode-verify and probe video inside staging directory before switching runs.
      const videoInfo = await verifyVideoDecode(ffmpegPath, stagedVideo, path.join(stagingDir, "verify-frames"));
      const videoBytes = fs.statSync(stagedVideo).size;

      await context.close();
      context = null;

      // Separate reset + rejection run strictly for 05-rejection-outcome.png.
      console.log("Resetting managed demo for separate rejection screenshot...");
      resetDemo();
      rejContext = await browser.newContext({ viewport: { width: WIDTH, height: HEIGHT } });
      const rejPage = await rejContext.newPage();
      rejPage.on("pageerror", (err) => consoleErrors.push(`rej pageerror: ${redact(err.message, token)}`));
      rejPage.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(`rej console.error: ${redact(msg.text(), token)}`);
      });
      await unlockPostAuth(rejPage, token);
      await rejPage.getByRole("button", { name: "Fill webhook demo", exact: true }).click();
      await rejPage.locator("main").getByRole("button", { name: "Start Investigation", exact: true }).click();
      await rejPage.getByTestId("run-status-badge").filter({ hasText: "Clarification required" }).waitFor({ timeout: 30_000 });
      const rejectedRunRef = parseRunRef(rejPage.url());
      await rejPage.getByRole("radio", { name: /customer\.updated/i }).check();
      await rejPage.getByRole("button", { name: "Submit Clarification", exact: true }).click();
      await rejPage.getByRole("button", { name: /^Review Proposed Change/i }).waitFor({ state: "visible", timeout: 45_000 });
      await rejPage.getByRole("button", { name: /^Review Proposed Change/i }).click();
      await rejPage.getByTestId("review-status-badge").waitFor({ state: "visible", timeout: 15_000 });
      await waitForArtifacts(rejPage);
      await rejPage.getByLabel(/Decision Reason/i).fill("Hold change pending scheduled maintenance window");
      await rejPage.getByRole("button", { name: "Reject Proposal", exact: true }).click();
      await rejPage.getByRole("button", { name: /^Open Report & Export/i }).waitFor({ state: "visible", timeout: 30_000 });
      await rejPage.getByRole("button", { name: /^Open Report & Export/i }).click();
      await rejPage.getByTestId("report-status-badge").filter({ hasText: "Rejected — config unchanged" }).waitFor({ timeout: 30_000 });
      await waitForArtifacts(rejPage);
      await rejPage.evaluate((y) => window.scrollTo(0, y), await elementTopY(rejPage, ".stepper-card", 12));
      shots.push(await saveShot(rejPage, token, stagingDir, "05-rejection-outcome.png", "05-rejection-outcome"));

      const dbRejected = queryDbJson(`
        SELECT json_build_object(
          'run_ref', r.run_ref,
          'status', r.status,
          'terminal_reason', r.terminal_reason,
          'agent_backend', r.agent_backend,
          'model_id', r.model_id,
          'config_seq', (SELECT config_seq::int FROM app.integrations WHERE integration_ref='lab-demo'),
          'event_type', (SELECT config->>'event_type' FROM app.integrations WHERE integration_ref='lab-demo'),
          'operations', (SELECT count(*)::int FROM app.operations WHERE run_ref=r.run_ref),
          'verifications', (SELECT count(*)::int FROM app.verification_results WHERE run_ref=r.run_ref)
        ) FROM app.runs r WHERE r.run_ref = '${rejectedRunRef}';
      `);
      if (
        dbRejected.status !== "diagnosed" ||
        dbRejected.terminal_reason !== "proposal_rejected" ||
        dbRejected.agent_backend !== "stub" ||
        dbRejected.model_id !== "scripted-gemini" ||
        dbRejected.config_seq !== 1 ||
        dbRejected.event_type !== "customer.created" ||
        dbRejected.operations !== 0 ||
        dbRejected.verifications !== 0
      ) {
        throw new Error(`Rejected run DB check failed: ${JSON.stringify(dbRejected)}`);
      }

      if (consoleErrors.length > 0) {
        throw new Error(`Unexpected browser errors:\n${consoleErrors.join("\n")}`);
      }

      return {
        captured_at: new Date().toISOString(),
        video: {
          path: videoRel,
          format: `webm/${videoInfo.codec}`,
          silent: videoInfo.silent,
          width: videoInfo.width,
          height: videoInfo.height,
          fps: FPS,
          frames: frameCount,
          duration_seconds: videoInfo.probedDuration,
          bytes: videoBytes,
          run_ref: approvedRunRef,
          verify_frames: videoInfo.verifyFrames,
        },
        approved_run: dbApproved,
        rejected_run: dbRejected,
        screenshots: shots,
        console_errors: consoleErrors.length,
        post_auth_capture_only: true,
      };
    },
  });

  console.log(JSON.stringify({ published_dir: finalDir, ...manifest }, null, 2));
}

const isDirect = Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isDirect) {
  main().catch((err) => {
    console.error(err instanceof Error ? err.message : String(err));
    process.exit(1);
  });
}

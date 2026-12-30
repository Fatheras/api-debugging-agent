// Focused deterministic regression tests for web/e2e/capture-media.mjs.
// Runs via Node's built-in test runner (node --test web/e2e/capture-media.test.mjs).
// Excluded from Playwright discovery and tsconfig.e2e.json.

import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  assertSafeNoSymlinkPath,
  createPostAuthRecorder,
  stageAndPublishCapture,
  verifyVideoDecode,
} from "./capture-media.mjs";

const SYNTH_TOKEN = "SYNTH_TEST_TOKEN_DO_NOT_LEAK_43B1";

function findBundledFfmpeg() {
  const cacheRoot = path.join(os.homedir(), ".cache", "ms-playwright");
  if (!fs.existsSync(cacheRoot)) return null;
  for (const entry of fs.readdirSync(cacheRoot).sort().reverse()) {
    if (entry.startsWith("ffmpeg-")) {
      const candidate = path.join(cacheRoot, entry, "ffmpeg-linux");
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  return null;
}

function makeFakePage(frameBytes = 128) {
  const buf = Buffer.alloc(frameBytes, 0x41);
  return {
    evaluate: async () => false,
    getByLabel: () => ({ count: async () => 0 }),
    screenshot: async () => buf,
  };
}

function makeStubScript(dir, name, source) {
  const filePath = path.join(dir, name);
  fs.writeFileSync(filePath, source, { mode: 0o600 });
  return filePath;
}

function validPngBuffer() {
  // Minimal 24+ byte PNG header declaring 1440x900 for header validation tests.
  const buf = Buffer.alloc(32, 0);
  buf.write("\x89PNG\r\n\x1a\n", 0, "binary");
  buf.writeUInt32BE(13, 8);
  buf.write("IHDR", 12, "ascii");
  buf.writeUInt32BE(1440, 16);
  buf.writeUInt32BE(900, 20);
  return buf;
}

test("1. encoder executable cannot be started rejects cleanly without hanging", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-enoent-"));
  try {
    const missingBin = path.join(tmp, "does-not-exist-ffmpeg");
    const recorder = createPostAuthRecorder(makeFakePage(), SYNTH_TOKEN, missingBin, path.join(tmp, "out.webm"));
    await assert.rejects(
      () => recorder.start(),
      (err) => {
        assert.match(err.message, /FFmpeg|ENOENT|spawn/i);
        assert.ok(!err.message.includes(SYNTH_TOKEN));
        return true;
      },
    );
    await recorder.abort();
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("2. encoder exits unexpectedly before finish surfaces error with zero unhandled rejections", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-early-exit-"));
  try {
    const stub = makeStubScript(
      tmp,
      "early-exit.mjs",
      `
      process.stderr.write("synthetic encoder crash\\n");
      setTimeout(() => process.exit(23), 20);
      `,
    );
    const recorder = createPostAuthRecorder(makeFakePage(), SYNTH_TOKEN, process.execPath, path.join(tmp, "out.webm"), {
      ffmpegArgs: [stub],
      fps: 10,
    });
    await recorder.start();
    await assert.rejects(
      async () => {
        await recorder.holdMs(120);
        await recorder.finish();
      },
      (err) => {
        assert.match(err.message, /code=23|synthetic encoder crash|closed unexpectedly/i);
        assert.match(err.message, /synthetic encoder crash/);
        return true;
      },
    );
    await recorder.abort();
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("3. encoder stdin closes/fails under backpressure without hanging and bounds shutdown", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-backpressure-"));
  try {
    // Never read stdin so write() enters backpressure; exit abruptly while write is pending.
    const stub = makeStubScript(
      tmp,
      "stall-then-exit.mjs",
      `
      process.stderr.write("pipe broken under load\\n");
      setTimeout(() => process.exit(17), 80);
      `,
    );
    const largePage = makeFakePage(2 * 1024 * 1024);
    const recorder = createPostAuthRecorder(largePage, SYNTH_TOKEN, process.execPath, path.join(tmp, "out.webm"), {
      ffmpegArgs: [stub],
      fps: 10,
      shutdownTimeoutMs: 500,
    });
    await assert.rejects(
      async () => {
        await recorder.start();
        for (let i = 0; i < 16; i += 1) {
          await recorder.captureFrame();
        }
        await recorder.finish();
      },
      (err) => {
        assert.match(err.message, /stdin|pipe broken|exited unexpectedly|code=17|EPIPE/i);
        return true;
      },
    );
    await recorder.abort();

    // Also confirm abort() terminates a stubborn child process within bounded time.
    const hangStub = makeStubScript(
      tmp,
      "hang-ignore-sigterm.mjs",
      `
      process.on("SIGTERM", () => {});
      setInterval(() => {}, 1000);
      `,
    );
    const hangRecorder = createPostAuthRecorder(makeFakePage(32), SYNTH_TOKEN, process.execPath, path.join(tmp, "h.webm"), {
      ffmpegArgs: [hangStub],
      shutdownTimeoutMs: 200,
      killGraceMs: 500,
    });
    await hangRecorder.start();
    // Wait briefly so the child installs its SIGTERM handler before abort().
    await new Promise((r) => setTimeout(r, 80));
    const t0 = Date.now();
    await hangRecorder.abort();
    const elapsed = Date.now() - t0;
    assert.ok(elapsed >= 150 && elapsed < 2000, `abort() should escalate SIGTERM -> SIGKILL cleanly (took ${elapsed}ms)`);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("4. frame extraction failure after successful metadata probe rejects cleanly", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-frame-fail-"));
  try {
    const videoPath = path.join(tmp, "dummy.webm");
    fs.writeFileSync(videoPath, Buffer.from("synthetic-video-bytes"));
    const framesDir = path.join(tmp, "frames");
    const pngHex = validPngBuffer().toString("hex");
    const stub = makeStubScript(
      tmp,
      "fake-ffmpeg.mjs",
      `
      import fs from "node:fs";
      const args = process.argv.slice(2);
      const out = args[args.length - 1];
      if (args.includes("-xerror") && out === "/dev/null") {
        process.exit(0);
      }
      if (args.includes("info") && out.endsWith("verify-start.png")) {
        fs.writeFileSync(out, Buffer.from("${pngHex}", "hex"));
        process.stderr.write("Input #0, matroska,webm, from 'dummy.webm':\\n");
        process.stderr.write("  Duration: 00:01:10.00, start: 0.000000\\n");
        process.stderr.write("  Stream #0:0: Video: vp9 (Profile 0), yuv420p, 1440x900, 5 fps\\n");
        process.stderr.write("Output #0, image2, to 'verify-start.png':\\n");
        process.stderr.write("  Stream #0:0: Video: png, rgb24, 1440x900, 5 fps\\n");
        process.exit(0);
      }
      if (out.endsWith("verify-mid.png")) {
        process.stderr.write("synthetic mid-frame seek failure\\n");
        process.exit(42);
      }
      process.exit(1);
      `,
    );
    // Executable wrapper script so verifyVideoDecode invokes it identically to ffmpeg-linux.
    const wrapper = path.join(tmp, "ffmpeg-wrapper.sh");
    fs.writeFileSync(wrapper, `#!/usr/bin/env bash\nexec "${process.execPath}" "${stub}" "$@"\n`, { mode: 0o700 });
    await assert.rejects(
      () => verifyVideoDecode(wrapper, videoPath, framesDir),
      (err) => {
        assert.match(err.message, /verify-mid\.png/);
        assert.match(err.message, /synthetic mid-frame seek failure/);
        return true;
      },
    );

    // Confirm metadata guard rejects non-silent video with an audio stream.
    const audioStub = makeStubScript(
      tmp,
      "fake-ffmpeg-audio.mjs",
      `
      import fs from "node:fs";
      const args = process.argv.slice(2);
      const out = args[args.length - 1];
      if (args.includes("-xerror") && out === "/dev/null") process.exit(0);
      if (args.includes("info") && out.endsWith("verify-start.png")) {
        fs.writeFileSync(out, Buffer.from("${pngHex}", "hex"));
        process.stderr.write("Input #0, matroska,webm, from 'dummy.webm':\\n");
        process.stderr.write("  Duration: 00:01:10.00, start: 0.000000\\n");
        process.stderr.write("  Stream #0:0: Video: vp9 (Profile 0), yuv420p, 1440x900, 5 fps\\n");
        process.stderr.write("  Stream #0:1: Audio: opus, 48000 Hz, stereo\\n");
        process.stderr.write("Output #0, image2, to 'verify-start.png':\\n");
        process.stderr.write("  Stream #0:0: Video: png, rgb24, 1440x900, 5 fps\\n");
        process.exit(0);
      }
      process.exit(1);
      `,
    );
    const audioWrapper = path.join(tmp, "ffmpeg-audio-wrapper.sh");
    fs.writeFileSync(audioWrapper, `#!/usr/bin/env bash\nexec "${process.execPath}" "${audioStub}" "$@"\n`, {
      mode: 0o700,
    });
    await assert.rejects(
      () => verifyVideoDecode(audioWrapper, videoPath, path.join(tmp, "frames-audio")),
      /unexpected audio stream/i,
    );
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("5. invalid or truncated video fails strict decode verification with bundled ffmpeg", async (t) => {
  const ffmpeg = findBundledFfmpeg();
  if (!ffmpeg) {
    t.skip("Playwright bundled ffmpeg-linux not installed");
    return;
  }
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-bad-video-"));
  try {
    const corrupt = path.join(tmp, "corrupt.webm");
    fs.writeFileSync(corrupt, Buffer.from("not-a-valid-webm-container-truncated"));
    await assert.rejects(
      () => verifyVideoDecode(ffmpeg, corrupt, path.join(tmp, "frames")),
      /FFmpeg strict decode failed/i,
    );

    // Also test a disposable truncated copy of an existing WebM if present locally (read-only).
    const sample = path.resolve(".cache/browser-evidence/presentation/webhook-demo-walkthrough.webm");
    if (fs.existsSync(sample)) {
      const fd = fs.openSync(sample, "r");
      const slice = Buffer.alloc(180_000);
      const readBytes = fs.readSync(fd, slice, 0, slice.length, 0);
      fs.closeSync(fd);
      const truncated = path.join(tmp, "truncated.webm");
      fs.writeFileSync(truncated, slice.subarray(0, readBytes));
      await assert.rejects(
        () => verifyVideoDecode(ffmpeg, truncated, path.join(tmp, "frames-trunc")),
        /FFmpeg strict decode emitted unexpected diagnostics:.*File ended prematurely|FFmpeg strict decode failed/i,
      );
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("6 & 7. later failure preserves existing evidence set and removes staging even if close hook throws", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-publish-fail-"));
  try {
    const priorDir = path.join(tmp, "presentation");
    fs.mkdirSync(priorDir, { recursive: true });
    fs.writeFileSync(path.join(priorDir, "presentation-manifest.json"), '{"keep":"original"}\n');
    const priorContent = fs.readFileSync(path.join(priorDir, "presentation-manifest.json"), "utf8");

    await assert.rejects(
      () =>
        stageAndPublishCapture({
          evidenceRoot: tmp,
          cleanupHooks: [
            async () => {
              throw new Error("simulated browser close failure");
            },
          ],
          runCapture: async (stagingDir) => {
            fs.writeFileSync(path.join(stagingDir, "01-clarification.png"), "partial-shot");
            throw new Error("simulated rejection check failure");
          },
        }),
      /simulated rejection check failure/,
    );

    assert.equal(fs.readFileSync(path.join(priorDir, "presentation-manifest.json"), "utf8"), priorContent);
    const runsRoot = path.join(tmp, "presentation-runs");
    assert.deepEqual(fs.readdirSync(runsRoot), [], "staging directory must be removed after failure");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("8. successful publish writes consistent relative manifest and rejects symlink escapes", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-publish-ok-"));
  try {
    const { finalDir, manifest } = await stageAndPublishCapture({
      evidenceRoot: tmp,
      runCapture: async (stagingDir) => {
        fs.mkdirSync(path.join(stagingDir, "verify-frames"), { recursive: true, mode: 0o700 });
        fs.writeFileSync(path.join(stagingDir, "webhook-demo-walkthrough.webm"), "fake-webm");
        fs.writeFileSync(path.join(stagingDir, "01-clarification.png"), "fake-png");
        fs.writeFileSync(path.join(stagingDir, "verify-frames", "verify-start.png"), "fake-start");
        return {
          video: { path: "webhook-demo-walkthrough.webm", verify_frames: ["verify-frames/verify-start.png"] },
          screenshots: [{ label: "01-clarification", file: "01-clarification.png" }],
        };
      },
    });
    assert.ok(fs.existsSync(path.join(finalDir, "presentation-manifest.json")));
    const written = JSON.parse(fs.readFileSync(path.join(finalDir, "presentation-manifest.json"), "utf8"));
    assert.deepEqual(written, manifest);
    assert.equal(path.isAbsolute(written.video.path), false);
    assert.equal(fs.readdirSync(path.join(tmp, "presentation-runs")).length, 1);

    // Symlink component must be rejected by assertSafeNoSymlinkPath and stageAndPublishCapture.
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-outside-"));
    try {
      const symLinkPath = path.join(tmp, "link-out");
      fs.symlinkSync(outside, symLinkPath);
      assert.throws(() => assertSafeNoSymlinkPath(path.join(symLinkPath, "file.png"), tmp), /symlink/i);
      await assert.rejects(
        () =>
          stageAndPublishCapture({
            evidenceRoot: tmp,
            runCapture: async (stagingDir) => {
              const badLink = path.join(stagingDir, "01.png");
              fs.symlinkSync(path.join(outside, "target.png"), badLink);
              return {
                video: { path: "01.png", verify_frames: [] },
                screenshots: [],
              };
            },
          }),
        /symlink/i,
      );
    } finally {
      fs.rmSync(outside, { recursive: true, force: true });
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

function isPidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    if (err && typeof err === "object" && "code" in err && err.code === "ESRCH") {
      return false;
    }
    throw err;
  }
}

async function waitForPidFile(pidFile, timeoutMs = 2_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (fs.existsSync(pidFile)) {
      const raw = fs.readFileSync(pidFile, "utf8").trim();
      const pid = Number(raw);
      if (Number.isInteger(pid) && pid > 0) return pid;
    }
    await new Promise((r) => setTimeout(r, 15));
  }
  throw new Error(`Timed out waiting for PID file: ${pidFile}`);
}

test("9. waitUntilCondition observes immediate, mid-screenshot, successful, and concurrent rejections", { timeout: 10_000 }, async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-wait-"));
  let lateHandled = 0;
  const onHandled = () => {
    lateHandled += 1;
  };
  process.on("rejectionHandled", onHandled);
  try {
    const okStub = makeStubScript(
      tmp,
      "ok-eof.mjs",
      `
      process.stdin.resume();
      process.stdin.on("end", () => process.exit(0));
      `,
    );

    // A. Immediately rejected waitPromise while captureFrame() is still pending.
    let releaseShotA;
    let shotStartedA;
    const shotGateA = new Promise((r) => {
      shotStartedA = r;
    });
    let shotCallA = 0;
    const pageA = {
      evaluate: async () => false,
      getByLabel: () => ({ count: async () => 0 }),
      screenshot: () => {
        shotCallA += 1;
        if (shotCallA === 1) return Promise.resolve(Buffer.alloc(32));
        shotStartedA();
        return new Promise((r) => {
          releaseShotA = () => r(Buffer.alloc(32));
        });
      },
    };
    const rA = createPostAuthRecorder(pageA, SYNTH_TOKEN, process.execPath, path.join(tmp, "a.webm"), {
      ffmpegArgs: [okStub],
      fps: 20,
    });
    await rA.start();
    const waitErrA = new Error("synthetic immediate UI failure");
    const waitPromiseA = rA.waitUntilCondition(Promise.reject(waitErrA));
    await shotGateA;
    releaseShotA();
    await assert.rejects(() => waitPromiseA, (err) => err === waitErrA);
    await rA.finish();

    // B. Browser wait rejects while the initial waitUntilCondition screenshot is pending.
    let rejectWaitB;
    let releaseShotB;
    let shotStartedB;
    const shotGateB = new Promise((r) => {
      shotStartedB = r;
    });
    let shotCallB = 0;
    const pageB = {
      evaluate: async () => false,
      getByLabel: () => ({ count: async () => 0 }),
      screenshot: () => {
        shotCallB += 1;
        if (shotCallB === 1) return Promise.resolve(Buffer.alloc(32));
        shotStartedB();
        return new Promise((r) => {
          releaseShotB = () => r(Buffer.alloc(32));
        });
      },
    };
    const rB = createPostAuthRecorder(pageB, SYNTH_TOKEN, process.execPath, path.join(tmp, "b.webm"), {
      ffmpegArgs: [okStub],
      fps: 20,
    });
    await rB.start();
    const waitErrB = new Error("synthetic mid-screenshot UI failure");
    const pendingB = new Promise((_, reject) => {
      rejectWaitB = () => reject(waitErrB);
    });
    const waitPromiseB = rB.waitUntilCondition(pendingB);
    await shotGateB;
    rejectWaitB();
    await new Promise((r) => setTimeout(r, 25));
    releaseShotB();
    await assert.rejects(() => waitPromiseB, (err) => err === waitErrB);
    await rB.finish();

    // C. Successful browser wait captures final frame and finishes cleanly.
    let resolveWaitC;
    let shotCountC = 0;
    const pageC = {
      evaluate: async () => false,
      getByLabel: () => ({ count: async () => 0 }),
      screenshot: async () => {
        shotCountC += 1;
        return Buffer.alloc(32);
      },
    };
    const rC = createPostAuthRecorder(pageC, SYNTH_TOKEN, process.execPath, path.join(tmp, "c.webm"), {
      ffmpegArgs: [okStub],
      fps: 20,
    });
    await rC.start();
    const pendingC = new Promise((resolve) => {
      resolveWaitC = resolve;
    });
    const waitPromiseC = rC.waitUntilCondition(pendingC);
    setTimeout(() => resolveWaitC("ready"), 30);
    await waitPromiseC;
    const resC = await rC.finish();
    assert.ok(shotCountC >= 3, `expected start + loop + final screenshots, got ${shotCountC}`);
    assert.ok(resC.frameCount >= 2);

    // D. Concurrent captureFrame failure and browser wait rejection leave zero unhandled rejections.
    let rejectShotD;
    let shotStartedD;
    const shotGateD = new Promise((r) => {
      shotStartedD = r;
    });
    let shotCallD = 0;
    const pageD = {
      evaluate: async () => false,
      getByLabel: () => ({ count: async () => 0 }),
      screenshot: () => {
        shotCallD += 1;
        if (shotCallD === 1) return Promise.resolve(Buffer.alloc(32));
        shotStartedD();
        return new Promise((_, reject) => {
          rejectShotD = () => reject(new Error("synthetic screenshot failure"));
        });
      },
    };
    const rD = createPostAuthRecorder(pageD, SYNTH_TOKEN, process.execPath, path.join(tmp, "d.webm"), {
      ffmpegArgs: [okStub],
      fps: 20,
    });
    await rD.start();
    const waitPromiseD = rD.waitUntilCondition(Promise.reject(new Error("synthetic concurrent UI failure")));
    await shotGateD;
    rejectShotD();
    await assert.rejects(() => waitPromiseD, /synthetic screenshot failure/);
    await rD.abort();

    await new Promise((r) => setTimeout(r, 25));
    assert.equal(lateHandled, 0, "no browser wait rejection should be handled late");
  } finally {
    process.off("rejectionHandled", onHandled);
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("10. finish() and stalled writeChunk() enforce bounded timeouts and terminate child processes", { timeout: 10_000 }, async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cap-test-timeouts-"));
  try {
    // A. Consumes stdin, receives EOF, stays alive -> finish() times out and kills child.
    const pidA = path.join(tmp, "eof-hang.pid");
    const eofHangStub = makeStubScript(
      tmp,
      "eof-hang.mjs",
      `
      import fs from "node:fs";
      fs.writeFileSync(${JSON.stringify(pidA)}, String(process.pid));
      process.stderr.write("finalizing-stalled\\n");
      process.on("SIGTERM", () => {});
      process.stdin.resume();
      setInterval(() => {}, 1000);
      `,
    );
    const rA = createPostAuthRecorder(makeFakePage(64), SYNTH_TOKEN, process.execPath, path.join(tmp, "a.webm"), {
      ffmpegArgs: [eofHangStub],
      fps: 10,
      finishTimeoutMs: 200,
      shutdownTimeoutMs: 150,
      killGraceMs: 500,
    });
    await rA.start();
    const childPidA = await waitForPidFile(pidA);
    await assert.rejects(
      () => rA.finish(),
      (err) => {
        assert.match(err.message, /finalization timed out after 200ms/i);
        assert.match(err.message, /finalizing-stalled/);
        return true;
      },
    );
    assert.equal(isPidAlive(childPidA), false, "EOF-hanging child must be terminated after finish() timeout");
    await rA.abort();
    await rA.abort();

    // B. Refuses to consume stdin indefinitely while large write is pending -> writeChunk() times out and kills child.
    const pidB = path.join(tmp, "write-hang.pid");
    const writeHangStub = makeStubScript(
      tmp,
      "write-hang.mjs",
      `
      import fs from "node:fs";
      fs.writeFileSync(${JSON.stringify(pidB)}, String(process.pid));
      process.stderr.write("stdin-stalled\\n");
      process.on("SIGTERM", () => {});
      setInterval(() => {}, 1000);
      `,
    );
    const rB = createPostAuthRecorder(makeFakePage(1024 * 1024), SYNTH_TOKEN, process.execPath, path.join(tmp, "b.webm"), {
      ffmpegArgs: [writeHangStub],
      fps: 10,
      writeTimeoutMs: 200,
      shutdownTimeoutMs: 150,
      killGraceMs: 500,
    });
    await assert.rejects(
      async () => {
        await rB.start();
        for (let i = 0; i < 16; i += 1) {
          await rB.captureFrame();
        }
      },
      (err) => {
        assert.match(err.message, /write timed out after 200ms/i);
        assert.match(err.message, /stdin-stalled/);
        return true;
      },
    );
    const childPidB = await waitForPidFile(pidB);
    assert.equal(isPidAlive(childPidB), false, "stdin-stalled child must be terminated after write timeout");
    await rB.abort();

    // C. Normal finalization succeeds cleanly within finishTimeoutMs.
    const pidC = path.join(tmp, "ok-finalize.pid");
    const okStub = makeStubScript(
      tmp,
      "ok-finalize.mjs",
      `
      import fs from "node:fs";
      fs.writeFileSync(${JSON.stringify(pidC)}, String(process.pid));
      process.stdin.resume();
      process.stdin.on("end", () => setTimeout(() => process.exit(0), 60));
      `,
    );
    const rC = createPostAuthRecorder(makeFakePage(64), SYNTH_TOKEN, process.execPath, path.join(tmp, "c.webm"), {
      ffmpegArgs: [okStub],
      fps: 10,
      writeTimeoutMs: 1_000,
      finishTimeoutMs: 1_500,
    });
    await rC.start();
    const childPidC = await waitForPidFile(pidC);
    const finC = await rC.finish();
    assert.ok(finC.frameCount >= 1);
    assert.equal(isPidAlive(childPidC), false);
    await rC.abort();
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

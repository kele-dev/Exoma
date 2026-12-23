// Native omp host extension for Exoma. Managed by Exoma; do not edit by hand.
// Unlike the skill files, this extension is the enforcement boundary: omp's tool_call
// event can block a model-issued native tool call before execution.
import { spawn, spawnSync } from "node:child_process";
import { createInterface } from "node:readline";

const PYTHON = {{PYTHON_JSON}};
const HOOK = {{HOOK_JSON}};

function call(event, payload) {
  try {
    const run = spawnSync(PYTHON, [HOOK, event], {
      input: JSON.stringify(payload), encoding: "utf8", timeout: 30000, windowsHide: true,
    });
    if (run.status !== 0 || !run.stdout) return {};
    const parsed = JSON.parse(run.stdout);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    // A broken extension cannot safely invent a refusal; omp remains usable and the
    // contract tells the operator that native enforcement is unavailable.
    return {};
  }
}

// Only tool checks use the worker. Prompt submission stays synchronous so approval
// recording finishes before OMP can issue a tool. No policy decisions are cached.
const UNAVAILABLE = { deny: "[EXECUTION GATE] Exoma's hook is unavailable. Retry the tool call; if it persists, restart OMP and check exoma/hooks/hook-errors.log." };

function gateWorker(key) {
  const child = spawn(PYTHON, [HOOK, "PreToolUseStream"], {
    stdio: ["pipe", "pipe", "ignore"], windowsHide: true,
  });
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  let pending, timer, dead = false;
  function finish(value) {
    clearTimeout(timer);
    const resolve = pending;
    pending = undefined;
    resolve?.(value);
  }
  function stop() {
    if (dead) return;
    dead = true;
    finish(UNAVAILABLE);
    lines.close();
    child.kill();
  }
  child.once("error", stop);
  child.once("exit", stop);
  child.stdin.on("error", stop);
  child.stdout.on("error", stop);
  lines.on("close", stop);
  lines.on("line", line => {
    try {
      const result = JSON.parse(line);
      if (!pending || !result || typeof result !== "object" || Array.isArray(result)) {
        stop();
      } else {
        finish(result);
      }
    } catch {
      stop();
    }
  });
  // Idle workers must not keep print mode or a closing OMP process alive.
  // A pending request's timer keeps its response awaited. Parent exit closes stdin.
  child.unref();
  child.stdin.unref?.();
  child.stdout.unref?.();
  return {
    key, stop,
    request(payload) {
      if (dead) return Promise.resolve(UNAVAILABLE);
      return new Promise(resolve => {
        pending = resolve;
        // Leave time for OMP's own 30-second handler deadline.
        timer = setTimeout(stop, 25000);
        try { child.stdin.write(JSON.stringify(payload) + "\n"); } catch { stop(); }
      });
    },
    get dead() { return dead; },
  };
}

function sessionId(ctx) {
  try { return ctx.sessionManager?.getSessionId?.(); } catch { return undefined; }
}

function cwd(ctx) {
  return ctx.cwd || process.cwd();
}

export default function exoma(pi) {
  pi.setLabel("Exoma host gates");
  let worker, closed = false, queue = Promise.resolve();
  function check(payload) {
    // OMP can issue parallel tool calls. One request/response at a time prevents
    // one session receiving another session's decision and preserves read limits.
    const result = queue.then(async () => {
      if (closed) return UNAVAILABLE;
      const key = JSON.stringify([process.cwd(), process.env.WORKFLOW_LOCAL_MODE,
        process.env.HOME, process.env.USERPROFILE, process.env.TEMP, process.env.TMP]);
      try {
        if (worker?.key !== key || worker?.dead) {
          worker?.stop();
          worker = gateWorker(key);
        }
        const response = await worker.request(payload);
        if (worker.dead) worker = undefined;
        return response;
      } catch {
        worker?.stop();
        worker = undefined;
        return UNAVAILABLE;
      }
    });
    queue = result.then(() => {}, () => {});
    return result;
  }
  pi.on("session_shutdown", () => {
    closed = true;
    worker?.stop();
    worker = undefined;
  });

  pi.on("session_start", (_event, ctx) => {
    closed = false;
    const sid = sessionId(ctx);
    if (!sid || process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    call("SessionStart", { session_id: sid, cwd: cwd(ctx) });
  });

  pi.on("input", (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid || !event || typeof event.text !== "string") return;
    call("UserPromptSubmit", { session_id: sid, cwd: cwd(ctx), prompt: event.text });
  });

  pi.on("before_agent_start", (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid) return;
    const payload = { session_id: sid, cwd: cwd(ctx) };
    // Print mode skips input. Stdin is raw; an argv skill is already expanded.
    // Only forward the skill name, never the expanded instructions as user consent.
    if ((ctx.mode === "print" || ctx.mode === "json") && event.reason === "prompt") {
      const prompt = event.prompt ?? "";
      const skill = /^\s*\/skill:exoma-([a-z][a-z0-9-]*)(?=\s|$)/i.exec(prompt)
        ?? /^\[IMPORTANT: User invoked the "exoma-([a-z][a-z0-9-]*)" skill;/.exec(prompt);
      if (skill) payload.print_skill = skill[1].toLowerCase();
    }
    const result = call("System", payload);
    if (!result.context) return;
    const base = typeof event.systemPrompt === "string" ? event.systemPrompt : "";
    return { systemPrompt: base ? base + "\n\n" + result.context : result.context };
  });

  pi.on("tool_call", async (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid || !event || typeof event.toolName !== "string") return;
    const result = await check({
      session_id: sid,
      cwd: cwd(ctx),
      tool_name: event.toolName,
      tool_input: event.input && typeof event.input === "object" ? event.input : {},
    });
    if (result.deny) return { block: true, reason: String(result.deny) };
    if (result.warn) return { additionalContext: String(result.warn) };
  });
}

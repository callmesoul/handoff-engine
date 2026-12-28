/** Create an ordinary task conversation without copying the source history. */
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { join } from "node:path";

const digest = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");

function failure(code, message, status = 400) {
  return Object.assign(new Error(message), { code, status });
}

/** DSH 0.4 moved the main directory into the workspace environment; keep 0.3 support. */
function mainDirectory(ctx, workspace) {
  const environments = ctx.workspaceRegistry.environments;
  if (environments && typeof environments.mainDirectory === "function" && workspace.defaultEnvironmentId !== undefined) {
    return environments.mainDirectory(workspace.defaultEnvironmentId);
  }
  return workspace.path;
}

function acceptedValue(receipt) {
  return {
    accepted: true,
    sessionId: receipt.sessionId,
    sourceSessionId: receipt.sourceSessionId,
    requestId: receipt.requestId,
    workspaceId: receipt.workspaceId,
    cwd: receipt.cwd,
  };
}

/** Only the source identity chooses the project; callers cannot supply a cwd. */
export function normalizeStartSession(body) {
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return { error: "body must be a JSON object" };
  }
  const allowed = new Set(["sourceSessionId", "requestId", "text", "title"]);
  if (Object.keys(body).some((key) => !allowed.has(key))) return { error: "unknown start-session field" };
  const value = {};
  for (const key of ["sourceSessionId", "requestId"]) {
    if (typeof body[key] !== "string" || !body[key].trim() || /[\x00-\x1f\x7f]/.test(body[key])) {
      return { error: `${key} must be a non-empty string without control characters` };
    }
    value[key] = body[key].trim();
  }
  if (typeof body.text !== "string" || !body.text.trim()) return { error: "text must contain non-whitespace" };
  value.text = body.text;
  if (body.title !== undefined) {
    if (typeof body.title !== "string" || !body.title.trim()) return { error: "title must be a non-empty string" };
    value.title = body.title.trim();
  }
  return value;
}

async function readReceipt(file) {
  try {
    return JSON.parse(await readFile(file, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return undefined;
    throw error; // A corrupt journal must not silently mint another conversation.
  }
}

async function updateReceipt(file, receipt) {
  const temp = `${file}.${process.pid}.${randomUUID()}.tmp`;
  await writeFile(temp, `${JSON.stringify(receipt)}\n`, { mode: 0o600 });
  await rename(temp, file);
}

/**
 * Durable identity reservation precedes the official create call. A crash or a
 * lost HTTP response therefore cannot allocate a second conversation on retry.
 * The receipt stores a content fingerprint, never the handoff prompt itself.
 */
export function createSessionStarter(ctx, stateDir) {
  const pending = new Map();

  async function run(envelope, signal) {
    const key = digest([envelope.sourceSessionId, envelope.requestId]);
    const fingerprint = digest(envelope);
    const file = join(stateDir, `${key}.json`);
    let receipt = await readReceipt(file);
    if (receipt === undefined) {
      signal?.throwIfAborted();
      const source = await ctx.sessionController.resolveAgent(envelope.sourceSessionId);
      if (source.error) throw source.error;
      const session = source.agent.session;
      if (ctx.workingDirectory.host(session) !== undefined) {
        throw failure("handoff/remote-host-unsupported", "automatic handoff sessions require a local execution host");
      }
      const cwd = ctx.workingDirectory.get(session);
      // Several workspaces may share one main directory in 0.4; prefer the
      // workspace that actually accounts the source session.
      const bySession = ctx.workspaceRegistry.resolveBySession?.(envelope.sourceSessionId);
      const workspace = bySession ?? await ctx.workspaceRegistry.resolveByPath(cwd);
      if (workspace === undefined) {
        throw failure("workspace/not-found", "the source session directory has no registered workspace", 404);
      }
      const agentPreset = ctx.get("agentPresets")?.presetForSession(session) ?? session.header.agentPreset;
      receipt = {
        version: 1,
        fingerprint,
        sourceSessionId: envelope.sourceSessionId,
        requestId: envelope.requestId,
        sessionId: `session-${randomUUID()}`,
        workspaceId: workspace.id,
        cwd: mainDirectory(ctx, workspace),
        ...(agentPreset === undefined ? {} : { agentPreset }),
        created: false,
      };
      await mkdir(stateDir, { recursive: true });
      try {
        await writeFile(file, `${JSON.stringify(receipt)}\n`, { flag: "wx", mode: 0o600 });
      } catch (error) {
        if (error.code !== "EEXIST") throw error;
        receipt = await readReceipt(file);
      }
    }
    if (receipt?.version !== 1 || receipt.fingerprint !== fingerprint ||
        receipt.sourceSessionId !== envelope.sourceSessionId || receipt.requestId !== envelope.requestId ||
        typeof receipt.sessionId !== "string" || !receipt.sessionId ||
        typeof receipt.workspaceId !== "string" || typeof receipt.cwd !== "string" ||
        typeof receipt.created !== "boolean") {
      throw failure("handoff/request-conflict", "requestId was already used for a different handoff, or its receipt is invalid", 409);
    }
    if (receipt.accepted === true) return acceptedValue(receipt);
    try {
      signal?.throwIfAborted();
      const workspace = ctx.workspaceRegistry.get(receipt.workspaceId);
      if (workspace === undefined || mainDirectory(ctx, workspace) !== receipt.cwd) {
        throw failure("workspace/not-found", "the reserved handoff workspace is no longer available", 404);
      }
      let target = await ctx.sessionController.resolveAgent(receipt.sessionId);
      if (target.error) {
        if (target.error.code !== "session/not-found" || receipt.created) throw target.error;
        const created = await ctx.sessionController.create({
          sessionId: receipt.sessionId,
          workspaceId: receipt.workspaceId,
          ...(receipt.agentPreset === undefined ? {} : { agentPreset: receipt.agentPreset }),
        });
        if (created.sessionId !== receipt.sessionId) {
          throw failure("handoff/session-conflict", "the reserved session could not be reused; refusing to prompt another session", 409);
        }
        target = await ctx.sessionController.resolveAgent(receipt.sessionId);
        if (target.error) throw target.error;
      }
      // Session ownership is authoritative in 0.4; a directory lookup can pick
      // a different workspace when several share the same main directory.
      const owner = ctx.workspaceRegistry.resolveBySession?.(receipt.sessionId);
      let belongs = owner !== undefined
        ? owner.id === receipt.workspaceId
        : ctx.workingDirectory.get(target.agent.session) === mainDirectory(ctx, workspace) &&
          (typeof ctx.workspaceRegistry.resolveBySession === "function" ||
           (await ctx.workspaceRegistry.resolveByPath(ctx.workingDirectory.get(target.agent.session)))?.id === receipt.workspaceId);
      if (!belongs || ctx.workingDirectory.host(target.agent.session) !== undefined) {
        throw failure("handoff/session-conflict", "the handoff session no longer belongs to the reserved local workspace", 409);
      }
      // Also recover an interrupted workspace attachment after create succeeded.
      await workspace.attachSession(receipt.sessionId);
      if (!receipt.created) {
        receipt = { ...receipt, created: true };
        await updateReceipt(file, receipt);
      }
      if (receipt.prepared !== true) {
        if (envelope.title !== undefined) {
          await ctx.sessionController.rename({ sessionId: receipt.sessionId, title: envelope.title });
        }
        receipt = { ...receipt, prepared: true };
        await updateReceipt(file, receipt);
      }
      await ctx.sessionController.prompt({
        sessionId: receipt.sessionId,
        requestId: `handoff-start-${key}`,
        mode: "queue",
        content: [{ type: "text", text: envelope.text }],
      }, signal);
      await updateReceipt(file, { ...receipt, accepted: true });
      return acceptedValue(receipt);
    } catch (error) {
      error.sessionId = receipt.sessionId;
      throw error;
    }
  }

  return async (envelope, signal) => {
    const key = digest([envelope.sourceSessionId, envelope.requestId]);
    // Serialize conflicting payloads too, so each gets fingerprint validation.
    const operation = (pending.get(key) ?? Promise.resolve()).then(() => run(envelope, signal));
    const settled = operation.then(() => undefined, () => undefined);
    pending.set(key, settled);
    try {
      return await operation;
    } finally {
      if (pending.get(key) === settled) pending.delete(key);
    }
  };
}

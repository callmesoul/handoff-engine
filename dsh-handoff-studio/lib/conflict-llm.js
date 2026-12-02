/**
 * One tool-free DSH model attempt. The caller must keep the exact model-visible
 * input reconstructable from its session log and must not mutate it while the
 * request is in flight. This helper does not create a Session or retry calls.
 *
 * The owning Cordis plugin must inject `llm` and mount a provider adapter.
 * @param {object} ctx Cordis context with the injected llm service.
 * @param {object} options
 * @param {string} options.provider Registered provider route.
 * @param {string} options.model Model identifier for that route.
 * @param {string} options.prompt One-shot user text.
 * @param {string} [options.system] Optional one-shot system text.
 * @param {string} [options.reasoningEffort] Adapter-owned effort identifier.
 * @param {number} [options.maxTokens] Output token limit.
 * @param {AbortSignal} [options.signal] Cancellation passed to DSH.
 * @returns {Promise<string>} Complete visible model text, never partial output.
 * @throws {Error} On cancellation, provider failure, incomplete or invalid stream.
 *   Terminal failures expose `code` and `failure`; cancellation has name AbortError.
 */
export async function streamConflictText(ctx, options) {
  if (!ctx?.llm || typeof ctx.llm.stream !== "function") {
    throw new TypeError("DSH llm service is not injected");
  }
  if (!options || typeof options !== "object" ||
      typeof options.provider !== "string" || !options.provider.trim() ||
      typeof options.model !== "string" || !options.model.trim() ||
      typeof options.prompt !== "string" || !options.prompt.trim()) {
    throw new TypeError("provider, model and non-empty prompt are required strings");
  }
  if (options.system !== undefined && typeof options.system !== "string") {
    throw new TypeError("system must be a string");
  }
  if (options.reasoningEffort !== undefined &&
      (typeof options.reasoningEffort !== "string" || !options.reasoningEffort)) {
    throw new TypeError("reasoningEffort must be a non-empty string");
  }
  if (options.maxTokens !== undefined &&
      (!Number.isSafeInteger(options.maxTokens) || options.maxTokens <= 0)) {
    throw new TypeError("maxTokens must be a positive safe integer");
  }
  const { provider, model, prompt, system, reasoningEffort, maxTokens, signal } = options;
  const aborted = () => {
    const error = new Error("Model call aborted");
    error.name = "AbortError";
    error.code = "ABORTED";
    return error;
  };
  if (signal?.aborted) throw aborted();
  const request = {
    provider, model,
    messages: [{ role: "user", content: [{ type: "text", text: prompt }] }],
    tools: [],
    ...(system !== undefined ? { system } : {}),
    ...(reasoningEffort !== undefined ? { reasoningEffort } : {}),
    ...(maxTokens !== undefined ? { maxTokens } : {}),
    ...(signal !== undefined ? { signal } : {}),
  };
  const blocks = new Map();
  let finish;
  for await (const chunk of ctx.llm.stream(request)) {
    if (signal?.aborted) throw aborted();
    if (!chunk || typeof chunk !== "object" || finish) {
      throw new Error("Invalid DSH stream: data after finish or malformed chunk");
    }
    if (chunk.type === "block-start") {
      if (!Number.isSafeInteger(chunk.index) || chunk.index < 0 || blocks.has(chunk.index)) {
        throw new Error("Invalid DSH stream: duplicate or invalid block index");
      }
      if (chunk.blockType === "tool-call") throw new Error("Unexpected tool call in tool-free request");
      blocks.set(chunk.index, { type: chunk.blockType, closed: false, text: "" });
    } else if (chunk.type === "block-end") {
      const block = blocks.get(chunk.index);
      if (!block || block.closed || !chunk.block || chunk.block.type !== block.type) {
        throw new Error("Invalid DSH stream: unexpected block end");
      }
      if (block.type === "text") {
        if (typeof chunk.block.text !== "string") throw new Error("Invalid DSH text block");
        block.text = chunk.block.text;
      }
      block.closed = true;
    } else if (chunk.type === "tool-call-delta") {
      throw new Error("Unexpected tool call in tool-free request");
    } else if (chunk.type === "finish") {
      finish = chunk.reason;
      if (!finish || typeof finish.kind !== "string") throw new Error("Invalid DSH finish reason");
    }
  }
  if (signal?.aborted) throw aborted();
  if (!finish) throw new Error("Incomplete DSH stream: missing finish");
  if (finish.kind === "error" || finish.kind === "aborted") {
    const failure = finish.failure;
    const error = new Error(typeof failure?.message === "string" ? failure.message : `Model call ${finish.kind}`);
    error.code = typeof failure?.code === "string" ? failure.code : (finish.kind === "aborted" ? "ABORTED" : "UNKNOWN");
    error.failure = failure;
    if (finish.kind === "aborted") error.name = "AbortError";
    throw error;
  }
  if (finish.kind !== "stop") throw new Error(`Model response did not complete: ${finish.kind}`);
  if ([...blocks.values()].some((block) => !block.closed)) throw new Error("Incomplete DSH stream: unclosed block");
  const text = [...blocks.entries()].sort(([a], [b]) => a - b)
    .filter(([, block]) => block.type === "text").map(([, block]) => block.text).join("");
  if (!text.trim()) throw new Error("Model response contains no visible text");
  return text;
}

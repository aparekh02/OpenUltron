# Prompt: set up a bigger coding model on the model host

Paste this into Claude Code on the machine that runs the model, opened in the repo that holds the Ollama and gateway setup.

---

This repo runs my local LLM setup on this Mac mini: Ollama plus the key-protected gateway (`/k/<key>/...`) that my MacBook reaches over Tailscale. My MacBook runs **OpenUltron**, a local voice assistant with a coding agent. Its coding agent now needs a stronger model than `qwen3.5:2b`, which is too small to code well. Please set one up here.

**Background on the client.** Clone it to see exactly how it calls the model:

```
git clone -b feat/macos-popup https://github.com/aparekh02/OpenUltron.git ~/OpenUltron-ref
```

Read these files in the clone:

- `src/ultron/server/code_pipeline.py`, class `LLM`: the coding engine's model calls.
- `src/ultron/server/ultron_brain.py`, functions `_local_body` and `_stream_completion`: the chat brain's calls.

From those, confirm what the gateway must pass through:

- `POST /api/chat` with `stream: true`, `think: false`, `format` (a JSON schema for structured output), `keep_alive: "30m"`, and `options.num_ctx` 16384, `num_predict` up to 8192, `temperature`, `top_p`, `repeat_penalty` and `repeat_last_n`.
- `POST /v1/chat/completions` with `tools`, `stream: true` and `reasoning_effort: "none"`.
- `GET /api/tags`.

Responses stream as NDJSON or SSE for up to about 10 minutes. The client reads for up to 600 s, so the gateway must not buffer or time out long streams. A mid-stream disconnect ("incomplete chunked read") happened once, so check the gateway's timeouts too.

This clone is for reference only: don't run OpenUltron here and don't push to it.

**Tasks:**

1. **Check the hardware.** Report the chip, the RAM, the free disk space, and the Ollama version.

2. **Fix GPU use.** `ollama ps` shows `qwen3.5:2b` with `size_vram` 0, so it runs on the CPU.
   - On Apple silicon it should use Metal. Look for whatever forces the CPU, in this repo's config or launch scripts and in the Ollama service: `OLLAMA_NUM_GPU=0`, `num_gpu: 0` in options or a Modelfile, an x86/Rosetta Ollama build (`file $(which ollama)`), Docker, or `launchctl` environment variables.
   - Fix it, restart, and confirm with `ollama ps` that the model is on the GPU. If it's an Intel Mac, say so.

3. **Pull the largest coding model that fits comfortably next to `qwen3.5:2b`**, which must stay installed because the chat brain uses it:
   - 16 GB RAM: `qwen2.5-coder:7b`
   - 24–32 GB: `qwen2.5-coder:14b`
   - 32 GB or more: `qwen3-coder:30b`

   Go one size down if memory or disk is tight.

4. **Configure Ollama.**
   - Set `OLLAMA_MAX_LOADED_MODELS=2` if both models fit in memory.
   - Set `OLLAMA_CONTEXT_LENGTH=16384`, or keep it if it's already set.
   - Make the settings persistent wherever this repo or the service defines Ollama's environment, then restart.

5. **Update the gateway** in this repo if it has a model allowlist, size or time limits, or strips any of the request fields listed above. Allow the new model. Keep the key check exactly as it is.

6. **Test through the gateway, the way the MacBook calls it** (use the key from wherever this repo keeps it, and never print it):
   - A structured-output call to the new model:

     ```
     {"model":"<NEW>","stream":false,"think":false,"format":{"type":"object","properties":{"files":{"type":"array","items":{"type":"string"}}},"required":["files"]},"messages":[{"role":"user","content":"List the files for a browser snake game. JSON."}]}
     ```

   - A streamed `/api/chat` call that generates about 2000 tokens of code (for example "Write a complete snake game in one HTML file"), to confirm long streams get through.
   - A `/v1/chat/completions` call with one tool definition, to confirm the 2B model still calls tools.

7. **Commit** any changes to this repo with a clear message. Don't commit keys or secrets.

8. **Report back:**
   - the exact new model name
   - tokens/s for both models
   - whether each runs on the GPU
   - RAM in use with both models loaded
   - what you changed and committed

   Never include the key.

---

Afterwards, on the MacBook, set `ULTRON_CODE_MODEL=<new model name>` in OpenUltron's `.env` and restart Ultron.

"""Uniform interface over Gemini / OpenAI / Anthropic.

Each call_* function returns a dict:
    {
        "ok": bool,
        "text": str | None,
        "model": str,
        "input_tokens": int,
        "output_tokens": int,
        "cost_usd": float,        # estimated, NOT billed
        "latency_ms": int,
        "error": str | None,      # human-readable when ok=False
    }

Prices below are current as of 2025-11 and may drift. They are estimates
for showing relative cost in the UI, not for billing.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

# Every local call — generation AND judging, both go through call_local — waits
# here before actually hitting Ollama. Nothing serialized concurrent local calls
# before this: six platforms generating and judging at once fired straight at
# one Ollama instance on an 8GB M3, and the same hardware limit CLAUDE.md already
# states for co-resident models ("two models cannot co-reside") applies just as
# much to concurrent REQUESTS. Measured effect of the missing gate: one judge
# call that should take ~30-70s uncontended took 370.8s under six-way contention
# and ended in an abstain, while a generation for the same batch was still
# competing for the same runtime. Serializing trades a faster *feeling* first
# result for a predictable one across the whole batch — the wall-clock total
# for "generate all six" was already dominated by this contention, just
# unevenly and invisibly.
_LOCAL_CALL_GATE = threading.Semaphore(1)


# (input $/Mtok, output $/Mtok)
PRICING = {
    "gemini-2.5-flash":           (0.075, 0.30),
    "claude-haiku-4-5-20251001":  (1.00,  5.00),
    "claude-sonnet-4-6":          (3.00,  15.00),
    "gpt-4o-mini":                (0.15,  0.60),
}


def _cost(model: str, in_tok: int, out_tok: int) -> float:
    rates = PRICING.get(model)
    if not rates:
        return 0.0
    return (in_tok / 1_000_000) * rates[0] + (out_tok / 1_000_000) * rates[1]


def local_only() -> bool:
    """True when no paid API call may be made, read fresh so it can't be stale."""
    return os.getenv("LOCAL_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def _refused(model: str) -> dict:
    return _empty_result(model, "LOCAL_ONLY=true — refused a paid API call")


def _gemini_schema(schema: dict):
    """Gemini's responseSchema is an OpenAPI subset and rejects `additionalProperties`.
    Strip it recursively; every other key we emit is valid there."""
    if isinstance(schema, dict):
        return {k: _gemini_schema(v) for k, v in schema.items()
                if k != "additionalProperties"}
    if isinstance(schema, list):
        return [_gemini_schema(v) for v in schema]
    return schema


def _empty_result(model: str, error: str) -> dict:
    return {
        "ok": False, "text": None, "model": model,
        "input_tokens": 0, "output_tokens": 0,
        "cost_usd": 0.0, "latency_ms": 0,
        "error": error,
    }


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 60):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def call_gemini(prompt: str, model: str = "gemini-2.5-flash", system: str = None,
                json_schema: dict = None, temperature: float = None) -> dict:
    # Single choke point for billing: every paid path goes through here.
    if local_only():
        return _refused(model)
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return _empty_result(model, "GEMINI_API_KEY not set")
    t0 = time.time()
    try:
        # Gemini is the incumbent generator and the only one with a scored history,
        # so it keeps the flat concatenation it has always had — splitting it into
        # systemInstruction would change the prompt and invalidate that baseline.
        if system:
            prompt = f"{system}\n\n{prompt}"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        gen_cfg = {"thinkingConfig": {"thinkingBudget": 0}}
        if temperature is not None:
            gen_cfg["temperature"] = temperature
        if json_schema:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = _gemini_schema(json_schema)
        data = _post_json(url, {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }, headers={})
        cand = (data.get("candidates") or [{}])[0]
        text = cand.get("content", {}).get("parts", [{}])[0].get("text", "")
        usage = data.get("usageMetadata", {}) or {}
        in_tok = int(usage.get("promptTokenCount", 0))
        out_tok = int(usage.get("candidatesTokenCount", 0))
        return {
            "ok": bool(text), "text": text or None, "model": model,
            "input_tokens": in_tok, "output_tokens": out_tok,
            "cost_usd": _cost(model, in_tok, out_tok),
            "latency_ms": int((time.time() - t0) * 1000),
            "error": None if text else "Empty response from Gemini",
        }
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return _empty_result(model, f"Gemini {e.code}: {body[:200]}")
    except Exception as e:
        return _empty_result(model, f"Gemini error: {e}")


def call_openai(prompt: str, model: str = "gpt-4o-mini", system: str = None,
                json_schema: dict = None, temperature: float = None) -> dict:
    # Single choke point for billing: every paid path goes through here.
    if local_only():
        return _refused(model)
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return _empty_result(model, "OPENAI_API_KEY not set")
    t0 = time.time()
    msgs = ([{"role": "system", "content": system}] if system else []) + \
           [{"role": "user", "content": prompt}]
    payload = {"model": model, "messages": msgs}
    if temperature is not None:
        payload["temperature"] = temperature
    if json_schema:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "verdict", "strict": True, "schema": json_schema},
        }
    try:
        data = _post_json(
            "https://api.openai.com/v1/chat/completions",
            payload,
            headers={"Authorization": f"Bearer {key}"},
        )
        choice = (data.get("choices") or [{}])[0]
        text = choice.get("message", {}).get("content", "")
        usage = data.get("usage", {}) or {}
        in_tok = int(usage.get("prompt_tokens", 0))
        out_tok = int(usage.get("completion_tokens", 0))
        return {
            "ok": bool(text), "text": text or None, "model": model,
            "input_tokens": in_tok, "output_tokens": out_tok,
            "cost_usd": _cost(model, in_tok, out_tok),
            "latency_ms": int((time.time() - t0) * 1000),
            "error": None if text else "Empty response from OpenAI",
        }
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        # Surface billing errors clearly to the UI.
        msg = f"OpenAI {e.code}"
        if e.code == 429 and "quota" in body.lower():
            msg = "OpenAI: billing required (no quota)"
        elif e.code == 401:
            msg = "OpenAI: invalid API key"
        else:
            msg = f"OpenAI {e.code}: {body[:200]}"
        return _empty_result(model, msg)
    except Exception as e:
        return _empty_result(model, f"OpenAI error: {e}")


# Claude 4.6+ models run adaptive thinking, and max_tokens caps thinking AND visible
# text together — the same trap that truncated Gemini output before thinkingBudget=0
# (see the voice-profile fix). 2048 was tight enough to cut mid-post; 8192 leaves room.
ANTHROPIC_MAX_TOKENS = 8192


def call_anthropic(prompt: str, model: str = "claude-haiku-4-5-20251001",
                   system: str = None, json_schema: dict = None,
                   temperature: float = None) -> dict:
    # Single choke point for billing: every paid path goes through here.
    if local_only():
        return _refused(model)
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return _empty_result(model, "ANTHROPIC_API_KEY not set")
    t0 = time.time()
    # The channel template belongs in `system`, not the user turn. Flattened into one
    # user message it ends with a "## Examples" section, and Claude read those examples
    # as the conversation — gen 71 answered "could you resend the actual content?"
    # instead of writing a post, and scored 36 for a plumbing bug.
    payload = {
        "model": model,
        "max_tokens": ANTHROPIC_MAX_TOKENS,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        payload["system"] = system
    if temperature is not None:
        payload["temperature"] = temperature
    if json_schema:
        # Structured outputs. Supported on Haiku 4.5, Sonnet 5, Opus 5 (and Opus 4.5 /
        # 4.1). NOT verified against claude-sonnet-4-6 — if that model 400s on
        # output_config, either move the judge to claude-haiku or drop the schema.
        payload["output_config"] = {
            "format": {"type": "json_schema", "schema": json_schema}
        }
    try:
        data = _post_json(
            "https://api.anthropic.com/v1/messages",
            payload,
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            },
        )
        blocks = data.get("content", []) or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        usage = data.get("usage", {}) or {}
        in_tok = int(usage.get("input_tokens", 0))
        out_tok = int(usage.get("output_tokens", 0))
        return {
            "ok": bool(text), "text": text or None, "model": model,
            "input_tokens": in_tok, "output_tokens": out_tok,
            "cost_usd": _cost(model, in_tok, out_tok),
            "latency_ms": int((time.time() - t0) * 1000),
            "error": None if text else "Empty response from Anthropic",
        }
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        msg = f"Anthropic {e.code}"
        if "credit balance is too low" in body.lower():
            msg = "Anthropic: billing required (no credit)"
        elif e.code == 401:
            msg = "Anthropic: invalid API key"
        else:
            msg = f"Anthropic {e.code}: {body[:200]}"
        return _empty_result(model, msg)
    except Exception as e:
        return _empty_result(model, f"Anthropic error: {e}")


def _no_think_models() -> set:
    """Local model tags to run with thinking off (LOCAL_NO_THINK_MODELS, comma list)."""
    return {m.strip() for m in os.getenv("LOCAL_NO_THINK_MODELS", "").split(",") if m.strip()}


def _ollama_root(base: str) -> str:
    """Ollama's native API root, given the OpenAI-compatible base URL."""
    b = base.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def _evict_others(base: str, keep: str) -> None:
    """Unload every resident local model except `keep`.

    The gate above fixed CONTENTION; it did not fix RESIDENCY. Ollama holds a
    model's weights for 5 minutes after the call that loaded them, so a
    generate -> judge handoff leaves gemma3:4b (4.1GB) and llama3.2:3b (2.2GB)
    resident at the same time on an 8GB machine — measured: six generations and
    six judgings interleaved inside 90 seconds, well inside one keep_alive
    window. Ollama then saw available="1.2 GiB", logged `offloaded 0/35 layers
    to GPU`, and ran the generator on CPU at 0.28 tok/s, which cannot finish a
    post inside the 120s timeout below. CLAUDE.md already says two models cannot
    co-reside; until now nothing enforced it.

    Ollama-specific and best-effort by design. call_local is documented to work
    against LM Studio / llama.cpp / vLLM too, so every failure here is swallowed:
    a server with no /api/ps just keeps its own residency policy, unchanged.
    """
    root = _ollama_root(base)
    try:
        with urllib.request.urlopen(root + "/api/ps", timeout=5) as r:
            loaded = json.loads(r.read().decode()).get("models") or []
    except Exception:
        return
    for m in loaded:
        name = m.get("name") or m.get("model")
        if not name or name == keep:
            continue
        try:
            # keep_alive 0 with no prompt is Ollama's unload; it returns
            # done_reason "unload" without running the model.
            _post_json(root + "/api/generate", {"model": name, "keep_alive": 0},
                       headers={}, timeout=20)
        except Exception:
            pass


def call_local(prompt: str, model: str = None, json_mode: bool = False,
               system: str = None, json_schema: dict = None,
               temperature: float = None, max_tokens: int = None) -> dict:
    """Call a locally-run LLM via an OpenAI-compatible endpoint.

    Works with Ollama, LM Studio, llama.cpp server, vLLM, etc. — anything that
    serves POST /chat/completions in the OpenAI shape. Configured by env:
        LOCAL_LLM_BASE_URL  e.g. http://localhost:11434/v1  (Ollama)
                            or   http://localhost:1234/v1   (LM Studio)
        LOCAL_LLM_MODEL     e.g. llama3.1:8b, qwen2.5:7b
        LOCAL_LLM_API_KEY   optional; most local servers ignore it
    Cost is 0 — it runs on your machine.
    """
    base = os.getenv("LOCAL_LLM_BASE_URL")
    model = model or os.getenv("LOCAL_LLM_MODEL")
    if not base:
        return _empty_result(model or "local", "LOCAL_LLM_BASE_URL not set")
    if not model:
        return _empty_result("local", "LOCAL_LLM_MODEL not set")
    key = os.getenv("LOCAL_LLM_API_KEY", "not-needed")
    t0 = time.time()
    msgs = ([{"role": "system", "content": system}] if system else []) + \
           [{"role": "user", "content": prompt}]
    payload = {"model": model, "messages": msgs}
    # Sampling is left to the server's default unless a caller asks, EXCEPT that a
    # caller comparing two prompts has to pin it: at the default temperature the
    # difference between two runs is mostly sampling noise, so a regression gate
    # would be measuring the sampler rather than the change it is meant to catch.
    if temperature is not None:
        payload["temperature"] = temperature
    # A small model can fall into a repetition loop and generate until the
    # context fills — measured on x: 300 tokens of one sentence repeated, then
    # a 300s timeout. A ceiling turns that hang into a fast, visible failure.
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if model in _no_think_models():
        # Ollama's documented off switch on the OpenAI-compatible endpoint. Opt-in
        # per model: a reasoning model otherwise spends minutes on hidden tokens
        # (qwen3:4b took 357s for one post).
        payload["reasoning_effort"] = "none"
    if json_schema:
        # Schema beats bare json_object: it constrains the SHAPE, not just the syntax.
        # A small model can emit perfectly valid JSON with none of the keys we read.
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "verdict", "strict": True, "schema": json_schema},
        }
    elif json_mode:
        # Small local models routinely emit malformed JSON (mismatched braces,
        # out-of-range values) when merely *asked* for it in the prompt. Constraining
        # the decoder is what actually guarantees a parseable object — measured:
        # llama3.2:3b went from unparseable to valid on the first try.
        payload["response_format"] = {"type": "json_object"}
    try:
        with _LOCAL_CALL_GATE:
            _evict_others(base, model)
            data = _post_json(
                base.rstrip("/") + "/chat/completions",
                payload,
                headers={"Authorization": f"Bearer {key}"},
                # 120s measured too tight, then 240s still not always enough:
                # _LOCAL_CALL_GATE is a single global semaphore, so a UI that
                # fires all six channels in parallel queues every call behind
                # it, and on an 8GB machine under that load (measured: ~78MB
                # free, model fully evicted between calls by the 30s
                # OLLAMA_KEEP_ALIVE) a call queued last can still run long once
                # it finally starts. 300s is not a promise of speed, only room
                # for the tail of a six-way batch — a batch that still
                # occasionally loses its last call is a hardware/concurrency
                # ceiling this number alone cannot fully absorb; see the fix
                # commit for what would (staggering or serializing the
                # frontend's requests instead of firing all six at once).
                timeout=300,
            )
        choice = (data.get("choices") or [{}])[0]
        text = choice.get("message", {}).get("content", "")
        usage = data.get("usage", {}) or {}
        return {
            "ok": bool(text), "text": text or None, "model": model,
            "input_tokens": int(usage.get("prompt_tokens", 0)),
            "output_tokens": int(usage.get("completion_tokens", 0)),
            "cost_usd": 0.0,  # local = free
            "latency_ms": int((time.time() - t0) * 1000),
            "error": None if text else "Empty response from local LLM",
        }
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return _empty_result(model, f"Local LLM {e.code}: {body[:200]}")
    except urllib.error.URLError as e:
        return _empty_result(model, f"Local LLM unreachable at {base} ({e.reason}) — is the server running?")
    except Exception as e:
        return _empty_result(model, f"Local LLM error: {e}")


# Models the /api/compare endpoint fans out to. Order matters: it's the display order.
COMPARE_MODELS = [
    ("gemini",            "gemini-2.5-flash",          call_gemini),
    ("openai",            "gpt-4o-mini",               call_openai),
    ("anthropic-haiku",   "claude-haiku-4-5-20251001", call_anthropic),
    ("anthropic-sonnet",  "claude-sonnet-4-6",         call_anthropic),
]

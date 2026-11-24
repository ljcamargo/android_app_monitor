#!/usr/bin/env python3
"""
llm.py — shared LLM plumbing: provider selection, timeouts, retries and pacing.

Supported backends
------------------
1. **Gemini** (default when only `GEMINI_API_KEY` is set)
2. **DeepSeek** (`DEEPSEEK_API_KEY`, models: `deepseek-flash`, `deepseek-v4-pro`)
3. **Any OpenAI-compatible endpoint** — OpenAI, OpenRouter, Groq, Mistral,
   Together, LM Studio, llama.cpp server, Ollama's `/v1`, vLLM, … set
   `LLM_BASE_URL` (+ `LLM_API_KEY` if the endpoint needs one)
4. **A local CLI** (`LOCAL_LLM_COMMAND`, e.g. `ollama run llama3`) — the original
   behaviour, still supported.

Selection order (first match wins, `LLM_PROVIDER` overrides everything):

    LLM_PROVIDER -> DEEPSEEK_API_KEY -> GEMINI_API_KEY -> LLM_BASE_URL -> LOCAL_LLM_COMMAND

Environment variables
---------------------
  LLM_PROVIDER         gemini | deepseek | openai | local   (optional, forces one)
  LLM_MODEL            model name for the chosen provider
  LLM_BASE_URL         base URL for an OpenAI-compatible endpoint (…/v1)
  LLM_API_KEY          key for a generic OpenAI-compatible endpoint
  GEMINI_API_KEY       Google AI Studio key
  GEMINI_MODEL         Gemini model (default: gemini-3.1-flash-lite)
  DEEPSEEK_API_KEY     DeepSeek key
  DEEPSEEK_MODEL       DeepSeek model (default: deepseek-flash = V4.1 Flash)
  LLM_TIMEOUT          per-request timeout in seconds (default 120)
  LLM_MAX_RETRIES      retries on transient errors (default 3)
  LLM_RETRY_DELAY      base backoff in seconds, doubled per retry (default 5)
  LLM_CALL_DELAY       pause between consecutive calls in seconds (default 2)
  LLM_MAX_OUTPUT_TOKENS  max tokens for OpenAI-compatible calls (default 8192)
  LOCAL_LLM_COMMAND    command for a local model, e.g. "ollama run llama3"
"""

import json
import os
import time
import subprocess
import urllib.error
import urllib.request

try:  # load .env here too, so `python3 -c "import llm; print(llm.describe())"` works
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional for library use
    pass

# Per-provider defaults. Keep `DEFAULT_MODEL` for backwards compatibility.
PROVIDER_DEFAULT_MODELS = {
    "gemini": "gemini-3.1-flash-lite",
    "deepseek": "deepseek-flash",
    "openai": "",
    "local": "",
}
PROVIDER_DEFAULT_BASE_URLS = {
    "deepseek": "https://api.deepseek.com",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
}
DEFAULT_MODEL = PROVIDER_DEFAULT_MODELS["gemini"]

# Errors worth retrying (rate limits and transport hiccups, not bad requests).
RETRYABLE_HINTS = ("429", "rate", "quota", "timeout", "temporarily", "unavailable",
                   "deadline", "500", "502", "503", "504", "connection", "reset",
                   "overloaded", "capacity")

# Reasoning models sometimes spend the whole token budget "thinking" and return the
# monologue instead of the answer. We detect that and ask again with a bigger budget.
REASONING_LEAK_HINTS = ("we need", "need identify", "let me ", "the user says",
                        "unsupported number", "rewrite:", "my draft", "the draft")


def looks_like_answer(text):
    """True if the reply looks like the report we asked for, not the reasoning."""
    if not text or "## " not in text[:6000]:
        return False
    head = text[:6000].lower()
    return sum(head.count(hint) for hint in REASONING_LEAK_HINTS) <= 2


# ---------------------------------------------------------------------------
# Small env helpers
# ---------------------------------------------------------------------------
def _env_int(name, default):
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def timeout():
    return _env_int("LLM_TIMEOUT", 120)


def call_delay():
    return _env_float("LLM_CALL_DELAY", 2.0)


def _retryable(exc):
    text = str(exc).lower()
    return any(hint in text for hint in RETRYABLE_HINTS)


def _with_retries(label, fn):
    """Run `fn` with bounded retries and exponential backoff."""
    max_retries = _env_int("LLM_MAX_RETRIES", 3)
    base_delay = _env_float("LLM_RETRY_DELAY", 5.0)
    last_error = None
    for attempt in range(1, max_retries + 2):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - vendor exceptions vary
            last_error = exc
            if attempt > max_retries or not _retryable(exc):
                break
            wait = base_delay * (2 ** (attempt - 1))
            print(f"    {label} call failed ({str(exc)[:120]}); retrying in {wait:.0f}s "
                  f"[{attempt}/{max_retries}]")
            time.sleep(wait)
    raise RuntimeError(f"{label} call failed after {max_retries + 1} attempt(s): {last_error}")


# ---------------------------------------------------------------------------
# Provider resolution
# ---------------------------------------------------------------------------
def resolve_provider():
    """Pick the backend to use. Returns a lowercase provider name."""
    explicit = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    if explicit:
        return explicit
    if os.getenv("DEEPSEEK_API_KEY"):
        return "deepseek"
    if os.getenv("GEMINI_API_KEY"):
        return "gemini"
    if os.getenv("LLM_BASE_URL"):
        return "openai"
    if os.getenv("LOCAL_LLM_COMMAND"):
        return "local"
    raise ValueError(
        "No LLM configured. Set one of:\n"
        "  GEMINI_API_KEY=…                     (Gemini)\n"
        "  DEEPSEEK_API_KEY=…                   (DeepSeek)\n"
        "  LLM_BASE_URL=… + LLM_MODEL=… + LLM_API_KEY=…   (any OpenAI-compatible endpoint)\n"
        "  LOCAL_LLM_COMMAND=\"ollama run llama3\"  (local CLI)\n"
        "Optionally force one with LLM_PROVIDER."
    )


def default_model(provider=None):
    """Model name to use, honouring the env overrides for the chosen provider."""
    provider = (provider or resolve_provider()).lower()
    if provider == "gemini":
        return os.getenv("GEMINI_MODEL") or os.getenv("LLM_MODEL") or PROVIDER_DEFAULT_MODELS["gemini"]
    if provider == "deepseek":
        return os.getenv("DEEPSEEK_MODEL") or os.getenv("LLM_MODEL") or PROVIDER_DEFAULT_MODELS["deepseek"]
    return os.getenv("LLM_MODEL") or PROVIDER_DEFAULT_MODELS.get(provider, "")


def base_url_for(provider):
    provider = provider.lower()
    return (os.getenv("LLM_BASE_URL")
            or PROVIDER_DEFAULT_BASE_URLS.get(provider)
            or "")


def api_key_for(provider):
    provider = provider.lower()
    if provider == "gemini":
        return os.getenv("GEMINI_API_KEY")
    if provider == "deepseek":
        return os.getenv("DEEPSEEK_API_KEY")
    return os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")


def describe(provider=None, model=None):
    """One-line 'provider / model' description for log output."""
    if provider:
        provider = provider.lower()
        return f"{provider} / {model or default_model(provider) or '(model not set)'}"
    try:
        provider = resolve_provider()
    except ValueError:
        return "no LLM configured"
    return f"{provider} / {model or default_model(provider) or '(model not set)'}"


# ---------------------------------------------------------------------------
# Gemini (native SDK)
# ---------------------------------------------------------------------------
def call_gemini(prompt, model=None):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY not found in environment")
    import google.generativeai as genai

    genai.configure(api_key=api_key)
    model_name = model or default_model("gemini")

    def _call():
        client = genai.GenerativeModel(model_name)
        response = client.generate_content(prompt, request_options={"timeout": timeout()})
        return response.text

    return _with_retries("Gemini", _call)


# ---------------------------------------------------------------------------
# OpenAI-compatible endpoints (DeepSeek, OpenAI, OpenRouter, Groq, Ollama /v1 …)
# ---------------------------------------------------------------------------
def _post_json(url, payload, headers, request_timeout):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=request_timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"connection to {url} failed: {exc.reason}") from exc


def call_openai_compatible(prompt, model=None, provider=None):
    """POST to `{base_url}/chat/completions` — the de-facto standard shape."""
    provider = (provider or resolve_provider()).lower()
    base_url = base_url_for(provider).rstrip("/")
    if not base_url:
        raise ValueError(
            f"No base URL for provider '{provider}'. Set LLM_BASE_URL "
            "(e.g. https://api.deepseek.com or http://localhost:11434/v1)."
        )
    api_key = api_key_for(provider)
    if not api_key and provider not in ("ollama", "lmstudio", "local"):
        raise ValueError(
            f"No API key for provider '{provider}'. Set "
            f"{'DEEPSEEK_API_KEY' if provider == 'deepseek' else 'LLM_API_KEY'}."
        )
    model_name = model or default_model(provider)
    if not model_name:
        raise ValueError(f"No model name for provider '{provider}'. Set LLM_MODEL.")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    effort = os.getenv("LLM_REASONING_EFFORT") or os.getenv("DEEPSEEK_REASONING_EFFORT")
    system_prompt = ("You are a precise mobile-product analyst. Follow the requested output "
                     "structure exactly and never invent numbers. "
                     "Return ONLY the final Markdown report: no reasoning, no commentary, "
                     "no preamble, no restating of the instructions.")
    max_tokens = _env_int("LLM_MAX_OUTPUT_TOKENS", 16384)
    url = f"{base_url}/chat/completions"

    def _build_payload(tokens):
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "temperature": _env_float("LLM_TEMPERATURE", 0.3),
            "max_tokens": tokens,
            "stream": False,
        }
        if effort:
            payload["reasoning_effort"] = effort
        return payload

    def _call():
        payload = _build_payload(max_tokens)
        for attempt in (1, 2):
            try:
                response = _post_json(url, payload, headers, timeout())
            except RuntimeError as exc:
                # A provider that does not know reasoning_effort returns 400: drop it.
                if effort and "reasoning_effort" in str(exc).lower():
                    payload.pop("reasoning_effort", None)
                    response = _post_json(url, payload, headers, timeout())
                else:
                    raise
            choices = response.get("choices") or []
            if not choices:
                raise RuntimeError(f"no choices from {provider}: {str(response)[:300]}")
            choice = choices[0]
            message = choice.get("message") or {}
            content = message.get("content") or ""
            if not content.strip():
                # Some reasoning models expose the monologue under another key.
                content = message.get("reasoning_content") or choice.get("text") or ""
            truncated = (choice.get("finish_reason") == "length")
            if attempt == 1 and (truncated or not looks_like_answer(content)):
                # Burn the budget on a single retry with double room and no effort hint.
                print(f"    {provider}: response looked like reasoning/truncated "
                      f"({choice.get('finish_reason')}); retrying with a larger budget")
                payload = _build_payload(max_tokens * 2)
                payload.pop("reasoning_effort", None)
                continue
            if not content.strip():
                raise RuntimeError(f"empty response from {provider}: {str(response)[:300]}")
            return content
        raise RuntimeError(f"{provider} returned no usable report after 2 attempts")

    return _with_retries(provider.capitalize(), _call)


# ---------------------------------------------------------------------------
# Local CLI
# ---------------------------------------------------------------------------
def call_local_llm(prompt, command=None):
    """Run a local LLM command, feeding the prompt on stdin."""
    local_command = command or os.getenv("LOCAL_LLM_COMMAND")
    if not local_command:
        raise ValueError("LOCAL_LLM_COMMAND not found in environment")
    process = subprocess.Popen(
        local_command.split(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    try:
        stdout, stderr = process.communicate(input=prompt, timeout=timeout() * 5)
    except subprocess.TimeoutExpired:
        process.kill()
        raise RuntimeError(f"Local LLM timed out after {timeout() * 5}s")
    if process.returncode != 0:
        raise RuntimeError(f"Local LLM failed ({process.returncode}): {stderr}")
    return stdout


# ---------------------------------------------------------------------------
# Single entry point
# ---------------------------------------------------------------------------
def call(prompt, use_local=False, model=None, provider=None):
    """Call the configured backend, returning the response text."""
    if use_local:
        return call_local_llm(prompt)
    provider = (provider or resolve_provider()).lower()
    if provider == "gemini":
        return call_gemini(prompt, model)
    if provider == "local":
        return call_local_llm(prompt)
    return call_openai_compatible(prompt, model, provider)


def list_models(provider=None):
    """Ask the provider which models exist (useful when a model name is wrong)."""
    provider = (provider or resolve_provider()).lower()
    if provider == "gemini":
        import google.generativeai as genai
        genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
        return [m.name for m in genai.list_models()
                if "generateContent" in getattr(m, "supported_generation_methods", [])]
    base_url = base_url_for(provider).rstrip("/")
    api_key = api_key_for(provider)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    request = urllib.request.Request(f"{base_url}/models", headers=headers)
    with urllib.request.urlopen(request, timeout=timeout()) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return [m.get("id") for m in payload.get("data", [])]

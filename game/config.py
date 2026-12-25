"""Runtime configuration for the LLM provider, read from the environment / .env.

Everything an end user needs to bring their own key, provider, or models lives
here. Copy `.env.example` to `.env` and edit it, or use the in-game first-run
setup which writes `.env` for you; no source changes required.
"""

import os
from pathlib import Path
from dotenv import load_dotenv, set_key
from openai import OpenAI

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
_PLACEHOLDER_KEYS = {"", "your-api-key-here", "your-key-here", "sk-..."}

# Module globals, (re)populated by _read_env(). Other modules should read these
# off the `config` module (e.g. config.MODEL_NARRATIVE) so reload() takes effect.
API_KEY = None
BASE_URL = None
MODEL_NARRATIVE = "gpt-6-luna"
MODEL_SUMMARY = "gpt-6-luna"
WORLD_REVIEWS = True
REASONING_EFFORT = "low"
UI_THEME = "dark"
# Player-arranged sidebar card order (comma list of card ids); "" = the default.
UI_SIDEBAR_ORDER = ""
# Repaint cap for the Textual front-end (Textual's own default is 60). We default to
# 120 so the HP drain / combat telegraph / typewriter render smoothly on a 120Hz panel
# + fast terminal; idle cost is unchanged (Textual only repaints dirty regions). Set
# UI_MAX_FPS=60 (or lower) for slow terminals / SSH, or 0 to fall back to Textual's 60.
UI_MAX_FPS = 120
# Typewriter pace for all prose, in characters per second. 0 = instant. Also
# switchable in-game from Settings → Text speed.
UI_TYPEWRITER_CPS = 80
REQUEST_TIMEOUT_SECONDS = 60.0
TURN_WAIT_SECONDS = 90.0


def _read_env():
    global WORLD_REVIEWS
    global API_KEY, BASE_URL, MODEL_NARRATIVE, MODEL_SUMMARY, REASONING_EFFORT, UI_THEME
    global UI_MAX_FPS, UI_TYPEWRITER_CPS, UI_SIDEBAR_ORDER
    API_KEY = None
    for name in ("LLM_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(name, "").strip()
        if value not in _PLACEHOLDER_KEYS:
            API_KEY = value
            break
    BASE_URL = os.getenv("LLM_BASE_URL") or None
    MODEL_NARRATIVE = os.getenv("MODEL_NARRATIVE", "gpt-6-luna")
    MODEL_SUMMARY = os.getenv("MODEL_SUMMARY", "gpt-6-luna")
    WORLD_REVIEWS = os.getenv("WORLD_REVIEWS", "1").strip().lower() in {"1", "true", "yes", "on"}
    REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low")
    UI_THEME = os.getenv("UI_THEME", "dark")
    UI_SIDEBAR_ORDER = os.getenv("UI_SIDEBAR_ORDER", "")
    try:
        UI_MAX_FPS = int(os.getenv("UI_MAX_FPS", "120") or 120)
    except ValueError:
        UI_MAX_FPS = 120
    try:
        UI_TYPEWRITER_CPS = max(0, int(os.getenv("UI_TYPEWRITER_CPS", "80") or 80))
    except ValueError:
        UI_TYPEWRITER_CPS = 80


# Load .env here so config is correct no matter which entry point imports it.
load_dotenv(ENV_PATH)
_read_env()


def reload():
    """Re-read .env (used after first-run setup writes it)."""
    load_dotenv(ENV_PATH, override=True)
    _read_env()


def needs_setup() -> bool:
    """True when there's no usable API key yet (fresh checkout / placeholder)."""
    return not API_KEY or API_KEY.strip() in _PLACEHOLDER_KEYS


def reasoning_kwargs(effort: str | None = None) -> dict:
    """The `reasoning_effort` kwarg for a model call, spread in by the caller with
    `**`, or an empty {} when it must not be sent at all. An EMPTY
    LLM_REASONING_EFFORT is the "this provider doesn't do reasoning" signal
    (Gemini / Ollama / older OpenAI-compatible endpoints — their presets set it to
    ""), so only that gates the param out. Pass `effort` to request a level for ONE
    call - e.g. "none" (reasoning off) on pure summarization, where reasoning tokens
    would only add cost, latency, and (on a tight max_completion_tokens budget) risk
    eating the output. GPT-6 Luna levels: none / low / medium / high / xhigh / max.
    This is reasoning DEPTH only - it never touches the priority/low-latency service
    tier (that ~2x's cost and stays off; it would belong on the narrative call, if
    anywhere, not on background work)."""
    if not REASONING_EFFORT:
        return {}
    return {"reasoning_effort": (effort or REASONING_EFFORT).strip().lower()}


def make_client(api_key: str | None = None, base_url: str | None = None) -> OpenAI:
    """An OpenAI-SDK client pointed at the configured provider. Optional
    overrides let a caller build a client before .env is reloaded."""
    kwargs = {"api_key": api_key or API_KEY, "timeout": REQUEST_TIMEOUT_SECONDS, "max_retries": 0}
    bu = base_url if base_url is not None else BASE_URL
    if bu:
        kwargs["base_url"] = bu
    return OpenAI(**kwargs)


def supports_cache_marks() -> bool:
    """Only OpenAI's own endpoint is known to accept prompt cache marks."""
    return not BASE_URL


# Provider presets for first-run setup. Each fills in the OpenAI-compatible
# endpoint and sensible default model names; the key is asked separately.
PROVIDER_PRESETS = {
    "openai": {
        "label": "OpenAI",
        "LLM_BASE_URL": "",
        "MODEL_NARRATIVE": "gpt-6-luna",
        "MODEL_SUMMARY": "gpt-6-luna",
        "LLM_REASONING_EFFORT": "low",
    },
    "gemini": {
        "label": "Google Gemini",
        "LLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "MODEL_NARRATIVE": "gemini-2.0-flash",
        "MODEL_SUMMARY": "gemini-2.0-flash",
        "LLM_REASONING_EFFORT": "",
    },
    "openrouter": {
        "label": "OpenRouter",
        "LLM_BASE_URL": "https://openrouter.ai/api/v1",
        "MODEL_NARRATIVE": "openai/gpt-4o-mini",
        "MODEL_SUMMARY": "openai/gpt-4o-mini",
        "LLM_REASONING_EFFORT": "",
    },
    "ollama": {
        "label": "Local (Ollama)",
        "LLM_BASE_URL": "http://localhost:11434/v1",
        "MODEL_NARRATIVE": "llama3.1",
        "MODEL_SUMMARY": "llama3.1",
        "LLM_REASONING_EFFORT": "",
    },
}


def write_env(updates: dict):
    """Update the project .env using dotenv's quoting and file replacement."""
    fd = os.open(ENV_PATH, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    if os.name != "nt":
        os.chmod(ENV_PATH, 0o600)
    for name, value in updates.items():
        set_key(str(ENV_PATH), name, str(value), quote_mode="always")
    if os.name != "nt":
        os.chmod(ENV_PATH, 0o600)

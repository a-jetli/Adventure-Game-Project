import os
from pathlib import Path

from dotenv import load_dotenv, set_key
from openai import OpenAI

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
PLACEHOLDER_KEYS = {"", "your-api-key-here"}
REQUEST_TIMEOUT_SECONDS = 60.0
TURN_WAIT_SECONDS = 90.0
PRESET_FIELDS = ("label", "LLM_BASE_URL", "MODEL", "LLM_REASONING_EFFORT")
PROVIDER_PRESETS = {key: dict(zip(PRESET_FIELDS, values)) for key, values in {
    "openai": ("OpenAI", "", "gpt-6-luna", "low"),
    "gemini": ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "gemini-2.0-flash", ""),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "openai/gpt-4o-mini", ""),
    "ollama": ("Local (Ollama)", "http://localhost:11434/v1", "llama3.1", ""),
}.items()}


def _read_env():
    global API_KEY, BASE_URL, MODEL_NARRATIVE, MODEL_SUMMARY, REASONING_EFFORT, WORLD_REVIEWS
    keys = (os.getenv(name, "").strip() for name in ("LLM_API_KEY", "OPENAI_API_KEY"))
    API_KEY = next((key for key in keys if key not in PLACEHOLDER_KEYS), None)
    BASE_URL = os.getenv("LLM_BASE_URL") or None
    MODEL_NARRATIVE = os.getenv("MODEL_NARRATIVE", "gpt-6-luna")
    MODEL_SUMMARY = os.getenv("MODEL_SUMMARY", "gpt-6-luna")
    REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low").strip().lower()
    WORLD_REVIEWS = os.getenv("WORLD_REVIEWS", "1").strip() != "0"


load_dotenv(ENV_PATH)
_read_env()


def reload():
    load_dotenv(ENV_PATH, override=True)
    _read_env()


def data_dir() -> Path:
    return Path(os.getenv("GAME_DATA_DIR", "data"))


def prompt(name: str) -> str:
    return (ENV_PATH.parent / "prompts" / name).read_text(encoding="utf-8")


def needs_setup() -> bool:
    return API_KEY is None


def reasoning_kwargs(effort: str | None = None) -> dict:
    return {"reasoning_effort": effort or REASONING_EFFORT} if REASONING_EFFORT else {}


def make_client() -> OpenAI:
    return OpenAI(api_key=API_KEY, base_url=BASE_URL, timeout=REQUEST_TIMEOUT_SECONDS, max_retries=0)


def supports_cache_marks() -> bool:
    return BASE_URL is None


def write_env(updates: dict):
    os.close(os.open(ENV_PATH, os.O_WRONLY | os.O_CREAT, 0o600))
    for name, value in updates.items():
        set_key(str(ENV_PATH), name, str(value), quote_mode="always")
    os.chmod(ENV_PATH, 0o600)

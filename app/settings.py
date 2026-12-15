"""Environment settings and YAML config loading.

config.yaml and products.yaml are read on demand and cached; reload() clears the
cache so live edits take effect without a restart.
"""
import os
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

def _db_url(url: str) -> str:
    """Hosts hand out postgres:// URLs; SQLAlchemy needs the psycopg driver named."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = _db_url(os.getenv("DATABASE_URL") or f"sqlite:///{ROOT / 'sales_agent.db'}")
# Model provider keys. Which one each job uses is set in config.yaml -> llm.providers / primary / fallback.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
TEST_INBOX = os.getenv("TEST_INBOX", "")
SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "1") != "0"
APP_ROLE = os.getenv("APP_ROLE", "api")                      # scripts/start.sh: api (default) or dashboard


def _public_base_url() -> str:
    """The API's public URL, for payment links and the dashboard's link to the chat UI. Explicit PUBLIC_BASE_URL,
    else what the host injects for this service (Render: RENDER_EXTERNAL_URL; Railway: RAILWAY_PUBLIC_DOMAIN,
    only on the api service, since the dashboard's own domain is not the API's), else local."""
    explicit = os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    railway = os.getenv("RAILWAY_PUBLIC_DOMAIN", "") if APP_ROLE != "dashboard" else ""
    return (explicit or (f"https://{railway}" if railway else "") or "http://localhost:8000").rstrip("/")


PUBLIC_BASE_URL = _public_base_url()
# The dashboard's public URL, linked from the chat UI's About panel (optional).
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").rstrip("/")
# Shown in About: the source repository and the commit a deployment runs (Railway/Render inject the commit).
REPO_URL = os.getenv("REPO_URL", "https://github.com/shrisu-ray-college/ai-sales-agent").rstrip("/")
GIT_COMMIT = os.getenv("GIT_COMMIT") or os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("RENDER_GIT_COMMIT") or ""
# When set, every page except /health and /about asks for this password (protects API credits on a public URL).
# Leave it empty for a public demo that anyone can open and evaluate.
DEMO_PASSWORD = os.getenv("DEMO_PASSWORD", "")
SEED_IF_EMPTY = os.getenv("SEED_IF_EMPTY", "0") == "1"
SEED_HISTORY = os.getenv("SEED_HISTORY", "0") == "1"


def api_key(env_name: str) -> str:
    """The key a provider's key_env names: the module constant when there is one (tests patch those), else the environment."""
    return globals().get(env_name) or os.getenv(env_name, "")


CONFIG_PATH = ROOT / "config.yaml"
PRODUCTS_PATH = ROOT / "data" / "products.yaml"
KB_DIR = ROOT / "data" / "kb"


@lru_cache
def config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


@lru_cache
def products_file() -> dict:
    return yaml.safe_load(PRODUCTS_PATH.read_text(encoding="utf-8"))


def reload() -> None:
    config.cache_clear()
    products_file.cache_clear()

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

DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{ROOT / 'sales_agent.db'}")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
TEST_INBOX = os.getenv("TEST_INBOX", "")
SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "1") != "0"
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")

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

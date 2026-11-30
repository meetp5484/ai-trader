import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def load_config(path: str | Path | None = None) -> dict:
    """Load config.yaml, the rules file it names (into cfg["rules"]) and the secrets in .env (into environment variables)."""
    load_dotenv(ROOT / ".env")
    with open(path or ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    with open(ROOT / cfg["strategy"].get("rules_file", "rules.yaml"), encoding="utf-8") as f:
        cfg["rules"] = yaml.safe_load(f)
    return cfg


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name) or default
    if required and not value:
        raise RuntimeError(f"{name} is missing. Add it to your .env file (see .env.example).")
    return value

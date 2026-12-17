import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def load_config(path: str | Path | None = None) -> dict:
    """Load config.yaml, the rules file it names (into cfg["rules"]) and the secrets in .env (into environment variables).

    A config file that starts with `base: config.yaml` only needs the settings it changes (e.g. config.cloud.yaml);
    everything else comes from the base file."""
    load_dotenv(ROOT / ".env")
    cfg = _read(Path(path) if path else ROOT / "config.yaml")
    with open(ROOT / cfg["strategy"].get("rules_file", "rules.yaml"), encoding="utf-8") as f:
        cfg["rules"] = yaml.safe_load(f)
    return cfg


def _read(path: Path, seen: tuple = ()) -> dict:
    if not path.is_absolute() and not path.exists():
        path = ROOT / path
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    base = cfg.pop("base", None)
    if not base:
        return cfg
    base_path = path.parent / base
    if base_path.resolve() in seen:
        raise ValueError(f"{path.name}: base: {base} points back to itself")
    return _merge(_read(base_path, seen + (path.resolve(),)), cfg)


def _merge(base: dict, override: dict) -> dict:
    """Settings in `override` replace those in `base`; nested sections are merged key by key."""
    out = dict(base)
    for key, value in override.items():
        out[key] = _merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.getenv(name) or default
    if required and not value:
        raise RuntimeError(f"{name} is missing. Add it to your .env file (see .env.example).")
    return value

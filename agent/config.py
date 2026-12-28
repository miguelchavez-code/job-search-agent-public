"""Loads config.yaml, skills.yaml and environment settings."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(os.environ.get("AGENT_CONFIG_DIR", "/app/config"))
DATA_DIR = Path(os.environ.get("AGENT_DATA_DIR", "/data"))
SECRETS_DIR = Path(os.environ.get("AGENT_SECRETS_DIR", "/secrets"))


@dataclass
class Settings:
    raw: dict[str, Any]
    skills: dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)

    @property
    def db_path(self) -> Path:
        return DATA_DIR / "agent.db"

    @property
    def output_dir(self) -> Path:
        p = DATA_DIR / "output"
        p.mkdir(parents=True, exist_ok=True)
        return p


def load(config_dir: Path | None = None) -> Settings:
    cdir = config_dir or CONFIG_DIR
    raw = yaml.safe_load((cdir / "config.yaml").read_text(encoding="utf-8"))
    skills = yaml.safe_load((cdir / "skills.yaml").read_text(encoding="utf-8"))
    master = os.environ.get("MASTER_RESUME_PATH")
    if master:
        raw["profile"]["master_resume"] = master
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Settings changed on the review page (data/settings.yaml) apply to the next run.
    from . import user_settings
    user_settings.apply(raw, skills)
    # Companies paused on the review page are kept in the catalog (companies_all) but not searched.
    raw["companies_all"] = list(raw.get("companies") or [])
    paused = paused_companies()
    raw["companies"] = [c for c in raw["companies_all"] if c.get("name") not in paused]
    return Settings(raw=raw, skills=skills)


def paused_companies() -> set[str]:
    """Names of companies paused on the review page."""
    from . import user_settings
    return {str(n) for n in ((user_settings.read().get("companies") or {}).get("paused") or [])}


def save_paused(names: list[str], known: set[str]) -> list[str]:
    """Saves the paused list; names not in the catalog are ignored. Applies to the next run."""
    from . import user_settings
    clean = sorted({str(n) for n in names if str(n) in known})
    before = paused_companies()
    on, off = sorted(before - set(clean)), sorted(set(clean) - before)
    summary = "; ".join(x for x in (f"paused {', '.join(off)}" if off else "", f"turned on {', '.join(on)}" if on else "") if x)
    user_settings.save("companies", {"companies": {"paused": clean}}, f"Companies: {summary or 'no change'}")
    return clean


EDITABLE_FILTERS = {"min_base_pay": int, "max_age_days": int, "max_travel_percent": int, "draft_min_score": int,
                    "serpapi_paused": lambda v: str(v).lower() in ("1", "true", "yes", "on")}
SCORING_SETTINGS = {"draft_min_score"}
FILTER_LABELS = {"min_base_pay": "minimum base pay", "max_age_days": "max posting age", "max_travel_percent": "max travel",
                 "draft_min_score": "pre-draft score", "serpapi_paused": "SerpApi paused"}


def save_overrides(values: dict) -> dict:
    """Saves filters and switches changed on the review page. Applies to the next run."""
    from . import user_settings
    clean = {k: EDITABLE_FILTERS[k](v) for k, v in values.items() if k in EDITABLE_FILTERS and str(v).strip()}
    patch: dict = {}
    for k, v in clean.items():
        area = "scoring" if k in SCORING_SETTINGS else "discovery" if k == "serpapi_paused" else "validation"
        patch.setdefault(area, {})[k] = v
    if patch:
        cur = user_settings.read()
        changed = [f"{FILTER_LABELS[k]} {v}" for k, v in clean.items()
                   if (cur.get("scoring" if k in SCORING_SETTINGS else "discovery" if k == "serpapi_paused" else "validation")
                       or {}).get(k) != v]
        user_settings.save("filters", patch, "Filters: " + (", ".join(changed) or "saved"))
    return clean

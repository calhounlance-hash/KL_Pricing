"""Property and model configuration.

Every pricing parameter lives in a TOML file under ``config/`` so that the
owner's base parameters can be dropped in without touching code. Values not
set in a property file fall back to ``config/defaults.toml``.
"""
from __future__ import annotations

import copy
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
DATA_DIR = REPO_ROOT / "data"


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


@dataclass
class FloorPlan:
    name: str
    bedrooms: float
    bathrooms: float
    sqft: float
    loft: bool = False
    garage: bool = False
    # Optional per-plan override of positioning.target_premium_pct
    target_premium_pct: float | None = None
    # Optional per-plan override of [subject_features].garage_cars (e.g. a 1-car plan at a 2-car site)
    garage_cars: int | None = None


@dataclass
class Config:
    key: str
    raw: dict[str, Any]
    floorplans: dict[str, FloorPlan] = field(default_factory=dict)

    # convenience accessors -------------------------------------------------
    def section(self, name: str) -> dict[str, Any]:
        return self.raw.get(name, {})

    @property
    def prop(self) -> dict[str, Any]:
        return self.raw["property"]

    @property
    def entrata_property_id(self) -> int:
        return int(self.prop["entrata_property_id"])


def load_config(key: str, config_dir: Path | None = None) -> Config:
    config_dir = config_dir or CONFIG_DIR
    with open(config_dir / "defaults.toml", "rb") as f:
        defaults = tomllib.load(f)
    with open(config_dir / f"{key}.toml", "rb") as f:
        prop = tomllib.load(f)
    raw = _deep_merge(defaults, prop)
    plans = {
        name: FloorPlan(name=name, **vals)
        for name, vals in raw.get("floorplans", {}).items()
    }
    return Config(key=key, raw=raw, floorplans=plans)

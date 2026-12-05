"""Anlage und Szenario laden: anlage.yaml (Standard) + Szenario-Datei (Abweichungen)."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
SIM_DIR = PACKAGE_DIR.parent
SZENARIO_DIR = SIM_DIR / "szenarien"


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def default_plant() -> dict[str, Any]:
    return yaml.safe_load((PACKAGE_DIR / "anlage.yaml").read_text())


@dataclass
class Scenario:
    name: str
    start: datetime
    tage: float
    anlage: dict[str, Any]
    steuerung: str = "ki"
    beschreibung: str = ""
    ereignisse: list[dict[str, Any]] = field(default_factory=list)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.anlage.get("zeitzone", "Europe/Berlin"))


def load_scenario(name_or_path: str | Path | None = None, **overrides: Any) -> Scenario:
    """Szenario per Name (sim/szenarien/<name>.yaml) oder Pfad laden."""
    raw: dict[str, Any] = {}
    if name_or_path:
        p = Path(name_or_path)
        if not p.exists():
            p = SZENARIO_DIR / f"{name_or_path}.yaml"
        if not p.exists():
            known = ", ".join(sorted(x.stem for x in SZENARIO_DIR.glob("*.yaml")))
            raise FileNotFoundError(f"Szenario {name_or_path!r} nicht gefunden (vorhanden: {known})")
        raw = yaml.safe_load(p.read_text()) or {}
    raw = deep_merge(raw, {k: v for k, v in overrides.items() if v is not None})
    plant = deep_merge(default_plant(), raw.get("anlage") or {})
    tz = ZoneInfo(plant.get("zeitzone", "Europe/Berlin"))
    start = raw.get("start", "2026-01-12T00:00")
    start_dt = start if isinstance(start, datetime) else datetime.fromisoformat(str(start))
    start_dt = start_dt.replace(tzinfo=tz) if start_dt.tzinfo is None else start_dt.astimezone(tz)
    steuerung = raw.get("steuerung", "ki")
    if steuerung not in ("ki", "fallback"):
        raise ValueError("steuerung muss 'ki' oder 'fallback' sein")
    return Scenario(
        name=str(raw.get("name") or (Path(name_or_path).stem if name_or_path else "standard")),
        start=start_dt,
        tage=float(raw.get("tage", 2)),
        anlage=plant,
        steuerung=steuerung,
        beschreibung=str(raw.get("beschreibung", "")),
        ereignisse=list(raw.get("ereignisse") or []),
    )

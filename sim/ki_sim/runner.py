"""Stapelläufe ohne Oberfläche: ein Szenario rechnen, KI gegen Fallback vergleichen."""
from __future__ import annotations

import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from .config import load_scenario
from .sim import Simulation

LOWER_IS_BETTER = ["kosten_eur", "gesamt_eur", "strom_kwh", "netz_kwh", "strom_heizung_eur", "wp_starts",
                   "heizstab_kwh", "komfort_raum_kh", "ueberheizung_kh", "komfort_ww_min", "kalte_duschen"]
HIGHER_IS_BETTER = ["scop", "pv_eigen_kwh", "holz_kwh"]
LABELS = {
    "gesamt_eur": "Kosten gesamt (Strom + Holz)", "kosten_eur": "Stromrechnung (Bezug - Einspeisung)",
    "strom_heizung_eur": "davon Heizung/WW (anteilig)", "strom_kwh": "Strom WP + Heizstab", "netz_kwh": "Netzbezug",
    "scop": "Jahresarbeitszahl (SCOP)", "wp_starts": "WP-Starts", "heizstab_kwh": "Heizstab",
    "holz_kwh": "Holzwärme", "pv_eigen_kwh": "PV-Eigenverbrauch", "komfort_raum_kh": "Raum zu kalt (Kh)",
    "ueberheizung_kh": "Raum zu warm (Kh)", "komfort_ww_min": "Warmwasser zu kalt (min)",
    "kalte_duschen": "Kalte Duschen", "legionellen_huebe": "Legionellen-Hübe", "puffer_max_c": "Puffer max. °C",
}


def run(scenario: str, controller: str | None = None, out_dir: Path | None = None, quiet: bool = False,
        **overrides: Any) -> dict[str, Any]:
    sc = load_scenario(scenario, **overrides)
    sim = Simulation(sc, controller)
    t0 = time.time()

    def progress(s: Simulation) -> None:
        if not quiet:
            k = s.kpi()
            print(f"  [{s.controller}] {s.now:%a %d.%m. %H:%M}  Strom {k['strom_kwh']:.0f} kWh, "
                  f"{k['kosten_eur']:.2f} €, Starts {k['wp_starts']}", flush=True)

    sim.run(progress=progress)
    kpi = sim.kpi()
    kpi["rechenzeit_s"] = round(time.time() - t0, 1)
    if out_dir:
        d = Path(out_dir) / sim.controller
        d.mkdir(parents=True, exist_ok=True)
        with (d / "telemetry.jsonl").open("w") as f:
            for rec in sim.history:
                f.write(json.dumps(rec) + "\n")
        (d / "kpi.json").write_text(json.dumps(kpi, indent=2, ensure_ascii=False))
        (d / "protokoll.json").write_text(json.dumps(sim.log, indent=1, ensure_ascii=False))
        if sim.server and sim.server.last_plan:
            (d / "letzter_plan.json").write_text(json.dumps(sim.server.last_plan, indent=1, ensure_ascii=False))
    return kpi


def _run_job(args: tuple[str, str, str | None, dict[str, Any]]) -> dict[str, Any]:
    scenario, controller, out, overrides = args
    return run(scenario, controller, Path(out) if out else None, **overrides)


def difference(ki: dict[str, Any], fb: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k in LOWER_IS_BETTER + HIGHER_IS_BETTER + ["legionellen_huebe", "puffer_max_c"]:
        a, b = ki.get(k), fb.get(k)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            out[k] = {"ki": a, "fallback": b, "diff": round(a - b, 2),
                      "prozent": round(100 * (a - b) / b, 1) if b else None,
                      "besser": ("ki" if a < b else "fallback" if b < a else "gleich") if k in LOWER_IS_BETTER
                      else ("ki" if a > b else "fallback" if b > a else "gleich") if k in HIGHER_IS_BETTER else None}
    return out


def compare(scenario: str, out_dir: Path | None = None, **overrides: Any) -> dict[str, Any]:
    """KI und Regel-Fallback mit identischem Wetter, Bewohnern und Zufall parallel rechnen."""
    out = str(out_dir) if out_dir else None
    with ProcessPoolExecutor(max_workers=2) as ex:
        ki_f = ex.submit(_run_job, (scenario, "ki", out, overrides))
        fb_f = ex.submit(_run_job, (scenario, "fallback", out, overrides))
        ki, fb = ki_f.result(), fb_f.result()
    res = {"szenario": scenario, "ki": ki, "fallback": fb, "differenz": difference(ki, fb)}
    if out_dir:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / "vergleich.json").write_text(json.dumps(res, indent=2, ensure_ascii=False))
        (Path(out_dir) / "vergleich.md").write_text(markdown(res))
    return res


def markdown(res: dict[str, Any]) -> str:
    lines = [f"# Vergleich KI gegen Regel-Fallback: {res['szenario']}", "",
             f"{res['ki'].get('tage')} Tage, gleiches Wetter und gleiche Bewohner.", "",
             "| Kennzahl | KI | Fallback | Differenz |", "| --- | ---: | ---: | ---: |"]
    for k, v in res["differenz"].items():
        mark = " ✓" if v["besser"] == "ki" else " ✗" if v["besser"] == "fallback" else ""
        pct = f" ({v['prozent']:+.1f} %)" if v.get("prozent") is not None else ""
        lines.append(f"| {LABELS.get(k, k)} | {v['ki']} | {v['fallback']} | {v['diff']:+}{pct}{mark} |")
    ki = res["ki"]
    lines += ["", f"KI-Planungen: {ki.get('planungen')}, Rechenzeit je Plan {ki.get('rechenzeit_s_mittel')} s, "
              f"Planfehler {ki.get('planfehler')}, Ofen-Nachrichten {ki.get('ofen_nachrichten')}, "
              f"KI-Anteil {100 * (ki.get('ki_anteil') or 0):.0f} %."]
    return "\n".join(lines) + "\n"

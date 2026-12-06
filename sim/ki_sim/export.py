"""Messdaten aufzeichnen und als ZIP exportieren (für die Auswertung, z. B. mit Claude).

Aufzeichnung (``--daten DIR``): Jeder Lauf bekommt einen Ordner
``DIR/<Startzeit>_<Szenario>_<Regler>/`` mit

* ``verlauf.jsonl``    alle 5 Simulationsminuten ein Datensatz (wie /api/history)
* ``plaene.jsonl.gz``  jeder KI-Plan vollständig (wie heizung/plan)
* ``protokoll.jsonl``  Ereignisse, Warnungen, Fehler
* ``kpi.json``         Kennzahlen, stündlich aktualisiert
* ``meta.json``, ``anlage.yaml``  Szenario, Regler, Start und alle Anlagenparameter

Export (``GET /api/export`` oder ``ki-sim export``) packt das in eine ZIP mit zusätzlich
``verlauf.csv`` und ``LIESMICH.txt``; optional die Rohdaten des KI-Servers
(``state.jsonl``, ``dhw_events.jsonl`` aus dessen data_dir).
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import yaml

LIESMICH = """KI-Heizung Simulator – Datenexport
===================================

verlauf.csv / verlauf.jsonl  Zeitreihe alle 5 Simulationsminuten
  t              Zeit (ISO, Europe/Berlin)
  outdoor        Außentemperatur °C (Wahrheit, nicht die Prognose); solar_wm2 Globalstrahlung
  p1o..p3u       Pufferfühler P1 oben ... P3 unten °C; buffer_top/mid/bottom = p1o/p2m/p3u
  dhw_top/bottom Warmwasserfühler oben/unten °C
  wp_p_el/wp_p_th  Strom/Wärme beider WP kW; cop; wp_mode aus|puffer|warmwasser; wp_units; wp_flow_set (HA-Soll)
  rod_kw Heizstab, wood_p_th Holzkessel, heating_kw Wärme an die Heizkreise, dhw_draw_kw Zapfung (kW)
  pv_kw, house_kw (inkl. WP/Stab), battery_soc %, battery_kw (+laden), grid_kw (+Bezug/-Einspeisung), price_ct
  mode           ki | fallback | beobachten | aus | extern (wer gerade schaltet)
  room_1..3      Raumtemperatur Heizkreis 1..3 °C; flow_1..3 Mischer-Vorlauf (leer = Pumpe aus)
plaene.jsonl     jeder Fahrplan des KI-Servers (Format wie MQTT heizung/plan, mit reasons)
protokoll.jsonl  Ereignisse/Warnungen/Fehler {t, text, level}
kpi.json         Kennzahlen seit Start (Energie, Kosten, SCOP, Starts, Komfort)
zustand.json     letzter vollständiger Schnappschuss (nur Export aus dem laufenden Simulator)
anlage.yaml      alle Anlagenparameter des Laufs; meta.json Szenario, Regler, Zeitraum
server/          Rohdaten des KI-Servers (state.jsonl = jede Minute heizung/state), falls angegeben
"""


class Recorder:
    """Schreibt einen Lauf fortlaufend auf die Platte (überlebt Neustarts der Oberfläche)."""

    def __init__(self, base: Path, sim: Any) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}_{sim.scenario_id}_{sim.controller}"
        self.dir = Path(base) / name
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "anlage.yaml").write_text(yaml.safe_dump(sim.anlage, allow_unicode=True, sort_keys=False))
        (self.dir / "meta.json").write_text(json.dumps(_meta(sim), indent=1, ensure_ascii=False))
        self._hour: int | None = None

    def history(self, rec: dict[str, Any]) -> None:
        _append(self.dir / "verlauf.jsonl", rec)

    def plan(self, plan: dict[str, Any]) -> None:
        with gzip.open(self.dir / "plaene.jsonl.gz", "at", encoding="utf-8") as f:
            f.write(json.dumps(plan, ensure_ascii=False) + "\n")

    def log(self, entry: dict[str, Any]) -> None:
        _append(self.dir / "protokoll.jsonl", entry)

    def tick(self, sim: Any) -> None:
        hour = int(sim.now.timestamp() // 3600)
        if hour != self._hour:
            self._hour = hour
            self.write_kpi(sim)

    def write_kpi(self, sim: Any) -> None:
        (self.dir / "kpi.json").write_text(json.dumps(sim.kpi(), indent=1, ensure_ascii=False))
        meta = _meta(sim)
        (self.dir / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))


def _append(path: Path, obj: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _meta(sim: Any) -> dict[str, Any]:
    return {"szenario": sim.scenario.name, "szenario_id": sim.scenario_id, "regler": sim.controller,
            "start": sim.start.isoformat(), "jetzt": sim.now.isoformat(), "ende": sim.end.isoformat(),
            "exportiert": datetime.now().astimezone().isoformat()}


# ---------------------------------------------------------------------- Export
def _since(t: str | None, cut: datetime | None) -> bool:
    if cut is None or not t:
        return True
    try:
        return datetime.fromisoformat(t) >= cut
    except ValueError:
        return True


def _read_jsonl(path: Path, gz: bool = False) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    opener = gzip.open if gz else open
    out = []
    with opener(path, "rt", encoding="utf-8") as f:  # type: ignore[operator]
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # abgebrochene letzte Zeile nach Stromausfall
    return out


def _csv(rows: list[dict[str, Any]]) -> bytes:
    keys: list[str] = []
    for r in rows:
        for k in r:
            if k not in keys:
                keys.append(k)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=keys, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _jsonl(rows: Iterable[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode("utf-8")


def _server_files(server_dir: Path | None, cut: datetime | None) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    if not server_dir:
        return out
    for name, key in (("state.jsonl", "time"), ("dhw_events.jsonl", "start")):
        rows = [r for r in _read_jsonl(Path(server_dir) / name) if _since(r.get(key), cut)]
        if rows:
            out[f"server/{name}"] = _jsonl(rows)
    return out


def build_zip(history: list[dict[str, Any]], plans: list[dict[str, Any]], log: list[dict[str, Any]],
              kpi: dict[str, Any], meta: dict[str, Any], anlage_yaml: str, cut: datetime | None,
              state: dict[str, Any] | None = None, server_dir: Path | None = None) -> bytes:
    history = [r for r in history if _since(r.get("t"), cut)]
    plans = [p for p in plans if _since(p.get("created"), cut)]
    log = [e for e in log if _since(e.get("t"), cut)]
    meta = {**meta, "zeitraum_ab": cut.isoformat() if cut else None, "datensaetze": len(history),
            "plaene": len(plans)}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("LIESMICH.txt", LIESMICH)
        z.writestr("meta.json", json.dumps(meta, indent=1, ensure_ascii=False))
        z.writestr("anlage.yaml", anlage_yaml)
        z.writestr("kpi.json", json.dumps(kpi, indent=1, ensure_ascii=False))
        z.writestr("verlauf.csv", _csv(history))
        z.writestr("verlauf.jsonl", _jsonl(history))
        z.writestr("plaene.jsonl", _jsonl(plans))
        z.writestr("protokoll.jsonl", _jsonl(log))
        if state is not None:
            z.writestr("zustand.json", json.dumps(state, indent=1, ensure_ascii=False))
        for name, data in _server_files(server_dir, cut).items():
            z.writestr(name, data)
    return buf.getvalue()


def export_sim(sim: Any, hours: float | None = None, server_dir: Path | None = None) -> bytes:
    """Export aus dem laufenden Simulator; mit Aufzeichnung kommt der Verlauf von der Platte (vollständig)."""
    cut = sim.now - timedelta(hours=hours) if hours else None
    rec = getattr(sim, "recorder", None)
    if rec is not None:
        history = _read_jsonl(rec.dir / "verlauf.jsonl")
        plans = _read_jsonl(rec.dir / "plaene.jsonl.gz", gz=True)
        log = _read_jsonl(rec.dir / "protokoll.jsonl")
    else:
        history, plans, log = list(sim.history), list(sim.plans), list(sim.log)
    return build_zip(history, plans, log, sim.kpi(), _meta(sim),
                     yaml.safe_dump(sim.anlage, allow_unicode=True, sort_keys=False), cut, sim.snapshot(), server_dir)


def latest_run(base: Path) -> Path:
    runs = sorted(p for p in Path(base).iterdir() if (p / "meta.json").exists())
    if not runs:
        raise FileNotFoundError(f"Keine Aufzeichnung in {base}")
    return runs[-1]


def export_dir(run_dir: Path, hours: float | None = None, server_dir: Path | None = None) -> bytes:
    """Export einer Aufzeichnung von der Platte, ohne laufenden Simulator."""
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    history = _read_jsonl(run_dir / "verlauf.jsonl")
    cut = None
    if hours and history:
        cut = datetime.fromisoformat(history[-1]["t"]) - timedelta(hours=hours)
    kpi_path = run_dir / "kpi.json"
    kpi = json.loads(kpi_path.read_text()) if kpi_path.exists() else {}
    anlage = (run_dir / "anlage.yaml").read_text() if (run_dir / "anlage.yaml").exists() else ""
    return build_zip(history, _read_jsonl(run_dir / "plaene.jsonl.gz", gz=True),
                     _read_jsonl(run_dir / "protokoll.jsonl"), kpi, meta, anlage, cut, None, server_dir)

"""Kommandozeile: ``ki-sim`` (oder ``python -m ki_sim``).

  ki-sim web [--szenario winterwoche] [--port 8090]      Web-Oberfläche + API, Zeitraffer
  ki-sim lauf winterwoche [--steuerung ki|fallback]      ein Lauf, Kennzahlen + Dateien in runs/
  ki-sim vergleich winterwoche                           KI gegen Regel-Fallback
  ki-sim live mqtt|ha --host 192.168.1.10                Echtzeit mit echtem Server (und HA)
  ki-sim export --daten /var/lib/ki-heizung/sim         letzte Aufzeichnung als ZIP (ohne laufenden Simulator)
  ki-sim szenarien                                       vorhandene Szenarien

Mit ``--daten DIR`` zeichnen web und live alles auf (Verlauf, Pläne, Protokoll, Kennzahlen);
Standard ist die Umgebungsvariable KI_SIM_DATEN. Export im Browser: http://<host>:8090/api/export
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from .config import SIM_DIR, SZENARIO_DIR, load_scenario


def _data_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--daten", default=os.environ.get("KI_SIM_DATEN"),
                   help="Ordner für die Aufzeichnung (Export unter /api/export); Standard $KI_SIM_DATEN")
    p.add_argument("--server-daten", default=os.environ.get("KI_SIM_SERVER_DATEN"),
                   help="data_dir des KI-Servers, dessen state.jsonl mit exportiert wird")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ki-sim", description="Simulator der KI-Heizungsanlage")
    sub = ap.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("web", help="Web-Oberfläche und API starten")
    w.add_argument("--szenario", default="winterwoche")
    w.add_argument("--steuerung", choices=["ki", "fallback"])
    w.add_argument("--host", default="0.0.0.0")
    w.add_argument("--port", type=int, default=8090)
    w.add_argument("--tempo", type=float, default=600, help="Simulationssekunden je Sekunde, 0 = maximal")
    _data_args(w)

    for name, hlp in (("lauf", "ein Szenario rechnen"), ("vergleich", "KI gegen Regel-Fallback")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("szenario")
        if name == "lauf":
            p.add_argument("--steuerung", choices=["ki", "fallback"])
        p.add_argument("--tage", type=float, help="Dauer überschreiben")
        p.add_argument("--aus", type=Path, help="Ausgabeordner (Standard: sim/runs/<szenario>-<zeit>)")

    lv = sub.add_parser("live", help="Echtzeit über MQTT mit echtem KI-Server")
    lv.add_argument("modus", choices=["mqtt", "ha"])
    lv.add_argument("--host", default="localhost")
    lv.add_argument("--port", type=int, default=1883)
    lv.add_argument("--user")
    lv.add_argument("--password")
    lv.add_argument("--prefix", default="heizung")
    lv.add_argument("--szenario", default="winterwoche", help="liefert Anlage und Bewohner; Wetter ist live")
    lv.add_argument("--wetter", default="openmeteo_live", help="openmeteo_live (passt zum Server) oder synthetisch")
    lv.add_argument("--web-port", type=int, default=8090)
    _data_args(lv)

    ex = sub.add_parser("export", help="Aufzeichnung als ZIP exportieren")
    ex.add_argument("--daten", default=os.environ.get("KI_SIM_DATEN"), help="Aufzeichnungsordner (wie bei web/live)")
    ex.add_argument("--lauf", help="bestimmter Lauf-Ordner (Standard: der neueste)")
    ex.add_argument("--stunden", type=float, help="nur die letzten n Stunden")
    ex.add_argument("--server-daten", default=os.environ.get("KI_SIM_SERVER_DATEN"))
    ex.add_argument("--aus", type=Path, help="ZIP-Datei (Standard: ki-sim-export.zip)")

    sub.add_parser("szenarien", help="Szenarien auflisten")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("ki_sim.server").setLevel(logging.ERROR)

    if a.cmd == "szenarien":
        for p in sorted(SZENARIO_DIR.glob("*.yaml")):
            sc = load_scenario(p)
            print(f"{p.stem:20s} {sc.tage:4.0f} Tage ab {sc.start:%d.%m.%Y}  {sc.beschreibung}")
    elif a.cmd == "web":
        from .web import serve

        serve(a.host, a.port, a.szenario, a.steuerung, a.tempo, data_dir=a.daten, server_data_dir=a.server_daten)
    elif a.cmd in ("lauf", "vergleich"):
        from .runner import compare, markdown, run

        out = a.aus or SIM_DIR / "runs" / f"{Path(a.szenario).stem}-{datetime.now():%Y%m%d-%H%M%S}"
        if a.cmd == "lauf":
            kpi = run(a.szenario, a.steuerung, out, tage=a.tage)
            print(json.dumps(kpi, indent=2, ensure_ascii=False))
        else:
            res = compare(a.szenario, out, tage=a.tage)
            print(markdown(res))
        print(f"Ergebnisse: {out}")
    elif a.cmd == "live":
        from .live import live

        live(a.modus, {"host": a.host, "port": a.port, "username": a.user, "password": a.password,
                       "prefix": a.prefix}, a.szenario, a.web_port, a.wetter, a.daten, a.server_daten)
    elif a.cmd == "export":
        from .export import export_dir, latest_run

        if not a.lauf and not a.daten:
            ap.error("--daten oder --lauf angeben")
        run_dir = Path(a.lauf) if a.lauf else latest_run(Path(a.daten))
        out = a.aus or Path("ki-sim-export.zip")
        out.write_bytes(export_dir(run_dir, a.stunden, Path(a.server_daten) if a.server_daten else None))
        print(f"{out} ({out.stat().st_size // 1024} KB) aus {run_dir}")


if __name__ == "__main__":
    main()

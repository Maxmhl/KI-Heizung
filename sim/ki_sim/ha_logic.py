"""Nachbildung des HA-Pakets homeassistant/packages/ki_heizung.yaml in Python.

Gleiche Reihenfolge und gleiche Regeln wie die Automationen: Sicherheit (Notkühlung,
Sensorfehler, Übertemperatur, Heizstab-Schutz, Holz-Sperre, Frostschutz), Legionellen-
Merker, dann jede Minute "Plan oder Fallback ausführen" und die Zustandsmeldung
``heizung/state`` im selben Format wie das Template.

Wo die YAML-Logik eine Eigenheit hat, bildet die Simulation sie bewusst gleich nach
(z. B. prüft der Heizstab-Schutz Puffer oben, obwohl der Stab im WW-Speicher sitzt).
So zeigt der Simulator, wie sich das echte Paket verhält.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .plant import Actuators

BUFFER_IDS = [f"puffer{i}_{p}" for i in (1, 2, 3) for p in ("oben", "mitte", "unten")]


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


@dataclass
class HaLogic:
    cfg: dict[str, Any]  # Abschnitt "ha" der Anlage
    tz: Any
    aktiv: bool = True
    schattenmodus: bool = False
    ich_heize_an: bool = False
    ich_heize_an_seit: datetime | None = None
    legionellen_letzte: datetime | None = None
    wp_laeuft_seit: datetime | None = None
    wp_laeuft: bool = False
    notkuehlung_aktiv: bool = False
    events: list[str] = field(default_factory=list)
    modus: str = "fallback"
    _ww_oben_prev: float | None = None
    ww_angestossen: bool = False  # WP hat im laufenden WW-Block schon geladen (oder will nicht)
    ww_anstoss_seit: datetime | None = None

    # ------------------------------------------------------------------ Sensoren
    def derived(self, s: dict[str, Any]) -> dict[str, Any]:
        tops = [s.get(f"puffer{i}_oben") for i in (1, 2, 3)]
        bots = [s.get(f"puffer{i}_unten") for i in (1, 2, 3)]
        tops_n = [v for v in tops if _is_num(v)]
        bots_n = [v for v in bots if _is_num(v)]
        ta = s.get("aussentemperatur")
        ta_f = ta if _is_num(ta) else 5.0
        ids = BUFFER_IDS + ["warmwasser_oben", "warmwasser_unten", "aussentemperatur"]
        ok = True
        for i in ids:
            v = s.get(i)
            lo = -40 if i == "aussentemperatur" else -10
            if not _is_num(v) or v < lo or v > 110:
                ok = False
        oben = max(tops_n) if tops_n else None
        return {
            "oben": oben,
            "unten": min(bots_n) if bots_n else None,
            "bedarf": round(min(30 + 0.8 * max(20 - ta_f, 0), 55), 1),
            "sensoren_ok": ok,
            "uebertemperatur": (not ok) or (oben or 0) >= self.cfg.get("puffer_max", 85),
            "heizen": ta_f < 16,
        }

    def holz_sperre(self, s9_status: str) -> bool:
        return self.ich_heize_an or s9_status in ("Vorbereitung", "Anheizen", "Heizen")

    # ------------------------------------------------------------------ Ausführung
    def plan_gueltig(self, step: dict[str, Any] | None, now: datetime) -> bool:
        if not step:
            return False
        try:
            vu = datetime.fromisoformat(step["valid_until"])
        except (KeyError, TypeError, ValueError):
            return False
        return (now < vu and step.get("version", 2) == 2 and step.get("wp_enable") in (True, False)
                and step.get("wp_mode") in ("puffer", "warmwasser") and _is_num(step.get("wp_flow_setpoint"))
                and _is_num(step.get("dhw_wp_target")) and step.get("heater_rod") in (True, False))

    def tick(self, now: datetime, s: dict[str, Any], act: Actuators, step: dict[str, Any] | None,
             s9_status: str, wp_laeuft: bool, wp_ww_laedt: bool = False) -> None:
        """Eine Minute HA: alle Automationen in der Reihenfolge des Pakets."""
        c = self.cfg
        if wp_laeuft != self.wp_laeuft or self.wp_laeuft_seit is None:
            self.wp_laeuft = wp_laeuft
            self.wp_laeuft_seit = now
        d = self.derived(s)
        oben = d["oben"] if d["oben"] is not None else 0.0
        holz = self.holz_sperre(s9_status)

        # Holz-Sperre-Ende nach x Stunden
        if self.ich_heize_an and self.ich_heize_an_seit and now - self.ich_heize_an_seit >= timedelta(hours=c.get("holz_sperre_h", 4)):
            self.ich_heize_an = False
        # Notkühlung (Template-Trigger: nur beim Überschreiten)
        over = oben >= c.get("notkuehlung", 88)
        if over and not self.notkuehlung_aktiv:
            act.heizstab = False
            act.wp_freigabe = False
            act.pumpen = [True] * len(act.pumpen)
            act.raum_soll = [26.0] * len(act.raum_soll)  # climate.set_temperature 26 (wird nie zurückgesetzt)
            self.events.append(f"{now:%a %H:%M} Notkühlung: Puffer oben {oben:.1f} °C")
        self.notkuehlung_aktiv = over
        if not d["sensoren_ok"]:
            act.wp_freigabe = False
            act.heizstab = False
        if d["uebertemperatur"]:
            act.wp_freigabe = False
            act.heizstab = False
        # Heizstab-Schutz: prüft Puffer oben (wie im Paket)
        if act.heizstab and (d["oben"] if d["oben"] is not None else 999) >= c.get("heizstab_max", 80):
            act.heizstab = False
        if holz:
            act.wp_freigabe = False
            act.heizstab = False
        # Frostschutz alle 5 min
        if now.minute % 5 == 0:
            rooms = [v for k, v in s.items() if k.startswith("raum_") and _is_num(v)]
            raum_min = min(rooms) if rooms else 99
            unten = d["unten"] if d["unten"] is not None else 99
            if raum_min < c.get("frost_raum", 12) or unten < c.get("frost_puffer", 8):
                act.pumpen = [True] * len(act.pumpen)
                if not d["uebertemperatur"] and not holz:
                    act.wp_freigabe = True
        # Legionellen-Merker
        ww = s.get("warmwasser_oben")
        if _is_num(ww) and ww > 59.9 and (self._ww_oben_prev is None or self._ww_oben_prev <= 59.9):
            self.legionellen_letzte = now
        self._ww_oben_prev = ww if _is_num(ww) else self._ww_oben_prev

        gueltig = self.plan_gueltig(step, now)
        if not self.aktiv:
            self.modus = "aus"
            return
        if self.schattenmodus:
            # Beobachtermodus: KI lernt und plant mit, es steuert aber der Regel-Fallback
            gueltig = False
        self.modus = "beobachten" if self.schattenmodus else "ki" if gueltig else "fallback"
        gesperrt = holz or d["uebertemperatur"] or not d["sensoren_ok"]
        vmax = c.get("wp_vorlauf_max", 55)
        bedarf = d["bedarf"]
        if gueltig:
            assert step is not None
            plan_wp = step["wp_enable"] is True
            plan_ww = step["wp_mode"] == "warmwasser"
            ww_soll = self.ww_soll(step, s, plan_ww and plan_wp and not gesperrt, wp_ww_laedt, now)
            # WW-Block, Speicher schon geladen: die WP soll nicht ungeplant den Puffer heizen
            ww_fertig = plan_ww and self.ww_angestossen and not wp_ww_laedt
            act.wp_freigabe = plan_wp and not gesperrt and not ww_fertig
            soll = self.heiz_soll(step, d, plan_wp and not plan_ww and not gesperrt, wp_laeuft)
            if abs(act.wp_vorlauf_soll - soll) >= 1:
                act.wp_vorlauf_soll = soll
            act.wp_warmwasser = plan_ww
            if abs(act.wp_ww_soll - ww_soll) >= 1:
                act.wp_ww_soll = ww_soll
            # Heizstab nur, solange oben im Speicher das Ziel noch nicht erreicht ist (er sitzt oben)
            ww_oben = s.get("warmwasser_oben")
            ww_ziel = float(step.get("dhw_target", 52)) if _is_num(step.get("dhw_target")) else 52.0
            act.heizstab = (bool(step["heater_rod"]) and not gesperrt and oben < c.get("heizstab_max", 80)
                            and (not _is_num(ww_oben) or ww_oben < ww_ziel))
        else:
            self.ww_angestossen = False
            self.ww_anstoss_seit = None
            if gesperrt:
                wp_soll = False
            elif oben < bedarf:
                wp_soll = True
            elif oben >= bedarf + 8:
                wp_soll = False
            else:
                wp_soll = act.wp_freigabe
            act.wp_freigabe = wp_soll
            if abs(act.wp_vorlauf_soll - min(bedarf + 8, vmax)) >= 1:
                act.wp_vorlauf_soll = min(bedarf + 8, vmax)
            act.heizstab = False
            if not act.wp_warmwasser and d["sensoren_ok"]:
                act.wp_warmwasser = True
        act.pumpen = [bool(d["heizen"])] * len(act.pumpen)

    def heiz_soll(self, step: dict[str, Any], d: dict[str, Any], heiz_block: bool, wp_laeuft: bool) -> float:
        """Heiz-Vorlaufsoll der WP (HR 6402), so dass sie im Plan-Block läuft statt selbst zu takten.

        Die WP startet erst bei Rücklauf (Puffer unten) < Soll - Hysterese und stoppt bei
        Rücklauf >= Soll - Stoppabstand. Steht der Puffer unten schon nahe am Plan-Soll, würde
        sie gar nicht anlaufen oder sich im Block mehrmals selbst ab- und wieder einschalten.
        Darum: zum Anlaufen Soll über unten + Hysterese, im Lauf so weit über unten, dass sie
        etwa die geplante Leistung bringt (Spreizung = Leistung / (kW je K)) und nicht stoppt.
        """
        c = self.cfg
        vmax = c.get("wp_vorlauf_max", 55)
        plan = min(float(step["wp_flow_setpoint"]), vmax)
        unten = d.get("unten")
        if not heiz_block or not _is_num(unten):
            return plan
        if wp_laeuft:
            p_kw = step.get("wp_power_kw") if _is_num(step.get("wp_power_kw")) else 0.0
            abstand = max(c.get("wp_stopp_abstand", 2) + 1, p_kw / c.get("wp_kw_je_k", 3.2))
        else:
            abstand = c.get("wp_hysterese", 5) + 1
        return round(min(vmax, max(plan, unten + abstand)), 1)

    def ww_soll(self, step: dict[str, Any], s: dict[str, Any], ww_block: bool, wp_ww_laedt: bool,
                now: datetime | None = None) -> float:
        """WW-Soll der WP (HR 6403) mit Anstoß über die WW-Hysterese der WP.

        Die WP lädt erst, wenn ihr eigener Fühler unter Soll - Hysterese liegt. Will der Plan
        laden und ist im Speicher wirklich Platz, hebt HA den Soll kurz über oben + Hysterese,
        bis die WP lädt; danach gilt wieder der Plan-Soll, bis zu dem sie dann weiterlädt.
        Je WW-Block nur ein Anstoß, damit die WP nicht taktet. Lädt sie trotz Anstoß nach
        ``ww_anstoss_min`` nicht (ihr Fühler ist warm, z. B. oben heiß und unten kalt nach dem
        Duschen), gilt der Block als erledigt: dann soll sie auch nicht den Puffer heizen.
        """
        c = self.cfg
        target = float(step["dhw_wp_target"])
        if not ww_block:
            self.ww_angestossen = False
            self.ww_anstoss_seit = None
            return target
        if wp_ww_laedt:
            self.ww_angestossen = True
        elif (now is not None and self.ww_anstoss_seit is not None
              and now - self.ww_anstoss_seit >= timedelta(minutes=c.get("ww_anstoss_min", 10))):
            self.ww_angestossen = True
        oben, unten = s.get("warmwasser_oben"), s.get("warmwasser_unten")
        if self.ww_angestossen or not (_is_num(oben) and _is_num(unten)) or (oben + unten) / 2 >= target - 1:
            self.ww_anstoss_seit = None
            return target
        kick = oben + c.get("wp_ww_hysterese", 5) + 1
        if self.ww_anstoss_seit is None and now is not None:
            self.ww_anstoss_seit = now
        return round(min(max(target, kick), max(target, c.get("ww_soll_max", 60))), 1)

    # ------------------------------------------------------------------ heizung/state
    def state_message(self, now: datetime, s: dict[str, Any], act: Actuators, s9_status: str,
                      wp_laeuft: bool, pv_w: float, house_w: float, wp_kw: float, soc: float,
                      pv_forecast: list[dict[str, Any]]) -> dict[str, Any]:
        """Wie das Template in der Automation "Zustand an KI-Server" (gleiche Schlüssel)."""
        d = self.derived(s)
        mins = round((now - self.wp_laeuft_seit).total_seconds() / 60) if self.wp_laeuft_seit else 0
        sperre_bis = (self.ich_heize_an_seit + timedelta(hours=self.cfg.get("holz_sperre_h", 4))).isoformat() \
            if self.ich_heize_an and self.ich_heize_an_seit else None
        return {
            "time": now.isoformat(),
            "outdoor": s.get("aussentemperatur"),
            "puffer": [[s.get(f"puffer{i}_{p}") for p in ("oben", "mitte", "unten")] for i in (1, 2, 3)],
            "ww": [s.get("warmwasser_oben"), s.get("warmwasser_unten")],
            "legionellen_letzte": self.legionellen_letzte.isoformat() if self.legionellen_letzte else "unknown",
            "wp_laeuft": wp_laeuft,
            "wp_modus": "warmwasser" if act.wp_warmwasser else "puffer",
            "wp_laufzeit_min": mins if wp_laeuft else 0,
            "wp_stillstand_min": mins if not wp_laeuft else 0,
            "wp_gesperrt_bis": sperre_bis,
            "holz_sperre": self.holz_sperre(s9_status),
            "holz_brennt": s9_status in ("Anheizen", "Heizen"),
            "uebertemperatur": d["uebertemperatur"],
            "heizstab": act.heizstab,
            "modus": self.modus,
            "sensoren_ok": d["sensoren_ok"],
            "raeume": [[f"sensor.{k}", v] for k, v in s.items() if k.startswith("raum_")],
            "pv_prognose": pv_forecast,
            "pv_leistung_w": round(pv_w, 1),
            "hausverbrauch_w": round(house_w, 1),
            "wp_leistung_kw": round(wp_kw, 3),
            "batterie_soc": round(soc, 1),
        }

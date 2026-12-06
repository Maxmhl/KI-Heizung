"""Haushalt-Agent: ein 5-Personen-Haushalt (2 Erwachsene, 3 Teenager) mit eigenem Kopf.

Ein stochastisches Verhaltensmodell, kein Sprachmodell: Für jeden Tag würfelt der Agent
reproduzierbar (Seed + Datum) einen Tagesablauf je Person und daraus Duschen, Bäder,
Abwesenheiten und Eingriffe ins Haus. KI- und Fallback-Lauf erleben so denselben Haushalt.

Was passieren kann:

* Werktags Schule/Arbeit mit Streuung, Homeoffice, Krankheitstage.
* Teenager gehen Freitag/Samstag abends feiern: lange Dusche vorher, spät zurück, am
  nächsten Morgen ausschlafen und spät duschen.
* Abends und nach dem Sport duschen, Sonntag Badewanne, Gäste, Wochenendausflug der Familie.
* Lüften: morgens Stoßlüften, nach dem Duschen das Badfenster, beim Kochen; ein gekipptes
  Fenster im Obergeschoss, das stundenlang vergessen wird.
* Ein Teenager dreht das Thermostat im Obergeschoss hoch.
* An kalten Wochenendabenden wird spontan der Holzofen angeheizt (ohne Nachricht der KI).

Schnittstelle wie ``Occupants`` (persons_home, active_draws, draws_for_day, extra,
expected_kwh_per_week_slot) plus ``actions(t0, t1)`` für die Eingriffe.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from .occupants import Draw

STANDARD_PERSONEN = [
    {"name": "Papa", "rolle": "erwachsen", "weg": ["06:45", "17:15"], "homeoffice": 0.3, "dusche": "morgens"},
    {"name": "Mama", "rolle": "erwachsen", "weg": ["07:45", "13:30"], "homeoffice": 0.2, "dusche": "abends"},
    {"name": "Lena", "rolle": "teen", "weg": ["07:10", "15:30"]},
    {"name": "Tim", "rolle": "teen", "weg": ["07:10", "13:15"], "sport": [1, 3]},
    {"name": "Mia", "rolle": "teen", "weg": ["07:10", "13:15"]},
]


@dataclass
class Absence:
    start: datetime
    end: datetime
    reason: str


@dataclass
class Action:
    t: datetime
    event: dict[str, Any]  # wie Simulation.event()
    text: str
    needs_home: bool = True  # nur, wenn jemand zu Hause ist


@dataclass
class DayPlan:
    absences: dict[str, list[Absence]] = field(default_factory=dict)
    draws: list[Draw] = field(default_factory=list)
    draw_text: dict[int, str] = field(default_factory=dict)  # id(Draw) -> Beschreibung
    actions: list[Action] = field(default_factory=list)
    guests: list[tuple[datetime, datetime, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _hm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


class HouseholdAgent:
    def __init__(self, cfg: dict[str, Any], tz: ZoneInfo, seed: int = 1, circuits: list[str] | None = None) -> None:
        self.cfg = cfg
        self.tz = tz
        self.seed = seed
        self.persons = cfg.get("personen") or STANDARD_PERSONEN
        self.circuits = circuits or ["hk1", "hk2", "hk3"]
        self._days: dict[date, DayPlan] = {}
        self.extra: list[Draw] = []

    # ------------------------------------------------------------------ Hilfen
    def _p(self, key: str, default: float) -> float:
        return float((self.cfg.get("wahrscheinlichkeiten") or {}).get(key, default))

    def _at(self, d: date, hhmm: str | time, jitter_min: float = 0.0, rng: Any = None) -> datetime:
        t = hhmm if isinstance(hhmm, time) else _hm(hhmm)
        base = datetime.combine(d, t, self.tz)
        if jitter_min and rng is not None:
            base += timedelta(minutes=float(rng.normal(0, jitter_min)))
        return base

    def _shower(self, plan: DayPlan, start: datetime, minutes: float, who: str, why: str, l_min: float = 8.0) -> None:
        dr = Draw(start, max(3.0, minutes), l_min, 40.0, "dusche")
        plan.draws.append(dr)
        plan.draw_text[id(dr)] = f"{who} duscht {dr.minutes:.0f} min ({why})"

    # ------------------------------------------------------------------ Tagesplan
    def plan(self, d: date) -> DayPlan:
        if d in self._days:
            return self._days[d]
        rng = np.random.default_rng([self.seed, 7, d.toordinal()])
        plan = DayPlan()
        wd = d.weekday()
        weekend = wd >= 5
        yesterday_party = self._party_names(d - timedelta(days=1))
        trip = weekend and self._trip(d)
        if trip:
            leave = self._at(d, "09:00", 30, rng) if wd == 5 or not self._trip(d - timedelta(days=1)) else self._at(d, "00:00")
            back = self._at(d, "18:00", 45, rng) if wd == 6 else datetime.combine(d + timedelta(days=1), time(0), self.tz)
            for p in self.persons:
                plan.absences.setdefault(p["name"], []).append(Absence(leave, back, "Ausflug"))
            if wd == 5 or not self._trip(d - timedelta(days=1)):
                plan.notes.append("Familienausflug übers Wochenende")
        for p in self.persons:
            name, role = p["name"], p.get("rolle", "erwachsen")
            teen = role == "teen"
            sick = rng.random() < self._p("krank", 0.03)
            if sick:
                plan.notes.append(f"{name} ist krank und bleibt zu Hause")
            # Schule / Arbeit
            if not weekend and not sick and p.get("weg"):
                home_office = (not teen) and rng.random() < float(p.get("homeoffice", 0.0))
                if not home_office:
                    s = self._at(d, p["weg"][0], 8, rng)
                    e = self._at(d, p["weg"][1], 25, rng)
                    plan.absences.setdefault(name, []).append(Absence(s, e, "Schule" if teen else "Arbeit"))
                    if teen and rng.random() < 0.5:  # nachmittags noch weg (Freunde, Verein)
                        a = e + timedelta(minutes=float(rng.uniform(30, 90)))
                        plan.absences[name].append(Absence(a, a + timedelta(hours=float(rng.uniform(1.5, 4))), "unterwegs"))
            if trip:
                continue
            # Duschen
            if teen:
                party = name in self._party_names(d)
                if not weekend and not sick and rng.random() < self._p("teen_morgens", 0.45):
                    self._shower(plan, self._at(d, "06:40", 10, rng), float(rng.uniform(4, 8)), name, "schnell vor der Schule")
                if party:
                    t = self._at(d, "19:15", 35, rng)
                    self._shower(plan, t, float(rng.uniform(12, 22)), name, "vor der Party", 9.0)
                    back = datetime.combine(d + timedelta(days=1), time(1, 0), self.tz) + timedelta(minutes=float(rng.uniform(0, 150)))
                    plan.absences.setdefault(name, []).append(Absence(t + timedelta(minutes=50), back, "feiern"))
                    plan.notes.append(f"{name} geht feiern (zurück ca. {back:%H:%M})")
                elif name in yesterday_party:
                    if rng.random() < 0.7:
                        self._shower(plan, self._at(d, "11:45", 50, rng), float(rng.uniform(10, 20)), name, "nach dem Ausschlafen")
                else:
                    if p.get("sport") and wd in p["sport"]:
                        self._shower(plan, self._at(d, "18:45", 20, rng), float(rng.uniform(8, 14)), name, "nach dem Sport")
                    elif rng.random() < self._p("teen_abends", 0.3) * (1.7 if wd in (4, 5) else 1.0):
                        self._shower(plan, self._at(d, "21:15", 40, rng), float(rng.uniform(8, 18)), name, "abends")
            else:
                when = p.get("dusche", "morgens")
                if when == "morgens" and rng.random() < 0.85:
                    t = self._at(d, "08:30" if weekend else "06:15", 20 if weekend else 8, rng)
                    self._shower(plan, t, float(rng.uniform(6, 10)), name, "morgens")
                elif when == "abends" and rng.random() < 0.7:
                    self._shower(plan, self._at(d, "21:45", 25, rng), float(rng.uniform(6, 11)), name, "abends")
        if trip:
            return self._store(d, plan)
        home_any = 1
        # Kleinzapfungen (Küche, Händewaschen)
        for _ in range(int(rng.integers(8, 15))):
            hour = float(rng.choice([7, 7, 8, 12, 13, 13, 17, 18, 18, 19, 20, 21]) + rng.uniform(0, 1))
            plan.draws.append(Draw(datetime.combine(d, time(0), self.tz) + timedelta(hours=hour),
                                   float(rng.uniform(0.5, 2.0)), 5.0, 45.0, "klein"))
        # Badewanne
        if (wd == 6 and rng.random() < self._p("wanne_sonntag", 0.4)) or rng.random() < 0.04:
            t = self._at(d, "19:30", 40, rng)
            dr = Draw(t, float(rng.uniform(10, 14)), 12.0, 41.0, "wanne")
            plan.draws.append(dr)
            plan.draw_text[id(dr)] = "Jemand lässt sich ein Vollbad ein"
        # Gäste
        if weekend and rng.random() < self._p("gaeste", 0.15):
            g0 = self._at(d, "15:00", 60, rng)
            n = int(rng.integers(2, 5))
            plan.guests.append((g0, g0 + timedelta(hours=float(rng.uniform(4, 8))), n))
            plan.notes.append(f"{n} Gäste ab {g0:%H:%M}")
            if rng.random() < 0.3:  # Übernachtungsgast duscht am nächsten Morgen
                nxt = d + timedelta(days=1)
                self.extra.append(Draw(self._at(nxt, "09:30", 30, rng), float(rng.uniform(6, 12)), 8.0, 40.0, "dusche"))
        # Lüften
        for i, c in enumerate(self.circuits):
            if rng.random() < self._p("stosslueften", 0.55):
                t = self._at(d, "09:30" if weekend else "06:55", 30 if weekend else 10, rng)
                m = float(rng.uniform(5, 15))
                plan.actions.append(Action(t, {"type": "fenster_offen", "circuit": i, "dauer_min": m, "ua_kw_k": 0.25},
                                           f"Stoßlüften in {c} ({m:.0f} min)"))
        for dr in list(plan.draws):
            if dr.kind == "dusche" and rng.random() < self._p("bad_lueften", 0.4):
                m = float(rng.uniform(10, 30))
                plan.actions.append(Action(dr.end + timedelta(minutes=2),
                                           {"type": "fenster_offen", "circuit": 1, "dauer_min": m, "ua_kw_k": 0.08},
                                           f"Badfenster nach dem Duschen auf ({m:.0f} min)"))
        if rng.random() < self._p("kochen_lueften", 0.3):
            plan.actions.append(Action(self._at(d, "18:45", 20, rng),
                                       {"type": "fenster_offen", "circuit": 0, "dauer_min": float(rng.uniform(10, 25)),
                                        "ua_kw_k": 0.15}, "Küchenfenster beim Kochen auf"))
        if rng.random() < self._p("kippfenster_vergessen", 0.1):
            h = float(rng.uniform(2, 9))
            plan.actions.append(Action(self._at(d, "16:00", 120, rng),
                                       {"type": "fenster_offen", "circuit": 1, "dauer_min": h * 60, "ua_kw_k": 0.07},
                                       f"Kippfenster im Teenagerzimmer vergessen ({h:.1f} h)", needs_home=False))
        if rng.random() < self._p("thermostat_hoch", 0.1):
            h = float(rng.uniform(2, 6))
            soll = float(rng.choice([23.0, 24.0, 25.0]))
            plan.actions.append(Action(self._at(d, "17:00", 90, rng),
                                       {"type": "thermostat", "circuit": 1, "soll": soll, "dauer_min": h * 60},
                                       f"Thermostat im Obergeschoss auf {soll:.0f} °C gedreht ({h:.1f} h)"))
        if weekend and rng.random() < self._p("holz_spontan", 0.25) and home_any:
            plan.actions.append(Action(self._at(d, "17:30", 40, rng), {"type": "holz_anheizen", "nur_wenn_kalt": 3.0},
                                       "Gemütlicher Abend: Holzofen spontan angeheizt"))
        return self._store(d, plan)

    def _store(self, d: date, plan: DayPlan) -> DayPlan:
        plan.draws.sort(key=lambda x: x.start)
        plan.actions.sort(key=lambda a: a.t)
        self._days[d] = plan
        return plan

    def _trip(self, d: date) -> bool:
        if d.weekday() < 5:
            return False
        sat = d - timedelta(days=d.weekday() - 5)
        return np.random.default_rng([self.seed, 11, sat.toordinal()]).random() < self._p("ausflug", 0.08)

    def _party_names(self, d: date) -> set[str]:
        if d.weekday() not in (4, 5) or self._trip(d):
            return set()
        out = set()
        for i, p in enumerate(self.persons):
            if p.get("rolle") == "teen":
                r = np.random.default_rng([self.seed, 13, d.toordinal(), i]).random()
                if r < self._p("party", 0.6):
                    out.add(p["name"])
        return out

    # ------------------------------------------------------------------ Abfragen
    def _plans_around(self, t: datetime) -> list[DayPlan]:
        d = t.astimezone(self.tz).date()
        return [self.plan(d - timedelta(days=1)), self.plan(d)]

    def status(self, t: datetime) -> list[dict[str, Any]]:
        out = []
        for p in self.persons:
            where = None
            for plan in self._plans_around(t):
                for a in plan.absences.get(p["name"], []):
                    if a.start <= t < a.end:
                        where = a.reason
            out.append({"name": p["name"], "role": p.get("rolle", "erwachsen"), "home": where is None,
                        "activity": where or "zu Hause"})
        return out

    def persons_home(self, t: datetime) -> int:
        n = sum(1 for s in self.status(t) if s["home"])
        for plan in self._plans_around(t):
            n += sum(g for a, b, g in plan.guests if a <= t < b)
        return n

    def draws_for_day(self, d: date) -> list[Draw]:
        return self.plan(d).draws

    def active_draws(self, t: datetime) -> list[Draw]:
        res = [x for plan in self._plans_around(t) for x in plan.draws if x.start <= t < x.end]
        res.extend(x for x in self.extra if x.start <= t < x.end)
        return res

    def actions(self, t0: datetime, t1: datetime) -> list[Action]:
        return [a for plan in self._plans_around(t0) for a in plan.actions if t0 <= a.t < t1]

    def starting(self, t0: datetime, t1: datetime) -> list[str]:
        """Beschreibungen der Ereignisse, die in [t0, t1) beginnen (fürs Protokoll)."""
        out = []
        for plan in self._plans_around(t0):
            for dr in plan.draws:
                if t0 <= dr.start < t1 and id(dr) in plan.draw_text:
                    out.append(plan.draw_text[id(dr)])
            trip_logged = False
            for name, abs_ in plan.absences.items():
                for a in abs_:
                    if not t0 <= a.start < t1:
                        continue
                    if a.reason == "feiern":
                        out.append(f"{name} geht feiern, zurück {a.end.astimezone(self.tz):%a %H:%M}")
                    elif a.reason == "Ausflug" and not trip_logged and a.start.astimezone(self.tz).time() != time(0):
                        out.append("Die ganze Familie macht einen Wochenendausflug")
                        trip_logged = True
            for a, b, g in plan.guests:
                if t0 <= a < t1:
                    out.append(f"{g} Gäste kommen (bis {b:%H:%M})")
        return out

    def expected_kwh_per_week_slot(self, start: datetime, weeks: int = 4, t_cold: float = 12.0) -> list[tuple[datetime, float]]:
        events = []
        for k in range(weeks * 7, 0, -1):
            d = (start - timedelta(days=k)).astimezone(self.tz).date()
            for x in self.draws_for_day(d):
                if x.kind != "klein":
                    events.append((x.start, x.l_min * x.minutes * (x.t_use - t_cold) * 4.186 / 3600))
        return events

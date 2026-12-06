"""Bewohner: Anwesenheit, Duschen, Kleinzapfungen, Badewanne – reproduzierbar je Tag (Seed)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np


@dataclass
class Draw:
    start: datetime
    minutes: float
    l_min: float  # gemischtes Wasser an der Zapfstelle
    t_use: float  # gewünschte Temperatur
    kind: str  # dusche | klein | wanne

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes)


def _hm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


class Occupants:
    def __init__(self, cfg: dict[str, Any], tz: ZoneInfo, seed: int = 1) -> None:
        self.cfg = cfg
        self.tz = tz
        self.seed = seed
        self._days: dict[date, list[Draw]] = {}
        self.extra: list[Draw] = []  # manuell ausgelöste Zapfungen (Dashboard/Ereignisse)

    def persons_home(self, t: datetime) -> int:
        local = t.astimezone(self.tz)
        n = 0
        for p in self.cfg["personen"]:
            away = p.get("weg_werktags")
            if away and local.weekday() < 5 and _hm(away[0]) <= local.time() < _hm(away[1]):
                continue
            n += 1
        return n

    def draws_for_day(self, d: date) -> list[Draw]:
        if d in self._days:
            return self._days[d]
        c = self.cfg
        rng = np.random.default_rng([self.seed, d.toordinal()])
        weekend = d.weekday() >= 5
        out: list[Draw] = []
        spread = float(c.get("streuung_min", 20))
        lo, hi = c.get("dusche_min", [6, 11])
        for p in c["personen"]:
            when = p.get("dusche_we" if weekend else "dusche")
            if not when or rng.random() > float(c.get("dusche_wahrscheinlichkeit", 0.85)):
                continue
            base = datetime.combine(d, _hm(when), self.tz)
            start = base + timedelta(minutes=float(rng.normal(0, spread / 2)))
            out.append(Draw(start, float(rng.uniform(lo, hi)), float(c.get("dusche_l_min", 8)),
                            float(c.get("dusche_temp", 40)), "dusche"))
        for _ in range(int(c.get("kleinzapfungen_je_tag", 8))):
            hour = float(rng.choice([7, 8, 12, 13, 18, 19, 20, 21])) + rng.uniform(0, 1)
            start = datetime.combine(d, time(0), self.tz) + timedelta(hours=hour)
            out.append(Draw(start, float(rng.uniform(1, 2)), 5.0, 45.0, "klein"))
        if c.get("wanne_wochentag") is not None and d.weekday() == int(c["wanne_wochentag"]):
            start = datetime.combine(d, time(19, 0), self.tz)
            l_total = float(c.get("wanne_l", 140))
            out.append(Draw(start, l_total / 12.0, 12.0, 41.0, "wanne"))
        out.sort(key=lambda x: x.start)
        self._days[d] = out
        return out

    def active_draws(self, t: datetime) -> list[Draw]:
        local = t.astimezone(self.tz)
        res = []
        for d in (local.date() - timedelta(days=1), local.date()):
            res.extend(x for x in self.draws_for_day(d) if x.start <= t < x.end)
        res.extend(x for x in self.extra if x.start <= t < x.end)
        return res

    def expected_kwh_per_week_slot(self, start: datetime, weeks: int = 4, t_cold: float = 12.0) -> list[tuple[datetime, float]]:
        """Zapfungen der Vorwochen als (Zeit, kWh) – zum Vorlernen des Duschprofils."""
        events = []
        for k in range(weeks * 7, 0, -1):
            d = (start - timedelta(days=k)).astimezone(self.tz).date()
            for x in self.draws_for_day(d):
                kwh = x.l_min * x.minutes * (x.t_use - t_cold) * 4.186 / 3600
                if x.kind != "klein":
                    events.append((x.start, kwh))
        return events

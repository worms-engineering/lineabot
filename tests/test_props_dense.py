"""NBA props dense pre-tip window: extra 20s ticks only 15-35 min before a
tip-off, zero schedule requests, respecting the quota reserve."""
import asyncio
import time

from _util import DB, TG, check, report
import monitor as mon


class Spy:
    use_mock = False
    quota_exhausted = False
    ip_blocked = False
    api_key = "k"
    requests_remaining = 900

    def __init__(self, tips):
        self._schedule = {"basketball_nba": (time.monotonic(), tips)}
        self._last_fetch = {}
        self.sports = []

    async def get_pinnacle_matches(self, sport, ws, we, wl):
        self.sports.append(sport)
        self._last_fetch[sport] = time.monotonic()
        return []

    async def close(self):
        pass


def make(tips):
    spy = Spy(tips)
    m = mon.TennisMonitor(DB())
    m.telegram = TG()
    m.clients = {k: spy for k in ("oddspapi", "theoddsapi", "prediction", "propline", "propline_odds")}
    m.props_nba_enabled = True
    m.tracking_enabled = True
    return m, spy


async def main():
    now = time.time()
    m, spy = make([now + 24 * 60])
    check(m.props_dense_due(now), "tip in 24 min: dense tick due")
    m2, _ = make([now + 50 * 60])
    check(not m2.props_dense_due(now), "tip in 50 min: no dense tick")
    m3, _ = make([now + 10 * 60])
    check(not m3.props_dense_due(now), "tip in 10 min: no dense tick")
    m4, _ = make([now - 5 * 60])
    check(not m4.props_dense_due(now), "game already started: no dense tick")

    ran = await m.scan_props_dense()
    check(ran and "props_nba" in spy.sports, "dense tick scans NBA props")
    check(set(spy.sports) == {"props_nba"}, "dense tick scans ONLY NBA props")
    check(not m.props_dense_due(now), "just fetched: next dense tick waits")
    spy._last_fetch["props_nba"] -= mon.PROPS_DENSE_SECONDS
    check(m.props_dense_due(now), "after the dense step: due again")

    spy.requests_remaining = mon.PROPS_DENSE_RESERVE - 1
    check(not m.props_dense_due(now), "quota below the reserve: no dense tick")
    spy.requests_remaining = 900
    m.props_nba_enabled = False
    check(not m.props_dense_due(now), "NBA props off: no dense tick")
    m.props_nba_enabled = True
    m.tracking_enabled = False
    check(not m.props_dense_due(now), "tracking off: no dense tick")
    m.tracking_enabled = True
    spy._schedule = {}
    check(not m.props_dense_due(now), "no cached schedule: no dense tick (no request spent)")
    report()


asyncio.run(main())

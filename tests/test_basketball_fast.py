"""Basketball game lines on the fast (60s) loop while PropLine serves them,
throttled back to every 3 minutes when the odds key runs low; on OddsPapi
they stay on the main scan."""
import asyncio
import copy
import json
import os
import time

from _util import DB, FIXTURES, TG, Resp, check, iso, report
import monitor as mon
import propline_odds_client as poc


class Spy:
    use_mock = False
    requests_remaining = None
    quota_exhausted = False
    ip_blocked = False
    api_key = "k"

    def __init__(self):
        self.sports = []

    async def get_pinnacle_matches(self, sport, ws, we, wl):
        self.sports.append(sport)
        return []

    async def close(self):
        pass


async def scanned(source):
    spy = Spy()
    m = mon.TennisMonitor(DB())
    m.telegram = TG()
    m.game_line_source = source
    m.fast_loop_sports = mon.FAST_LOOP_SPORTS
    m.clients = {k: spy for k in ("oddspapi", "theoddsapi", "prediction", "propline", "propline_odds")}
    for f in ("outright", "whale", "f1", "mlb", "nba_props", "tennis", "football", "hockey", "volley", "nfl", "darts",
              "props_nba", "props_seriea", "props_epl", "props_ucl", "props_uel", "props_uecl", "props_unl"):
        setattr(m, f + "_enabled", False)
    m.basketball_enabled = True
    await m.scan_once(update_state=False)                      # main scan
    main = list(spy.sports)
    spy.sports.clear()
    await m.scan_once(sports=mon.FAST_LOOP_SPORTS, update_state=False)  # fast loop
    return main, list(spy.sports)


async def main():
    main_pl, fast_pl = await scanned("propline")
    check(main_pl == [] and fast_pl == ["basketball"], "PropLine: basketball on the fast loop, not the main scan")
    main_op, fast_op = await scanned("oddspapi")
    check(main_op == ["basketball"] and fast_op == [], "OddsPapi: basketball stays on the main scan")

    # quota guard inside the PropLine client
    now = int(time.time())
    ev = copy.deepcopy(json.load(open(os.path.join(FIXTURES, "propline_game_lines.json"), encoding="utf-8"))["hockey_nhl"])
    ev[0]["commence_time"] = iso(now + 1800)
    calls = []

    async def get(url, params=None, headers=None):
        calls.append(url)
        return Resp(ev if "basketball_nba" in url else [])

    c = poc.PropLineOddsClient(api_key="K")
    c._client.get = get
    c.requests_remaining = 900
    await c.get_pinnacle_matches("basketball", now, now + 3600)
    n1 = len(calls)
    await c.get_pinnacle_matches("basketball", now, now + 3600)
    check(n1 >= 1 and len(calls) > n1, "plenty of quota: polled every cycle")
    c.requests_remaining = 200
    n2 = len(calls)
    out = await c.get_pinnacle_matches("basketball", now, now + 3600)
    check(out is None and len(calls) == n2, "quota below the reserve: skipped (snapshot kept), no request")
    c._last_sport_poll["basketball"] -= poc.SLOW_INTERVAL
    out = await c.get_pinnacle_matches("basketball", now, now + 3600)
    check(out is not None and len(calls) > n2, "...and polled again after 3 minutes")
    c.requests_remaining = 200
    c._last_sport_poll.clear()
    out = await c.get_pinnacle_matches("hockey", now, now + 3600)
    out2 = await c.get_pinnacle_matches("hockey", now, now + 3600)
    check(out is not None and out2 is not None, "other sports are never throttled by this guard")


asyncio.run(main())
report()

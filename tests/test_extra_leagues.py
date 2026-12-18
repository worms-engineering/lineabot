"""Optional football leagues on PropLine (2. Bundesliga, Belgium, Scotland,
Greece, Switzerland, Segunda, Coupe de France): off by default, fetched only
when enabled, persisted, validated, and mapped for settlement."""
import asyncio
import copy
import json
import os
import time

from _util import DB, FIXTURES, Resp, check, iso, report
import monitor as mon
import propline_odds_client as poc
import server
import settlement as stl

FIX = json.load(open(os.path.join(FIXTURES, "propline_game_lines.json"), encoding="utf-8"))

check(set(poc.EXTRA_FOOTBALL) == {"de2", "be", "sco", "gr", "ch", "es2", "frcup"}, "7 optional leagues")
base = {k for k, _ in poc.GAME_KEYS["football"]}
check(not base & {k for k, _ in poc.EXTRA_FOOTBALL.values()}, "optional leagues not in the base list")
for i, (key, label) in poc.EXTRA_FOOTBALL.items():
    check(stl.Settler.sport_key_for({"sport": "football", "tournament": label}) == key,
          f"{label} settles from {key}")
check(stl.Settler.sport_key_for({"sport": "football", "tournament": "Bundesliga"}) == "soccer_bundesliga",
      "top Bundesliga still maps to itself")


async def main():
    now = int(time.time())
    ev = copy.deepcopy(FIX["soccer_serie_a"][:1])
    ev[0]["commence_time"] = iso(now + 1800)
    urls = []

    async def get(url, params=None, headers=None):
        urls.append(url)
        return Resp(ev if "bundesliga2" in url else [])

    c = poc.PropLineOddsClient(api_key="K")
    c._client.get = get
    out = await c.get_pinnacle_matches("football", now, now + 3600)
    check(not any("bundesliga2" in u for u in urls) and out == [], "off by default: league never fetched")
    urls.clear()
    c2 = poc.PropLineOddsClient(api_key="K")
    c2._client.get = get
    out = await c2.get_pinnacle_matches("football", now, now + 3600, ["de2"])
    check(any("bundesliga2" in u for u in urls) and len(out) == 1
          and out[0]["tournament"] == "2. Bundesliga", "enabled: fetched with its own label")

    db = DB()
    m = mon.TennisMonitor(db)
    server.monitor, server.db = m, db
    m.game_line_source, m.football_enabled = "propline", True
    m.clients["propline_odds"].api_key = "K"
    check(dict((s, wl) for s, _, wl in m._scan_plan())["football"] is None, "plan: nothing extra by default")
    s = await server.update_settings(server.SettingsIn(football_extra_leagues=["sco", "de2"]))
    check(s.football_extra_leagues == ["de2", "sco"], "settings: saved in canonical order")
    check(dict((s, wl) for s, _, wl in m._scan_plan())["football"] == ["de2", "sco"],
          "plan passes the enabled leagues to the client")
    m2 = mon.TennisMonitor(db)
    await m2.load_settings()
    check(m2.football_extra_leagues == ["de2", "sco"], "persist across restart")
    try:
        await server.update_settings(server.SettingsIn(football_extra_leagues=["xx"]))
        check(False, "unknown league rejected")
    except Exception as e:
        check(getattr(e, "status_code", None) == 400, "unknown league rejected (400)")
    st = await server.get_status()
    check(st.football_extra_leagues == ["de2", "sco"], "status exposes the enabled leagues")
    m.game_line_source = "oddspapi"
    check(dict((s, p) for s, p, _ in m._scan_plan())["football"] == "oddspapi"
          and m._scan_plan()[0] is not None, "OddsPapi source: extras ignored (PropLine only)")

asyncio.run(main())
report()

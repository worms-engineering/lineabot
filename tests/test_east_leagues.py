"""Eastern-European top flights from OddsPapi only (also while PropLine serves
the other game lines): whitelist by tournamentId / exact name scoped to the
country, merge with the main provider, settings."""
import asyncio

from _util import DB, check, report
import monitor as mon
import oddspapi_client as oc
import server

E = mon.FOOTBALL_EAST_ODDSPAPI
ok = lambda cat, name, tid=None: oc._matches_whitelist(
    {"categoryName": cat, "tournamentName": name, "tournamentId": tid}, E)
check(ok("Poland", "Whatever", 202) and ok("Romania", "Superliga", 999) and ok("Israel", "Premier League")
      and ok("Cyprus", "1st Division") and ok("Czechia", "Chance Liga") and ok("Slovakia", "Nike liga"),
      "matched by tournamentId or exact name within the country")
check(not ok("England", "Whatever", 202) and not ok("England", "Premier League")
      and not ok("Poland", "I Liga") and not ok("Romania", "Liga II") and not ok("Israel", "Premier League Women", 1),
      "id scoped to country; lower tiers / women / England not matched")
check(not oc._matches_whitelist({"categoryName": "Poland", "tournamentName": "Ekstraklasa"},
                                mon.FOOTBALL_WHITELIST_ODDSPAPI), "not in the base whitelist")


class Fake:
    def __init__(self, out, err=None):
        self.out, self.err, self.calls, self.api_key, self.use_mock = out, err, [], "K", False
        self.requests_remaining, self.quota_exhausted = 100, False

    async def get_pinnacle_matches(self, sport, s, e, wl=None):
        self.calls.append((sport, wl))
        if self.err:
            raise RuntimeError(self.err)
        return [dict(m) for m in self.out]


def match(mid, start):
    return {"match_id": mid, "tournament": "T", "player1": "A", "player2": "B", "start_epoch": start,
            "selections": [{"market_key": "h2h", "market_name": "Match Winner", "outcome": "home",
                            "point": None, "label": "A", "price": 2.0}]}


async def main():
    import time
    now = int(time.time())
    db = DB()
    m = mon.TennisMonitor(db)
    server.monitor, server.db = m, db
    for f in ("tennis", "basketball", "hockey", "volley", "nfl", "darts", "f1", "mlb", "outright",
              "nba_props", "props_nba", "props_seriea", "props_epl", "props_ucl", "props_uel",
              "props_uecl", "props_unl"):
        setattr(m, f + "_enabled", False)
    m.football_enabled, m.game_line_source = True, "propline"
    pl, op = Fake([match("plg-1", now + 1800)]), Fake([match("op-1", now + 1800)])
    m.clients["propline_odds"], m.clients["oddspapi"] = pl, op
    check(m.football_east_enabled is True, "on by default")
    seen = []
    orig = m._process_sport

    async def spy(sport, matches, *a, **k):
        seen.append((sport, sorted((x["match_id"], x["provider"]) for x in matches)))
        return await orig(sport, matches, *a, **k)

    m._process_sport = spy
    await m._scan_impl(dry_run_notify=True)
    check(seen == [("football", [("op-1", "oddspapi"), ("plg-1", "propline_odds")])],
          "PropLine leagues + OddsPapi east leagues in one football snapshot")
    check(op.calls == [("football", E)], "OddsPapi asked for the east leagues only")
    seen.clear()
    m.clients["oddspapi"] = Fake([], err="quota")
    await m._scan_impl(dry_run_notify=True)
    check(seen == [("football", [("plg-1", "propline_odds")])], "OddsPapi failure keeps PropLine matches")
    seen.clear()
    m.game_line_source = "oddspapi"
    m.clients["oddspapi"] = op
    op.calls.clear()
    await m._scan_impl(dry_run_notify=True)
    wl = op.calls[0][1]
    check(len(op.calls) == 1 and wl[:len(mon.FOOTBALL_WHITELIST_ODDSPAPI)] == mon.FOOTBALL_WHITELIST_ODDSPAPI
          and wl[len(mon.FOOTBALL_WHITELIST_ODDSPAPI):] == E, "OddsPapi source: one call, whitelist extended")
    s = await server.update_settings(server.SettingsIn(football_east_enabled=False))
    check(s.football_east_enabled is False, "toggle off via settings")
    op.calls.clear()
    m.game_line_source = "propline"
    await m._scan_impl(dry_run_notify=True)
    check(op.calls == [], "off: OddsPapi not called")
    m2 = mon.TennisMonitor(db)
    await m2.load_settings()
    check(m2.football_east_enabled is False, "persists across restart")
    st = await server.get_status()
    check(st.football_east_enabled is False, "status exposes the toggle")

asyncio.run(main())
report()

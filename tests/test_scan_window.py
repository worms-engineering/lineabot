"""Pre-match scan window: football (game lines and props) from 90 minutes
out, every other sport from 60."""
import asyncio
import time

from _util import DB, TG, check, report
import monitor as mon


class Spy:
    use_mock = False
    requests_remaining = None
    quota_exhausted = False
    ip_blocked = False
    api_key = "k"

    def __init__(self):
        self.windows = {}

    async def get_pinnacle_matches(self, sport, ws, we, wl):
        self.windows[sport] = (ws, we)
        return []

    async def close(self):
        pass


async def main():
    spy = Spy()
    m = mon.TennisMonitor(DB())
    m.telegram = TG()
    m.game_line_source = "oddspapi"
    m.clients = {k: spy for k in ("oddspapi", "theoddsapi", "prediction", "propline", "propline_odds")}
    for f in ("outright", "whale", "f1", "mlb", "nba_props", "basketball", "hockey", "volley",
              "props_nba", "props_epl", "props_ucl", "props_uel", "props_uecl", "props_unl"):
        setattr(m, f + "_enabled", False)
    m.tennis_enabled = m.football_enabled = m.props_seriea_enabled = True
    now = int(time.time())
    await m.scan_once(sports=("tennis", "football", "props_seriea"), update_state=False)
    span = {s: we - now for s, (ws, we) in spy.windows.items()}
    check(abs(span["tennis"] - 3600) <= 5, f"tennis: 60-minute window ({span['tennis']}s)")
    check(abs(span["football"] - 5400) <= 5, f"football: 90-minute window ({span['football']}s)")
    check(abs(span["props_seriea"] - 5400) <= 5, "football props: 90-minute window")
    check(all(ws - now >= mon.MIN_LEAD_SECONDS - 5 for ws, _ in spy.windows.values()),
          "matches about to start still skipped")


asyncio.run(main())
report()

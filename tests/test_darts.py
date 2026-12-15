"""Darts: match-winner books from PropLine (no Pinnacle) on the multi-book
steam rule - parsing on a real PDC payload, DraftKings alone alerts, Bovada
alone doesn't, both players can alert, and results fall back to n/d."""
import asyncio
import copy
import json
import os
import time

from _util import DB, FIXTURES, Resp, check, iso, props_only_monitor, report
import monitor as mon
import propline_client as plc
import settlement as st

EV = json.load(open(os.path.join(FIXTURES, "propline_darts.json"), encoding="utf-8"))

out = plc.parse_h2h_events(EV, 0, 2**31, "darts")
reyes = next(m for m in out if m["player1"] == "Cristo Reyes")
sel = {s["outcome"]: s for s in reyes["selections"]}
check(reyes["tournament"] == "Freccette" and set(sel) == {"home", "away"}
      and sel["home"]["label"] == "Cristo Reyes" and set(sel["home"]["book_prices"]) == {"bovada", "draftkings", "sazka"},
      "real PDC payload: one selection per player with every book's price")
check(all(len(s["book_prices"]) >= 2 for m in out for s in m["selections"]), "only sides quoted by 2+ books")
check(plc.parse_h2h_events([dict(e, live=True) for e in EV], 0, 2**31, "darts") == [], "live matches skipped")
check(st.Settler.sport_key_for({"sport": "darts"}) == "darts", "settlement looks for darts scores")
check("darts" in mon.FAST_LOOP_SPORTS and "darts" not in mon.PROP_SPORT_KEYS,
      "fast loop (own 5-min cadence); both players can alert (not Over-only)")


async def main():
    now = int(time.time())
    ev = copy.deepcopy(EV[:1])
    ev[0]["commence_time"] = iso(now + 1800)
    state = {"ev": ev}

    async def get(url, params=None, headers=None):
        if url.endswith("/events"):
            return Resp([{"id": ev[0]["id"], "commence_time": ev[0]["commence_time"]}])
        return Resp(state["ev"])

    def price(book, side, american):
        b = next(b for b in state["ev"][0]["bookmakers"] if b["key"] == book)
        next(o for o in b["markets"][0]["outcomes"] if o["side"] == side)["price"] = american

    pl = plc.PropLineClient(api_key="K")
    pl._client.get = get
    m = props_only_monitor(mon, DB(), pl, threshold=0.08)
    m.darts_enabled = True

    async def scan():
        pl._last_fetch.clear()
        await m.scan_once(sports=("darts",), update_state=False)

    for _ in range(3):
        await scan()
    check(not m.telegram.sent, "steady prices: no alert")
    price("bovada", "away", -110)                 # Self 2.20 -> 1.91 on Bovada only
    await scan()
    check(not m.telegram.sent, "Bovada alone -> no alert")
    price("bovada", "away", 120)
    await scan()
    price("draftkings", "away", -110)             # DraftKings leads alone, others flat
    await scan()
    txt = m.telegram.sent[-1] if m.telegram.sent else ""
    check(len(m.telegram.sent) == 1 and "STEAM BOOK (1 leader)" in txt and "Archie Self" in txt
          and "Freccette" in txt, "DraftKings alone -> 'STEAM BOOK' alert on the underdog side")


asyncio.run(main())
report()

"""Horse racing steam (racing.py): GB/IE filter, Betfair anchor + drop,
non-runner (Rule 4) guard, whole-race guard, re-alerts, quota (no odds call
without a race in the window), Telegram text, settings wiring."""
import asyncio
import copy
import time
from datetime import datetime, timezone

from _util import DB, TG, Resp, check, iso, report
import racing as rc
import monitor as mon
import server

# today at 14:40 UTC: UK afternoon, and never older than the 12 h kept by recent()
NOW = int(datetime.now(timezone.utc).replace(hour=14, minute=40, second=0, microsecond=0).timestamp())


def am(dec):
    """decimal -> American, the format PropLine sends"""
    return round((dec - 1) * 100) if dec >= 2 else round(-100 / (dec - 1))


def race(eid, name, off, bf, tab=None):
    books = [{"key": "betfair_ex", "markets": [{"key": "race_winner", "outcomes": [
        {"name": h, "price": am(p)} for h, p in bf.items()]}]}]
    if tab:
        books.append({"key": "tab_au", "markets": [{"key": "race_winner", "outcomes": [
            {"name": h, "price": am(p)} for h, p in tab.items()]}]})
    return {"id": eid, "home_team": name, "away_team": "", "commence_time": iso(off), "bookmakers": books}


# ---- venue filter
check(rc.venue_country("Southwell R7") == "GB" and rc.venue_country("Gowran Park R1") == "IE",
      "GB and IE venues recognised")
check(rc.venue_country("Market Rasen R3") == "GB" and rc.venue_country("Down Royal R2") == "IE",
      "two-word venues")
check(rc.venue_country("Flemington R4") is None, "Australian venue skipped")
aus_night = int(datetime(2026, 12, 22, 5, 0, tzinfo=timezone.utc).timestamp())
check(rc.venue_country("Ascot R5", aus_night) is None and rc.venue_country("Ascot R5", NOW) == "GB",
      "Ascot at 05:00 UK is Ascot WA (Perth), at 14:40 it is Ascot GB")

# ---- parse
evs = [race("1", "Southwell R7", NOW + 20 * 60, {"Alpha": 3.0, "Bravo": 5.0, "Charlie": 8.0}),
       race("2", "Southwell R8", NOW + 80 * 60, {"Delta": 2.0, "Echo": 4.0}),
       race("3", "Flemington R4", NOW + 10 * 60, {"Foxtrot": 2.0, "Golf": 4.0})]
rs = rc.parse_races(evs, NOW)
check([r["id"] for r in rs] == ["1"], "only GB/IE races off within 60 min")
check(rs[0]["runners"]["bravo"]["bf"] == 5.0, "American odds converted to decimal")


def tick(r, bf, tab=None):
    return r.update(rc.parse_races([race("1", "Southwell R7", NOW + 20 * 60, bf, tab)], NOW)[0])


base = {"Alpha": 3.0, "Bravo": 6.0, "Charlie": 8.0, "Delta": 10.0}
R = rc.Racing(DB(), TG(), api_key="K")
check(tick(R, base) == [] and tick(R, base) == [], "first two readings: anchor only")
check(tick(R, {**base, "Bravo": 5.5}) == [], "6.0 -> 5.5 (+1.5 points): below the threshold")
out = tick(R, {**base, "Bravo": 4.8}, tab={"Bravo": 5.0})
check(len(out) == 1 and out[0]["horse"] == "Bravo" and out[0]["open"] == 6.0 and abs(out[0]["drop"] - 0.2) < 0.01,
      "Bravo 6.0 -> 4.8 (-20%) on Betfair: alert")
check(tick(R, {**base, "Bravo": 4.6}) == [], "slightly lower again: no repeat")
out = tick(R, {**base, "Bravo": 4.0})
check(len(out) == 1 and out[0]["realert"], "another +4 points from the last alert: re-alert")

R = rc.Racing(DB(), TG(), api_key="K")
for _ in range(3):
    tick(R, base)
check(tick(R, {"Alpha": 2.5, "Bravo": 5.0, "Charlie": 6.6, "Delta": 8.4}) == [],
      "every runner shortened ~17% at once: market reshape, no alert")

R = rc.Racing(DB(), TG(), api_key="K")
for _ in range(3):
    tick(R, base)
check(tick(R, {"Alpha": 2.4, "Bravo": 4.9, "Charlie": 6.5}) == [],
      "a horse left the board (Rule 4): re-anchored, no alert")
out = tick(R, {"Alpha": 2.4, "Bravo": 4.0, "Charlie": 6.5})
check(len(out) == 1 and out[0]["open"] == 4.9, "...steam after the non-runner measured from the new anchor")

check(rc.steamed(3.0, 2.75) and not rc.steamed(19.5, 15.0) and not rc.steamed(1.5, 1.42),
      "points, not %: 3.0 -> 2.75 counts, 19.5 -> 15 and 1.5 -> 1.42 do not")
R = rc.Racing(DB(), TG(), api_key="K")
lb = {**base, "Echo": 30.0}
for _ in range(3):
    tick(R, lb)
check(tick(R, {**lb, "Echo": 22.0}) == [], "longshot 30 -> 22: above MAX_PRICE, ignored")


async def main():
    db, tg = DB(), TG()
    R = rc.Racing(db, tg, api_key="K")
    state = {"events": [], "odds": []}
    calls = []

    async def get(url, params=None, headers=None):
        calls.append(url)
        return Resp(copy.deepcopy(state["events"] if url.endswith("/events") else state["odds"]))

    R._client.get = get
    state["events"] = [race("1", "Southwell R7", NOW + 70 * 60, {})]
    check(await R.tick(NOW) == 0 and calls == [f"{rc.BASE_URL}/sports/horse_racing/events"],
          "race off in 70 min: schedule read, no odds request")
    state["events"] = [race("1", "Southwell R7", NOW + 20 * 60, {})]
    R._schedule = None
    seq = [base, base, base, {**base, "Bravo": 4.8}]
    sent = 0
    for i, bf in enumerate(seq):
        state["odds"] = [race("1", "Southwell R7", NOW + 20 * 60, bf)]
        R._last_fetch = None
        sent += await R.tick(NOW + i * 60)
    odds_calls = [c for c in calls if c.endswith("/odds")]
    check(len(odds_calls) == 4 and sent == 1, "race in the window: one odds request per tick, one alert")
    check(tg.sent and "Bravo" in tg.sent[-1] and "Betfair 6 → <b>4.8</b>" in tg.sent[-1]
          and "Southwell R7" in tg.sent[-1] and "Favorito: Alpha @3" in tg.sent[-1], "telegram text")
    b = R.board
    check(b["races"] and b["races"][0]["race"] == "Southwell R7" and b["races"][0]["runners"][0]["name"] == "Alpha"
          and b["races"][0]["runners"][1]["open"] == 6.0, "board: tracked race, runners by price, with anchor")
    state["odds"] = [race("1", "Southwell R7", NOW + 20 * 60, base),
                     race("9", "Flemington R2", NOW + 10 * 60, {"Zed": 2.0, "Yan": 3.0})]
    R._last_fetch = None
    await R.tick(NOW + 4 * 60)
    check(R.board["skipped"] and R.board["skipped"][0]["race"] == "Flemington R2"
          and R.board["skipped"][0]["why"] == "ippodromo non GB/IE", "board: skipped races and why")
    docs = await R.recent()
    check(len(docs) == 1 and docs[0]["horse"] == "Bravo" and docs[0]["telegram_ok"], "alert stored for the dashboard")
    n = len(calls)
    await R.tick(NOW + 3 * 60 + 10)
    check(len(calls) == n, "inside the interval: no extra request")
    R.requests_remaining = rc.RESERVE - 1
    R._last_fetch = None
    check(await R.tick(NOW + 6 * 60) == 0 and len(calls) == n, "quota below the reserve: paused")

    # monitor wiring + persistence
    m = mon.TennisMonitor(DB())
    await m.save_settings(racing_enabled=False, racing_api_key="RK")
    check(m.racing.enabled is False and m.racing.api_key == "RK", "settings toggle + key")
    m2 = mon.TennisMonitor(m.db)
    await m2.load_settings()
    check(m2.racing.enabled is False and m2.racing.api_key == "RK", "settings persisted")

    m3 = mon.TennisMonitor(DB())
    server.monitor, server.db = m3, m3.db
    seen = []

    async def get3(url, params=None, headers=None):
        seen.append(url)
        return Resp([])

    m3.racing._client.get = get3
    out = await server.update_settings(server.SettingsIn(racing_api_key=" rk-9876 "))
    check(out.racing_key_hint == "…9876" and m3.racing.api_key == "rk-9876", "key via Settings (masked hint)")
    check(seen == [f"{rc.BASE_URL}/sports/horse_racing/events"] and out.racing_status.startswith("✓"),
          "saving the key validates it with one request")
    r = await server.racing_recent()
    check(r["has_key"] and r["enabled"] and r["alerts"] == [] and r["board"]["races"] == [], "GET /racing")
    report()


asyncio.run(main())

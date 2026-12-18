"""Betfair money flow (money_flow.py): parsing the OddsPapi exchange payload,
photos only at checkpoints (quota), new-money maths, lopsided alert, monthly
budget, settings."""
import asyncio
import copy

from _util import DB, TG, Resp, check, iso, report
import money_flow as mf
import monitor as mon
import server


def fixture(fid, start, tid, traded, prices=(2.0, 3.4, 4.0)):
    outs = {}
    for (oid, _), t, p in zip(mf.OUTCOMES, traded, prices):
        outs[oid] = {"players": {"0": {"price": p, "exchangeMeta": {
            "tradedVolume": t, "availableToBack": [{"price": p, "size": 100}],
            "availableToLay": [{"price": p + 0.02, "size": 100}]}}}}
    return {"fixtureId": fid, "tournamentId": tid, "statusId": 0, "startTime": iso(start),
            "bookmakerOdds": {"betfair-ex": {"fixturePath": "https://www.betfair.com/exchange/x",
                                             "markets": {"101": {"outcomes": outs}}}}}


# ---- pure maths
odds = mf.parse_1x2(fixture("f", 0, 152, (100, 50, 50)))
check(odds["outcomes"]["1"] == {"price": 2.0, "traded": 100.0} and odds["link"].startswith("https://"),
      "1X2 parsed from exchangeMeta.tradedVolume")
p1 = mf.build_photo(odds, None)
check(p1["total"] == 200 and p1["new_total"] == 200 and p1["outcomes"]["1"]["share"] == 0.5,
      "first photo: all matched money is new")
odds2 = mf.parse_1x2(fixture("f", 0, 152, (100, 50, 1050), prices=(2.2, 3.4, 3.2)))
p2 = mf.build_photo(odds2, {"outcomes": p1["outcomes"]})
check(p2["new_total"] == 1000 and p2["outcomes"]["2"]["new"] == 1000 and p2["outcomes"]["2"]["prev_price"] == 4.0,
      "second photo: new money = difference, previous price kept")
check(mf.lopsided(p2) == "2", "1000 new, all on the away side priced ~30% -> lopsided")
check(mf.lopsided(mf.build_photo(odds2, {"outcomes": p2["outcomes"]})) is None, "no new money -> nothing")
even = mf.build_photo(mf.parse_1x2(fixture("f", 0, 152, (600, 300, 300))), None)
check(mf.lopsided(even) is None, "money in line with the prices -> nothing")
msg = mf.format_message({**p2, "hot": "2", "player1": "Farul", "player2": "Arges", "tournament": "Romania",
                         "checkpoint": 45, "link": "https://x"})
check("Arges" in msg and "4.0 → 3.2" in msg and "Nuovi abbinati: 1.000" in msg, "telegram text")


async def main():
    now = 1_900_000_000
    db, tg = DB(), TG()
    flow = mf.MoneyFlow(db, tg, api_key="K")
    state = {"fx": [fixture("A", now + 100 * 60, 152, (100, 50, 50)),
                    fixture("B", now + 300 * 60, 210, (10, 10, 10))]}
    calls = []

    async def get(url, params=None):
        calls.append(params)
        return Resp(copy.deepcopy(state["fx"]))

    flow._client.get = get
    check(await flow.tick({}, now) == 0 and len(calls) == 1, "first tick: one call to learn the schedule")
    check(calls[0]["tournamentIds"] == "152,210,170" and calls[0]["bookmaker"] == "betfair-ex",
          "Romania, Serbia, Croatia from the international Betfair exchange")
    check(await flow.tick({}, now + 60) == 0 and len(calls) == 1, "nothing due -> no call")
    n = await flow.tick({"A": ("Farul", "Arges")}, now + 10 * 60)  # A at T-90
    check(n == 1 and len(calls) == 2, "T-90: one photo, one call")
    check(await flow.tick({}, now + 11 * 60) == 0 and len(calls) == 2, "photo already taken -> no call")
    state["fx"][0] = fixture("A", now + 100 * 60, 152, (100, 50, 1050), prices=(2.2, 3.4, 3.2))
    await flow.tick({"A": ("Farul", "Arges")}, now + 55 * 60)  # T-45
    check(len(calls) == 3 and len(tg.sent) == 1 and "Farul" in tg.sent[0], "T-45: lopsided money -> Telegram")
    docs = await flow.recent()
    check({d["checkpoint"] for d in docs if d["fixture_id"] == "A"} == {90, 45}, "photos stored per checkpoint")
    late = mf.MoneyFlow(db, tg, api_key="K")
    late._client.get = get
    await late.tick({}, now + 95 * 60)  # restart at T-5: schedule call, T-15 photo due at once
    check(await db.money_flow.find_one({"_id": "A:15"}) is not None and len(calls) == 4,
          "after a restart the due photo is taken from the schedule call (missed ones skipped)")
    budget = mf.MoneyFlow(db, tg, api_key="K")
    budget._client.get = get
    await db.settings.update_one({"_id": mf.META_ID}, {"$set": {"month": budget._month(),
                                                                 "count": mf.MONTHLY_BUDGET}}, upsert=True)
    await budget.tick({}, now)
    check(len(calls) == 4 and "budget" in budget.status, "monthly budget reached -> no call")
    off = mf.MoneyFlow(db, tg, api_key=None)
    check(await off.tick({}, now) == 0, "no key -> idle")

    m = mon.TennisMonitor(DB())
    server.monitor, server.db = m, m.db
    s = await server.update_settings(server.SettingsIn(moneyflow_api_key=" abcd-1234 ", moneyflow_enabled=False))
    check(s.moneyflow_key_hint == "…1234" and m.money_flow.api_key == "abcd-1234"
          and s.moneyflow_enabled is False, "own key + toggle via settings")
    m2 = mon.TennisMonitor(m.db)
    await m2.load_settings()
    check(m2.money_flow.api_key == "abcd-1234" and m2.money_flow.enabled is False, "persist across restart")
    r = await server.money_flow_recent()
    check(r["has_key"] and r["enabled"] is False and r["photos"] == [], "GET /moneyflow")

asyncio.run(main())
report()

"""
Betfair Exchange money flow on secondary football leagues (added 2026-12-18).

Betfair .com (international) prices + matched volume come through OddsPapi
(bookmaker "betfair-ex": `exchangeMeta.tradedVolume` per runner, plus the
back/lay ladder). The free OddsPapi tier is 250 requests a MONTH, so this
is not a continuous feed but a few "photos" per match: at CHECKPOINTS minutes
before kick-off (default 90, 45, 15) one call reads every game of the tracked
leagues (exchanges accept at most 3 tournaments per call). Games sharing a
kick-off share the call. The same response doubles as the schedule, re-read
every SCHEDULE_TTL when no checkpoint is due.

Each photo stores, per 1X2 outcome: Betfair price, matched money, its share of
the match total, the price's implied probability and the money matched since
the previous photo. A Telegram note goes out when the money is lopsided:
since the previous photo at least MIN_NEW_MONEY new matched with one outcome
taking >= TOP_SHARE of it and >= RATIO x its implied probability (first photo:
same test on the whole matched total).

Own key (ODDSPAPI_FLOW_KEY or Settings), separate from the odds key, with a
monthly budget (MONTHLY_BUDGET) so it can never eat the game-line requests.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://api.oddspapi.io/v4"
BOOK = "betfair-ex"
# OddsPapi tournamentId (verified on /v4/tournaments?sportId=10, 2026-12-18)
TOURNAMENTS = {152: "Romania · Superliga", 210: "Serbia · Superliga", 170: "Croazia · HNL"}
CHECKPOINTS = sorted({int(x) for x in os.environ.get("MONEYFLOW_CHECKPOINTS", "90,45,15").split(",")
                      if x.strip()}, reverse=True)
MONTHLY_BUDGET = int(os.environ.get("MONEYFLOW_MONTHLY_BUDGET", "230"))
SCHEDULE_TTL = float(os.environ.get("MONEYFLOW_SCHEDULE_TTL", str(12 * 3600)))
MIN_NEW_MONEY = float(os.environ.get("MONEYFLOW_MIN_MONEY", "300"))
TOP_SHARE = float(os.environ.get("MONEYFLOW_TOP_SHARE", "0.6"))
RATIO = float(os.environ.get("MONEYFLOW_RATIO", "1.5"))
OUTCOMES = (("101", "1"), ("102", "X"), ("103", "2"))
META_ID = "money_flow_meta"


def _epoch(value) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def parse_1x2(fixture: dict) -> dict | None:
    """Betfair 1X2 of one /odds-by-tournaments fixture ->
    {"link", "outcomes": {"1"|"X"|"2": {"price", "traded"}}}."""
    book = (fixture.get("bookmakerOdds") or {}).get(BOOK)
    market = ((book or {}).get("markets") or {}).get("101")
    if not market:
        return None
    out = {}
    for oid, key in OUTCOMES:
        players = ((market.get("outcomes") or {}).get(oid) or {}).get("players") or {}
        p = next(iter(players.values()), None)
        if not p:
            return None
        meta = p.get("exchangeMeta") or {}
        out[key] = {"price": p.get("price"), "traded": float(meta.get("tradedVolume") or 0)}
    return {"link": (book or {}).get("fixturePath"), "outcomes": out}


def build_photo(odds: dict, prev: dict | None) -> dict:
    """Shares, implied probabilities and new money since `prev` (a stored photo)."""
    outs = odds["outcomes"]
    total = sum(o["traded"] for o in outs.values())
    inv = {k: (1 / o["price"] if o["price"] else 0) for k, o in outs.items()}
    norm = sum(inv.values()) or 1
    prev_out = (prev or {}).get("outcomes") or {}
    rows = {}
    for k, o in outs.items():
        before = (prev_out.get(k) or {}).get("traded", 0.0) if prev else 0.0
        rows[k] = {"price": o["price"], "traded": round(o["traded"], 2),
                   "share": round(o["traded"] / total, 4) if total else 0.0,
                   "implied": round(inv[k] / norm, 4),
                   "new": round(max(0.0, o["traded"] - before), 2),
                   "prev_price": (prev_out.get(k) or {}).get("price")}
    new_total = sum(r["new"] for r in rows.values())
    return {"outcomes": rows, "total": round(total, 2), "new_total": round(new_total, 2)}


def lopsided(photo: dict) -> str | None:
    """The outcome the new money piled on, if it's notable (see module doc)."""
    new_total = photo["new_total"]
    if new_total < MIN_NEW_MONEY:
        return None
    k, r = max(photo["outcomes"].items(), key=lambda kv: kv[1]["new"])
    share = r["new"] / new_total
    if share >= TOP_SHARE and r["implied"] > 0 and share >= RATIO * r["implied"]:
        return k
    return None


class MoneyFlow:
    def __init__(self, db, telegram, api_key: str | None = None):
        self.db, self.telegram = db, telegram
        self.api_key = api_key or os.environ.get("ODDSPAPI_FLOW_KEY")
        self.enabled = True
        self._client = httpx.AsyncClient(timeout=30)
        self._schedule: tuple[float, dict[str, int]] | None = None  # fixtureId -> kick-off
        self.status: str | None = None
        self.calls_month: dict[str, Any] = {"month": None, "count": 0}

    async def close(self):
        await self._client.aclose()

    @staticmethod
    def _month() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    async def _load_meta(self):
        if self.calls_month["month"] is None:
            doc = await self.db.settings.find_one({"_id": META_ID}) or {}
            self.calls_month = {"month": doc.get("month"), "count": int(doc.get("count") or 0)}
        if self.calls_month["month"] != self._month():
            self.calls_month = {"month": self._month(), "count": 0}

    async def _fetch(self) -> list[dict] | None:
        await self._load_meta()
        if self.calls_month["count"] >= MONTHLY_BUDGET:
            self.status = f"budget mensile esaurito ({MONTHLY_BUDGET} richieste)"
            return None
        self.calls_month["count"] += 1
        await self.db.settings.update_one({"_id": META_ID}, {"$set": dict(self.calls_month)}, upsert=True)
        r = await self._client.get(f"{BASE_URL}/odds-by-tournaments", params={
            "apiKey": self.api_key, "bookmaker": BOOK,
            "tournamentIds": ",".join(str(t) for t in TOURNAMENTS)})
        if r.status_code == 404:
            data: Any = []
        elif r.status_code != 200:
            try:
                msg = (r.json().get("error") or {}).get("message") or r.text[:200]
            except Exception:
                msg = r.text[:200]
            self.status = f"✗ OddsPapi {r.status_code}: {msg}"
            return None
        else:
            data = r.json()
        self.status = f"✓ {self.calls_month['count']}/{MONTHLY_BUDGET} richieste questo mese"
        return data if isinstance(data, list) else []

    async def _due(self, now: int) -> list[tuple[str, int]]:
        """(fixtureId, checkpoint) photos due now and not yet taken."""
        due = []
        for fid, start in (self._schedule[1] if self._schedule else {}).items():
            if start <= now:
                continue
            passed = [cp for cp in CHECKPOINTS if start - cp * 60 <= now]
            if not passed:
                continue
            cp = min(passed)  # the latest checkpoint reached; earlier missed ones are skipped
            if await self.db.money_flow.find_one({"_id": f"{fid}:{cp}"}) is None:
                due.append((fid, cp))
        return due

    async def tick(self, names=None, now: int | None = None) -> int:
        """Run from the scheduler every minute. Returns photos taken."""
        if not (self.enabled and self.api_key):
            return 0
        now = int(now or time.time())
        stale = self._schedule is None or time.monotonic() - self._schedule[0] >= SCHEDULE_TTL
        due = await self._due(now)
        if not due and not stale:
            return 0
        try:
            data = await self._fetch()
        except Exception as e:
            self.status = f"✗ {e}"
            logger.warning("money flow fetch failed: %s", e)
            return 0
        if data is None:
            return 0
        by_id = {f.get("fixtureId"): f for f in data}
        self._schedule = (time.monotonic(), {
            fid: st for fid, f in by_id.items()
            if (st := _epoch(f.get("startTime"))) and f.get("statusId") in (0, None)})
        if stale and not due:
            due = await self._due(now)  # schedule just learned: maybe a photo is due already
        taken = 0
        for fid, cp in due:
            f = by_id.get(fid)
            odds = parse_1x2(f) if f else None
            if not odds:
                continue
            prev = await self._last_photo(fid)
            photo = build_photo(odds, prev)
            p1, p2 = (names or {}).get(fid, (None, None))
            doc = {"_id": f"{fid}:{cp}", "fixture_id": fid, "checkpoint": cp,
                   "tournament": TOURNAMENTS.get(f.get("tournamentId"), str(f.get("tournamentId"))),
                   "player1": p1 or "Casa", "player2": p2 or "Ospite",
                   "start_epoch": _epoch(f.get("startTime")), "taken_at": now,
                   "link": odds["link"], **photo}
            hot = lopsided(photo)
            doc["hot"] = hot
            await self.db.money_flow.update_one({"_id": doc["_id"]}, {"$set": doc}, upsert=True)
            taken += 1
            if hot:
                try:
                    await self.telegram.send_message(format_message(doc))
                except Exception as e:
                    logger.warning("money flow telegram failed: %s", e)
        return taken

    async def _last_photo(self, fid: str) -> dict | None:
        docs = await self.db.money_flow.find({"fixture_id": fid}).sort("taken_at", -1).to_list(1)
        return docs[0] if docs else None

    async def recent(self, limit: int = 60) -> list[dict]:
        cutoff = int(time.time()) - 12 * 3600
        docs = await self.db.money_flow.find({"start_epoch": {"$gte": cutoff}}).sort("taken_at", -1).to_list(limit)
        for d in docs:
            d.pop("_id", None)
        return docs


def _money(x: float) -> str:
    return f"{x:,.0f}".replace(",", ".")


def format_message(doc: dict) -> str:
    hot = doc["hot"]
    r = doc["outcomes"][hot]
    label = {"1": doc["player1"], "X": "Pareggio", "2": doc["player2"]}[hot]
    first = doc["new_total"] == doc["total"]
    price = (f"{r['prev_price']} → {r['price']}" if r.get("prev_price") and r["prev_price"] != r["price"]
             else f"{r['price']}")
    share = r["new"] / doc["new_total"] if doc["new_total"] else 0
    lines = [
        "💰 <b>SOLDI IN ENTRATA · Betfair</b>",
        f"⚽ {doc['tournament']}",
        f"<b>{doc['player1']} – {doc['player2']}</b> · tra {doc['checkpoint']} min",
        "",
        f"➡️ <b>{label}</b> ({hot}) quota {price}",
        (f"{'Abbinato finora' if first else 'Nuovi abbinati'}: {_money(doc['new_total'])}, "
         f"di cui <b>{share:.0%}</b> su {hot} (probabilità implicita {r['implied']:.0%})"),
        "",
        " · ".join(f"{k}: {o['price']} · {_money(o['traded'])} ({o['share']:.0%})"
                   for k, o in doc["outcomes"].items()),
        f"Totale abbinato 1X2: {_money(doc['total'])}",
    ]
    if doc.get("link"):
        lines.append(f'<a href="{doc["link"]}">Apri su Betfair</a>')
    return "\n".join(lines)

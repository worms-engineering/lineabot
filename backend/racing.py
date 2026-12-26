"""
Horse racing steam on Betfair Exchange, GB + IE (added 2026-12-22).

No odds API carries Pinnacle on racing (OddsPapi and The Odds API have no
racing at all), so the reference here is Betfair Exchange, which on racing is
the sharpest price anyway. It comes from PropLine (`horse_racing`, markets
race_winner / race_place, books Betfair Exchange + TAB AU, races of the next
24 h, pregame only): one event per race ("Southwell R7"), each horse an
outcome, start time = off time.

How it works (own PropLine key, PROPLINE_RACING_KEY or Settings, so racing
never eats the NBA props or the game-line quota):
- the race list (/events, zero odds) is re-read every SCHEDULE_TTL;
- while a GB/IE race is due off within WINDOW_MIN minutes, ONE bulk /odds
  request per tick (every RACING_INTERVAL s) reads every race on the board;
- each horse's Betfair price is anchored on its second reading (the first is
  often a thin, unformed market) and alerts once its implied probability
  (1/price) has gained >= POINTS from that anchor AND the price is down
  >= DROP, at a price <= MAX_PRICE, with at least 3 readings. Points, not a
  flat %: 3.0 -> 2.6 is +5.1 points and matters, 19.5 -> 15 is +1.5 and is
  mostly noise (the first rule, a flat -15%, did the opposite);
- non-runners: when a horse leaves the board every other price shortens
  (Rule 4), so a race whose runner count falls is re-anchored, and a horse
  only alerts when the rest of the race has NOT moved with it (median drop of
  the other runners < MARKET_GUARD);
- a horse that already alerted re-alerts only after a further POINTS + DROP
  from its last alert price.
State lives in memory (a restart just re-anchors); alerts are kept in
db.racing for the dashboard panel.
"""
from __future__ import annotations

import logging
import os
import re
import statistics
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from propline_client import _iso_epoch, _outcome_decimal

logger = logging.getLogger(__name__)

BASE_URL = "https://api.prop-line.com/v1"
SPORT_KEY = "horse_racing"
BOOK, CONFIRM_BOOK = "betfair_ex", "tab_au"
WINDOW_MIN = int(os.environ.get("RACING_WINDOW_MIN", "60"))
INTERVAL = int(os.environ.get("RACING_INTERVAL", "60"))
POINTS = float(os.environ.get("RACING_POINTS", "2.5")) / 100  # implied-probability points
DROP = float(os.environ.get("RACING_DROP", "0.08"))
MAX_PRICE = float(os.environ.get("RACING_MAX_PRICE", "21"))
MARKET_GUARD = float(os.environ.get("RACING_MARKET_GUARD", "0.05"))
SCHEDULE_TTL = float(os.environ.get("RACING_SCHEDULE_TTL", str(30 * 60)))
RESERVE = int(os.environ.get("RACING_RESERVE", "20"))
ALL_VENUES = os.environ.get("RACING_ALL_VENUES", "false").lower() == "true"
ROME = ZoneInfo("Europe/Rome")

# GB + IE racecourses (the races Italian books price at fixed odds).
GB_VENUES = (
    "aintree", "ascot", "ayr", "bangor", "bath", "beverley", "brighton", "carlisle", "cartmel",
    "catterick", "chelmsford", "cheltenham", "chepstow", "chester", "doncaster", "epsom", "exeter",
    "fakenham", "ffos las", "fontwell", "goodwood", "hamilton", "haydock", "hereford", "hexham",
    "huntingdon", "kelso", "kempton", "leicester", "lingfield", "ludlow", "market rasen",
    "musselburgh", "newbury", "newcastle", "newmarket", "newton abbot", "nottingham", "perth",
    "plumpton", "pontefract", "redcar", "ripon", "salisbury", "sandown", "sedgefield", "southwell",
    "stratford", "taunton", "thirsk", "uttoxeter", "warwick", "wetherby", "wincanton", "windsor",
    "wolverhampton", "worcester", "yarmouth", "york")
IE_VENUES = (
    "ballinrobe", "bellewstown", "clonmel", "cork", "curragh", "down royal", "downpatrick", "dundalk",
    "fairyhouse", "galway", "gowran", "kilbeggan", "killarney", "laytown", "leopardstown", "limerick",
    "listowel", "naas", "navan", "punchestown", "roscommon", "sligo", "thurles", "tipperary",
    "tramore", "wexford")
VENUES = {**{v: "GB" for v in GB_VENUES}, **{v: "IE" for v in IE_VENUES}}
# Some names also exist in Australia (Ascot WA, Newcastle NSW, Sandown VIC,
# York WA) and TAB lists those races too: GB/IE cards run in the UK
# afternoon/evening, Australian ones overnight UK time.
UK_TZ = ZoneInfo("Europe/London")
UK_HOURS = (10, 23)  # off between 10:00 and 22:59 UK time


def _norm(s: Any) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def venue_country(race_name: str, off: int | None = None) -> str | None:
    """'Southwell R7' / 'Great Yarmouth (AW) R3' / 'Gowran Park R1' -> 'GB'/'IE'/None
    (None too when `off` is outside the UK racing day: an Australian namesake)."""
    if off is not None:
        h = datetime.fromtimestamp(off, timezone.utc).astimezone(UK_TZ).hour
        if not UK_HOURS[0] <= h < UK_HOURS[1]:
            return None
    n = _norm(race_name)
    for v in sorted(VENUES, key=len, reverse=True):
        if re.search(rf"\b{v}\b", n):
            return VENUES[v]
    return None


def parse_races(events: list, now: int, window_min: int = WINDOW_MIN) -> list[dict]:
    """Bulk /odds -> [{id, name, country, off, runners: {horse: {bf, tab}}}]
    for the GB/IE races off within the window that have a Betfair win price."""
    races = []
    for ev in events or []:
        off = _iso_epoch(ev.get("commence_time"))
        if not off or not (now < off <= now + window_min * 60):
            continue
        name = ev.get("home_team") or ""
        country = venue_country(name, off)
        if country is None and not ALL_VENUES:
            continue
        runners: dict[str, dict] = {}
        for bm in ev.get("bookmakers") or []:
            col = {BOOK: "bf", CONFIRM_BOOK: "tab"}.get(bm.get("key"))
            if not col:
                continue
            for mk in bm.get("markets") or []:
                if mk.get("key") != "race_winner":
                    continue
                for o in mk.get("outcomes") or []:
                    horse = (o.get("name") or o.get("description") or "").strip()
                    price = _outcome_decimal(o)
                    if horse and price and price > 1:
                        runners.setdefault(_norm(horse), {"name": horse})[col] = price
        runners = {k: r for k, r in runners.items() if r.get("bf")}
        if len(runners) >= 2:
            races.append({"id": str(ev.get("id")), "name": name, "country": country or "?",
                          "off": off, "runners": runners})
    return races


def steamed(from_price: float, price: float) -> bool:
    """Shortened enough to matter: probability points AND a minimum % drop."""
    return (1 / price - 1 / from_price >= POINTS - 1e-9
            and (from_price - price) / from_price >= DROP - 1e-9)


class Racing:
    def __init__(self, db, telegram, api_key: str | None = None):
        self.db, self.telegram = db, telegram
        self.api_key = api_key or os.environ.get("PROPLINE_RACING_KEY")
        self.enabled = True
        self._client = httpx.AsyncClient(timeout=30)
        self._schedule: tuple[float, list[tuple[int, str]]] | None = None  # (fetched, [(off, name)])
        self._last_fetch: float | None = None
        # race id -> {"n": runners last tick, "off": epoch, "h": {horse: state}}
        self._state: dict[str, dict] = {}
        self.status: str | None = None
        self.requests_remaining: int | None = None
        # Last odds read, for the dashboard (races tracked now) and to debug
        # the feed: what was on the board in the window but not tracked, and why.
        self.board: dict[str, Any] = {}

    async def close(self):
        await self._client.aclose()

    async def _get(self, path: str, params: dict | None = None) -> Any:
        r = await self._client.get(f"{BASE_URL}{path}", params=params or {},
                                   headers={"X-API-Key": self.api_key})
        rem, lim, used = (r.headers.get(h) for h in ("X-Daily-Remaining", "X-Daily-Limit", "X-Daily-Used"))
        try:
            self.requests_remaining = int(rem) if rem is not None else int(lim) - int(used)
        except (TypeError, ValueError):
            pass
        if r.status_code != 200:
            self.status = f"✗ PropLine {r.status_code}: {r.text[:160]}"
            return None
        left = f" · {self.requests_remaining} richieste rimaste oggi" if self.requests_remaining is not None else ""
        self.status = f"✓ key valida{left}"
        return r.json()

    async def _race_times(self) -> list[tuple[int, str]]:
        if self._schedule and time.monotonic() - self._schedule[0] < SCHEDULE_TTL:
            return self._schedule[1]
        data = await self._get(f"/sports/{SPORT_KEY}/events")
        if data is None:
            return self._schedule[1] if self._schedule else []
        events = data if isinstance(data, list) else (data or {}).get("data") or []
        times = [(t, e.get("home_team") or "") for e in events
                 if (t := _iso_epoch(e.get("commence_time")))]
        self._schedule = (time.monotonic(), times)
        return times

    async def tick(self, now: int | None = None) -> int:
        """Run from the scheduler every RACING_INTERVAL s. Returns alerts sent."""
        if not (self.enabled and self.api_key):
            return 0
        now = int(now or time.time())
        if self.requests_remaining is not None and self.requests_remaining < RESERVE:
            self.status = f"quota giornaliera quasi finita ({self.requests_remaining} rimaste): in pausa"
            return 0
        try:
            times = await self._race_times()
            if not any(now < t <= now + WINDOW_MIN * 60 and (ALL_VENUES or venue_country(n, t))
                       for t, n in times):
                return 0  # no GB/IE race due off soon: no odds request
            mono = time.monotonic()
            if self._last_fetch is not None and mono - self._last_fetch < INTERVAL - 2:
                return 0
            self._last_fetch = mono
            data = await self._get(f"/sports/{SPORT_KEY}/odds",
                                   {"markets": "race_winner", "bookmakers": f"{BOOK},{CONFIRM_BOOK}"})
        except Exception as e:
            self.status = f"✗ {e}"
            logger.warning("racing fetch failed: %s", e)
            return 0
        if data is None:
            return 0
        events = data if isinstance(data, list) else (data or {}).get("data") or []
        races = parse_races(events, now)
        sent = 0
        for race in races:
            for alert in self.update(race):
                sent += await self._send(race, alert, now)
        self.board = self._board(events, races, now)
        self._state = {k: v for k, v in self._state.items() if v["off"] > now - 3600}
        return sent

    def _board(self, events: list, races: list[dict], now: int) -> dict:
        tracked = {r["id"] for r in races}
        skipped = []
        for ev in events:
            off = _iso_epoch(ev.get("commence_time"))
            if not off or not (now < off <= now + WINDOW_MIN * 60) or str(ev.get("id")) in tracked:
                continue
            name = ev.get("home_team") or ""
            books = sorted({b.get("key") for b in ev.get("bookmakers") or []})
            why = ("ippodromo non GB/IE" if venue_country(name, off) is None and not ALL_VENUES
                   else "nessuna quota Betfair" if BOOK not in books else "meno di 2 cavalli")
            skipped.append({"race": name, "off": off, "books": books, "why": why})
        out = []
        for r in sorted(races, key=lambda r: r["off"]):
            st = self._state.get(r["id"], {}).get("h", {})
            runners = sorted(({"name": x["name"], "bf": x["bf"], "tab": x.get("tab"),
                               "open": st.get(k, {}).get("open")} for k, x in r["runners"].items()),
                             key=lambda x: x["bf"])
            out.append({"id": r["id"], "race": r["name"], "country": r["country"], "off": r["off"],
                        "runners": runners})
        return {"fetched_at": now, "events": len(events), "races": out,
                "skipped": sorted(skipped, key=lambda x: x["off"])[:15]}

    def update(self, race: dict) -> list[dict]:
        """Feed one tick of a race; returns the horses that steam now."""
        st = self._state.setdefault(race["id"], {"n": None, "off": race["off"], "h": {}})
        st["off"] = race["off"]
        runners = race["runners"]
        rule4 = st["n"] is not None and len(runners) < st["n"]  # a horse left the board
        st["n"] = len(runners)
        drops: dict[str, float] = {}
        for k, r in runners.items():
            h = st["h"].setdefault(k, {"obs": 0})
            h["obs"] += 1
            if h["obs"] <= 2 or rule4:
                h["open"], h["tab_open"] = r["bf"], r.get("tab")
                if rule4:
                    h["obs"] = max(h["obs"], 2)
            elif h.get("tab_open") is None and r.get("tab"):
                h["tab_open"] = r["tab"]
            drops[k] = (h["open"] - r["bf"]) / h["open"] if h["open"] > r["bf"] else 0.0
        out = []
        for k, r in runners.items():
            h = st["h"][k]
            if h["obs"] < 3 or r["bf"] > MAX_PRICE or not steamed(h["open"], r["bf"]):
                continue
            others = [d for o, d in drops.items() if o != k]
            if others and statistics.median(others) >= MARKET_GUARD:
                continue  # the whole race moved: market reshaping, not steam on this horse
            last = h.get("last_alert")
            if last and not steamed(last, r["bf"]):
                continue
            h["last_alert"] = r["bf"]
            out.append({"key": k, "horse": r["name"], "open": h["open"], "price": r["bf"],
                        "drop": drops[k], "points": 1 / r["bf"] - 1 / h["open"], "tab_open": h.get("tab_open"), "tab": r.get("tab"),
                        "realert": bool(last)})
        return out

    async def _send(self, race: dict, a: dict, now: int) -> int:
        fav = min(race["runners"].values(), key=lambda r: r["bf"])
        doc = {"_id": f"{race['id']}:{a['key']}:{now}", "race_id": race["id"], "race": race["name"],
               "country": race["country"], "off": race["off"], "created_at": now,
               "runners": len(race["runners"]),
               "favourite": None if fav["name"] == a["horse"] else {"name": fav["name"], "price": fav["bf"]},
               **{k: v for k, v in a.items() if k != "key"}}
        ok = False
        try:
            res = await self.telegram.send_message(format_message(doc, now))
            ok = bool((res or {}).get("ok"))
        except Exception as e:
            logger.warning("racing telegram failed: %s", e)
        doc["telegram_ok"] = ok
        await self.db.racing.update_one({"_id": doc["_id"]}, {"$set": doc}, upsert=True)
        return 1

    async def recent(self, limit: int = 40) -> list[dict]:
        cutoff = int(time.time()) - 12 * 3600
        docs = await self.db.racing.find({"created_at": {"$gte": cutoff}}).sort("created_at", -1).to_list(limit)
        for d in docs:
            d.pop("_id", None)
        return docs


def _hhmm(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone(ROME).strftime("%H:%M")


def format_message(doc: dict, now: int) -> str:
    flag = {"GB": "🇬🇧", "IE": "🇮🇪"}.get(doc["country"], "🏁")
    mins = max(0, round((doc["off"] - now) / 60))
    lines = [
        f"🏇 <b>STEAM IPPICA{' (nuovo minimo)' if doc.get('realert') else ''} · Betfair</b>",
        f"{flag} {doc['race']} · partenza {_hhmm(doc['off'])} (tra {mins} min) · {doc['runners']} partenti",
        "",
        f"➡️ <b>{doc['horse']}</b> vincente",
        f"Betfair {doc['open']:g} → <b>{doc['price']:g}</b> (-{doc['drop']:.0%}, +{doc['points'] * 100:.1f} punti di probabilità)",
        f"Ha senso solo se il tuo book paga più di <b>{doc['price']:g}</b>",
    ]
    if doc.get("tab"):
        tab = (f"{doc['tab_open']:g} → {doc['tab']:g}" if doc.get("tab_open") and doc["tab_open"] != doc["tab"]
               else f"{doc['tab']:g} (fermo)")
        lines.append(f"TAB: {tab}")
    if doc.get("favourite"):
        lines.append(f"Favorito: {doc['favourite']['name']} @{doc['favourite']['price']:g}")
    return "\n".join(lines)

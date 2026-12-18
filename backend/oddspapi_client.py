"""OddsPapi v4 provider.

Exposes get_pinnacle_matches() returning the normalized shape the monitor uses:
    {match_id, tournament, player1, player2, start_epoch, selections:[
        {market_key, market_name, outcome, point, label, price}]}

Covers the full tennis calendar (incl. Challenger/ITF). A scan uses one
/fixtures call (fresh schedule with names) then fetches Pinnacle odds only for
the tournaments with an in-window match. Endpoints are rate limited to ~1 req/s
and reply 429 + error.retryMs; _get paces + retries. Key: ODDSPAPI_KEY.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

import mock_data

BASE_URL = "https://api.oddspapi.io/v4"
TENNIS_SPORT_ID = 12
# Canonical sport key -> OddsPapi sportId.
SPORT_IDS = {"tennis": 12, "basketball": 11, "football": 10, "hockey": 15, "volley": 23}
# Sports tracked H2H-only: their totals are set-based (volleyball ~3.5-5.5) and,
# unlike other sports, Pinnacle doesn't flag a main total line on them, so the
# main-total isolation below can't reliably pick one - skip totals entirely.
H2H_ONLY_SPORTS = {"volley"}
TOURNAMENT_CHUNK_SIZE = 5
_BOOKMAKER_CHUNK_LIMITS = {"betfair-ex": 3}
_MIN_REQUEST_INTERVAL = 1.05
_MAX_RETRIES = 5

# The fixture list (which matches are in the window) changes slowly, but ODDS
# change scan to scan. Cache /fixtures per sport for this long and re-fetch odds
# every scan, so the quota goes to fresh prices instead of re-reading a schedule
# that hasn't changed. The TTL must be well ABOVE the scan interval: at the old
# 600s with REFRESH_MINUTES=10 the entry was ~always expired by the next scan
# and every scan paid one /fixtures per sport. To stay covered while cached, the
# fetch reaches WINDOW + TTL + margin ahead, and each scan re-filters the cached
# list to the live window. Trade-off: a fixture first listed less than TTL
# before its window can appear late (fixtures are normally listed days ahead),
# and a start-time shift is seen up to TTL late (the alert-time freshness gate
# keeps that safe). 0 disables the cache.
FIXTURES_CACHE_TTL = float(os.environ.get("FIXTURES_CACHE_TTL", "1800"))
_FIXTURES_FETCH_MARGIN = 300  # seconds of extra horizon beyond WINDOW + TTL
# Once the quota is exhausted, further calls with the SAME key only burn time
# (1s pacing each) and return the same 429: skip them until the key changes
# (dashboard) or this long has passed (re-probe in case the quota reset).
QUOTA_RECHECK_SECONDS = 60 * 60

SHARP_BOOK = "pinnacle"
# Whole-match total-line band per sport, used to isolate the real main total
# from other markets that share the same "/0/totals" suffix:
# - tennis/basketball: the floor excludes per-set/quarter totals (~8-13 resp.
#   ~30-110), which sit well below the ~140-250 full-match total.
# - football: goals totals sit around 0.5-6.5. A fixture ALSO carries a
#   second, unrelated "/0/totals" market around 9-11 (almost certainly total
#   corners) that independently carries its own mainLine flag - and OddsPapi's
#   market order in the response is NOT stable between requests (confirmed by
#   probing the same live fixture twice), so without the upper bound here the
#   code would non-deterministically return corners instead of goals on some
#   scans. (lo, hi) with hi=None means no ceiling.
TOTAL_LINE_RANGE = {
    "football": (0.5, 8.0),
    # Whole-match goals totals; Pinnacle hockey mains sit ~4.5-6.5.
    "hockey": (3.5, 8.0),
}
DEFAULT_TOTAL_LINE_RANGE = (15.0, None)
_TOTALS_OUTCOME_RE = re.compile(r"^(\d+(?:\.\d+)?)/(over|under)$")

H2H_MARKET_NAME = "Match Winner"
TOTALS_MARKET_NAME = "Total"


def _to_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_epoch(value) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _single_book_odds(fixture: dict) -> dict | None:
    return next(iter((fixture.get("bookmakerOdds") or {}).values()), None)


def _is_real_event(fx: dict) -> bool:
    """Exclude simulated-reality / virtual events: Pinnacle never prices them."""
    text = f"{fx.get('categoryName') or ''} {fx.get('tournamentName') or ''}".lower()
    return not ("simulated" in text or "virtual" in text or "srl " in text)


_NOT_SENIOR = re.compile(r"\b(women|u\d\d|youth|primavera|reserves?|amateur)\b")


def _matches_whitelist(fx: dict, patterns) -> bool:
    """True if the fixture matches the whitelist. Patterns can be:
    - a plain lowercase substring, matched against tournamentName only
      (e.g. basketball's "nba");
    - a (category_or_None, name) 2-tuple: exact (trimmed, case-insensitive)
      tournamentName match, optionally scoped to a category substring — used
      for domestic top flights, so "Bundesliga" doesn't also match
      "2. Bundesliga" the way a substring would;
    - a (category_or_None, name_substring, "contains") 3-tuple: substring
      match instead of exact — used for UEFA cups, so it still catches
      qualifying-round variants like "UEFA Europa League Qualification";
    - a (category_or_None, name_prefix, "prefix") 3-tuple: the name starts
      with it — Italy's "Serie C" groups/playoffs, but not "Coppa Italia
      Serie C".
    The loose 3-tuple modes never match women's / youth / reserve editions
    ("UEFA Champions League Women", "Serie B Women", U19...): name those with
    an exact 2-tuple if wanted (volleyball does).
    - a (category, tournament_id) 2-tuple with an int id: the OddsPapi
      tournamentId (Sportradar's unique-tournament id, e.g. Ekstraklasa 202),
      still scoped to the category so a wrong id can't pull in another league.
    A None category means "any" (international/UEFA competitions).
    """
    if not patterns:
        return True
    name = (fx.get("tournamentName") or "").strip().lower()
    category = (fx.get("categoryName") or "").lower()
    for p in patterns:
        if isinstance(p, tuple):
            if len(p) == 3:
                cat_pat, name_pat, mode = p
                name_ok = (name.startswith(name_pat) if mode == "prefix" else name_pat in name)
                name_ok = name_ok and not _NOT_SENIOR.search(name)
            else:
                cat_pat, name_pat = p
                name_ok = (fx.get("tournamentId") == name_pat if isinstance(name_pat, int)
                           else name == name_pat)
            if name_ok and (cat_pat is None or cat_pat in category):
                return True
        elif p in name:
            return True
    return False


def _market_family(bookmaker_market_id: str) -> int:
    """Family segment of a market id like 'line/29/1980/.../0/moneyline' ->
    1980. The canonical match market always carries the lowest family id;
    higher ones are secondary variants (specials/simulated) that appear and
    disappear with unstable ordering between requests."""
    try:
        return int(bookmaker_market_id.split("/")[2])
    except (IndexError, ValueError):
        return float("inf")


def _pinnacle_h2h(book_odds: dict) -> dict | None:
    """Sharp moneyline prices. Returns {"home": price, "away": price} and,
    for sports with a draw (football's 1X2), also {"draw": price}. Tennis and
    basketball fixtures simply never carry a "draw" outcome, so this is a
    no-op for them.

    A fixture can expose several /0/moneyline markets at once (seen live on
    Premier League rounds: the true match odds family alongside a more
    balanced second one). Market order in the response is NOT stable, so
    picking the first one made consecutive scans compare prices from two
    different markets -> giant phantom "drops" (Hull 9.3 -> 1.8). Pick
    deterministically by lowest family id instead."""
    best: tuple[int, dict] | None = None
    for market in (book_odds.get("markets") or {}).values():
        if market.get("marketActive") is False:
            continue
        mid = market.get("bookmakerMarketId") or ""
        if not mid.endswith("/0/moneyline"):
            continue
        sides: dict[str, float] = {}
        for outcome in (market.get("outcomes") or {}).values():
            player = (outcome.get("players") or {}).get("0") or {}
            price = player.get("price")
            if price is None or player.get("active") is False:
                continue
            boid = player.get("bookmakerOutcomeId")
            if boid in ("home", "away", "draw"):
                sides[boid] = float(price)
        if "home" in sides and "away" in sides:
            fam = _market_family(mid)
            if best is None or fam < best[0]:
                best = (fam, sides)
    return best[1] if best else None


def _pinnacle_main_total(book_odds: dict, sport: str) -> dict | None:
    lo, hi = TOTAL_LINE_RANGE.get(sport, DEFAULT_TOTAL_LINE_RANGE)
    # Prefer the canonical (lowest-id) market family first, lowest main line
    # within it - same determinism rule as _pinnacle_h2h.
    best: tuple[int, float, dict] | None = None
    for market in (book_odds.get("markets") or {}).values():
        if market.get("marketActive") is False:
            continue
        # "/0/totals" = whole-event period: excludes tennis set totals and
        # basketball quarter/half totals (which use /1, /2, ...).
        mid = market.get("bookmakerMarketId") or ""
        if not mid.endswith("/0/totals"):
            continue
        sides: dict[str, dict] = {}
        is_main = False
        for outcome in (market.get("outcomes") or {}).values():
            player = (outcome.get("players") or {}).get("0") or {}
            price = player.get("price")
            if price is None or player.get("active") is False:
                continue
            m = _TOTALS_OUTCOME_RE.match(player.get("bookmakerOutcomeId") or "")
            if not m:
                continue
            line = float(m.group(1))
            if line < lo or (hi is not None and line > hi):
                continue
            if player.get("mainLine"):
                is_main = True
            sides[m.group(2)] = {"price": float(price), "line": line}
        if is_main and "over" in sides and "under" in sides:
            cand = {"line": sides["over"]["line"],
                    "over_price": sides["over"]["price"],
                    "under_price": sides["under"]["price"]}
            fam = _market_family(mid)
            rank = (fam, cand["line"])
            if best is None or rank < (best[0], best[1]):
                best = (fam, cand["line"], cand)
    return best[2] if best else None


class OddsPapiClient:
    name = "oddspapi"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("ODDSPAPI_KEY")
        self.use_mock = os.environ.get("USE_MOCK_DATA", "false").lower() == "true"
        self._client = httpx.AsyncClient(timeout=30.0)
        self._next_request_at = 0.0
        self.requests_remaining: int | None = None  # OddsPapi has no quota header
        self.quota_exhausted = False
        self.ip_blocked = False
        # Key + time the quota ran out, for the skip-until-new-key short-circuit.
        self._exhausted_key: str | None = None
        self._exhausted_at = 0.0
        # sportId -> (monotonic fetch time, fixtures list) for the /fixtures cache.
        self._fixtures_cache: dict[int, tuple[float, list[dict]]] = {}

    async def close(self):
        await self._client.aclose()

    async def _pace(self):
        wait = self._next_request_at - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._next_request_at = time.monotonic() + _MIN_REQUEST_INTERVAL

    def _mark_exhausted(self):
        self.quota_exhausted = True
        self._exhausted_key = self.api_key
        self._exhausted_at = time.monotonic()

    async def _get(self, path: str, params: dict) -> Any:
        if not self.api_key:
            raise RuntimeError("OddsPapi key not configured (ODDSPAPI_KEY)")
        if (self.quota_exhausted and self.api_key == self._exhausted_key
                and time.monotonic() - self._exhausted_at < QUOTA_RECHECK_SECONDS):
            raise RuntimeError("OddsPapi quota exhausted - skipped until a new key is set")
        params = {**params, "apiKey": self.api_key}
        url = f"{BASE_URL}{path}"
        for attempt in range(_MAX_RETRIES + 1):
            await self._pace()
            resp = await self._client.get(url, params=params)
            if resp.status_code == 403:
                # Bare 403 (invalid keys get a clean 401 INVALID_API_KEY):
                # OddsPapi is blocking this server's IP. Key rotation can't
                # fix an IP block, so surface it distinctly.
                self.ip_blocked = True
                raise RuntimeError(
                    f"OddsPapi returned 403 Forbidden on {path} - the server "
                    f"IP appears to be blocked (not a key problem)")
            if resp.status_code == 429:
                # 429 is used both for transient rate limiting (RATE_LIMITED,
                # retry) and for the permanent monthly quota (REQUEST_LIMIT_
                # EXCEEDED, do not retry).
                try:
                    code = (resp.json().get("error") or {}).get("code")
                except Exception:
                    code = None
                if code == "REQUEST_LIMIT_EXCEEDED":
                    self._mark_exhausted()
                    raise RuntimeError(f"OddsPapi quota exhausted on {path}: request limit reached")
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(self._retry_delay(resp))
                    continue
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and "error" in data:
                err = data["error"] or {}
                if err.get("code") == "REQUEST_LIMIT_EXCEEDED":
                    self._mark_exhausted()
                raise RuntimeError(f"OddsPapi v4 error on {path}: "
                                   f"{err.get('message')} ({err.get('code')})")
            self.quota_exhausted = False
            self.ip_blocked = False
            return data
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _retry_delay(resp: httpx.Response) -> float:
        try:
            retry_ms = (resp.json().get("error") or {}).get("retryMs")
            if retry_ms:
                return float(retry_ms) / 1000.0 + 0.1
        except Exception:
            pass
        return 1.1

    async def get_fixtures(self, start_from_epoch: int, start_to_epoch: int,
                           sport_id: int = TENNIS_SPORT_ID) -> list[dict]:
        try:
            data = await self._get("/fixtures", {
                "sportId": sport_id,
                "from": _to_iso(start_from_epoch),
                "to": _to_iso(start_to_epoch),
            })
        except httpx.HTTPStatusError as e:
            # The API 404s when the window contains no fixtures at all, which
            # is normal for sparse sports/off-season - not an error.
            if e.response.status_code == 404:
                return []
            raise
        return data if isinstance(data, list) else []

    async def _get_fixtures_cached(self, sport_id: int, fetch_from: int,
                                   fetch_to: int) -> list[dict]:
        """/fixtures with a per-sport time cache. Returns the (possibly cached)
        fixture list; the caller re-applies its live-window filter, so a slightly
        stale list is fine. On a miss, fetches the wider [fetch_from, fetch_to]
        horizon so it stays covered until the TTL expires."""
        if FIXTURES_CACHE_TTL <= 0:
            return await self.get_fixtures(fetch_from, fetch_to, sport_id)
        now = time.monotonic()
        cached = self._fixtures_cache.get(sport_id)
        if cached is not None and now - cached[0] < FIXTURES_CACHE_TTL:
            return cached[1]
        data = await self.get_fixtures(fetch_from, fetch_to, sport_id)
        self._fixtures_cache[sport_id] = (now, data)
        return data

    async def get_odds_by_tournaments(self, bookmaker: str, tournament_ids: list[int],
                                      chunk_size: int = TOURNAMENT_CHUNK_SIZE) -> list[dict]:
        if not tournament_ids:
            return []
        chunk_size = min(chunk_size, _BOOKMAKER_CHUNK_LIMITS.get(bookmaker, chunk_size))
        fixtures: list[dict] = []
        for i in range(0, len(tournament_ids), chunk_size):
            chunk = tournament_ids[i:i + chunk_size]
            try:
                data = await self._get("/odds-by-tournaments", {
                    "bookmaker": bookmaker,
                    "tournamentIds": ",".join(str(t) for t in chunk),
                })
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    continue
                raise
            if isinstance(data, list):
                fixtures.extend(data)
        return fixtures

    async def get_pinnacle_matches(self, sport: str, start_epoch: int, end_epoch: int,
                                   tournament_filter=None) -> list[dict]:
        """Normalized Pinnacle matches (H2H + main total) for a sport in the window.

        tournament_filter: optional list of lowercase substrings; only tournaments
        whose name contains one are kept (e.g. ["nba", "wnba", "eurobasket"]).
        """
        if self.use_mock:
            return mock_data.build_mock_pinnacle_matches(sport, start_epoch, end_epoch)

        sport_id = SPORT_IDS.get(sport, TENNIS_SPORT_ID)
        window: list[dict] = []
        # Fetch (and cache) fixtures reaching past the live window so the cached
        # list still covers it as the clock advances during the TTL; the loop
        # below re-filters to the caller's exact [start_epoch, end_epoch].
        fetch_to = end_epoch + int(FIXTURES_CACHE_TTL) + _FIXTURES_FETCH_MARGIN
        for fx in await self._get_fixtures_cached(sport_id, start_epoch, fetch_to):
            if not _is_real_event(fx):
                continue
            # hasOdds comes from the (up to TTL old) cached list, and Pinnacle
            # opens some markets only near start (volleyball) - so for curated
            # whitelisted competitions don't trust a stale "no odds" and let the
            # live odds call decide. Open sports (tennis/hockey, huge calendars)
            # keep the filter so odds-less minor events don't cost extra calls.
            if not fx.get("hasOdds") and not tournament_filter:
                continue
            # statusId (id-feed only): 0=prelive, 1=live, 2=ended. The pn
            # (same-day) feed never sets it - those are handled downstream
            # by the oscillation detector in the monitor.
            if fx.get("statusId") in (1, 2):
                continue
            if not _matches_whitelist(fx, tournament_filter):
                continue
            st = _iso_epoch(fx.get("startTime"))
            if st is None or not (start_epoch < st <= end_epoch):
                continue
            fx["_startEpoch"] = st
            window.append(fx)

        ids = sorted({fx["tournamentId"] for fx in window})
        pin = await self.get_odds_by_tournaments(SHARP_BOOK, ids)
        pin_by_id = {f["fixtureId"]: f for f in pin}

        out: list[dict] = []
        for fx in window:
            pf = pin_by_id.get(fx["fixtureId"])
            book = _single_book_odds(pf) if pf else None
            if not book or book.get("suspended"):
                continue
            p1 = fx.get("participant1Name") or "1"
            p2 = fx.get("participant2Name") or "2"
            selections: list[dict] = []
            h2h = _pinnacle_h2h(book)
            if h2h:
                selections.append({"market_key": "h2h", "market_name": H2H_MARKET_NAME,
                                   "outcome": "home", "point": None, "label": p1,
                                   "price": h2h["home"]})
                selections.append({"market_key": "h2h", "market_name": H2H_MARKET_NAME,
                                   "outcome": "away", "point": None, "label": p2,
                                   "price": h2h["away"]})
                if "draw" in h2h:
                    selections.append({"market_key": "h2h", "market_name": H2H_MARKET_NAME,
                                       "outcome": "draw", "point": None, "label": "Pareggio",
                                       "price": h2h["draw"]})
            total = None if sport in H2H_ONLY_SPORTS else _pinnacle_main_total(book, sport)
            if total:
                selections.append({"market_key": "totals", "market_name": TOTALS_MARKET_NAME,
                                   "outcome": "Over", "point": total["line"],
                                   "label": f"Over {total['line']}", "price": total["over_price"]})
                selections.append({"market_key": "totals", "market_name": TOTALS_MARKET_NAME,
                                   "outcome": "Under", "point": total["line"],
                                   "label": f"Under {total['line']}", "price": total["under_price"]})
            if selections:
                out.append({
                    "match_id": fx["fixtureId"],
                    "tournament_id": fx["tournamentId"],
                    "tournament": fx.get("tournamentName"),
                    "player1": p1,
                    "player2": p2,
                    "start_epoch": fx["_startEpoch"],
                    "selections": selections,
                })
        return out

"""Tennis Pinnacle line-drop monitor - provider-agnostic core.

Tracks Pinnacle (sharp) prices on the Match Winner (H2H) and Total Games markets
for tennis matches starting soon, and fires a Telegram alert when a price drops
by more than the configured threshold between two scans (a "steam" move).

The odds source is pluggable: `provider` selects between The Odds API
(major tournaments, clean data, credit-based) and OddsPapi (full calendar incl.
Challenger/ITF). Each provider client returns the same normalized shape via
get_pinnacle_matches(); everything below is provider-agnostic.
"""
from __future__ import annotations

import asyncio
import html
import statistics
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo import UpdateOne

from theoddsapi_client import TheOddsApiClient
from oddspapi_client import OddsPapiClient
from propline_client import PropLineClient
from propline_odds_client import (EXTRA_FOOTBALL, PropLineOddsClient,
                                  SUPPORTED_SPORTS as PROPLINE_GAME_SPORTS)
from propline_client import _book_label as pl_book_label
from money_flow import MoneyFlow
from racing import Racing
from telegram_client import TelegramClient
from key_rotation import generate_oddspapi_key, KeyRotationError
import prediction_markets as pmk
from prediction_markets import PredictionMarketsClient

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60 * 60
# Football (game lines and player props) is tracked from 90 minutes out: its
# prices move when the official line-ups come out, often before the last hour.
FOOTBALL_WINDOW_SECONDS = int(os.environ.get("FOOTBALL_WINDOW_MINUTES", "90")) * 60
FOOTBALL_SPORTS = {"football", "props_seriea", "props_epl", "props_ucl", "props_uel", "props_uecl", "props_unl"}
# Ignore matches about to start: leaves time to act and avoids tracking/alerting
# a match that will have kicked off by the time you see it. 90s proved too tight
# (a rate-limited scan + Telegram delivery can outlast it, and providers lag/shift
# start times), so default to a 5-minute lead. Tunable via MIN_LEAD_SECONDS.
MIN_LEAD_SECONDS = int(os.environ.get("MIN_LEAD_SECONDS", "300"))
DEFAULT_DROP_THRESHOLD = 0.05
MAX_BASELINE_AGE_SECONDS = 30 * 60
LINE_STATE_TTL_SECONDS = 6 * 60 * 60
# The scans collection is a write-only audit log; auto-expire it so the fast
# prediction-market loop (a doc/minute) can't grow it without bound.
SCANS_TTL_SECONDS = 7 * 24 * 60 * 60
# Whale monitor: rebuild the (large, slow-changing) conditionId->sport map at
# most this often; the whale trade feed itself is polled every scan. Game
# markets are listed days ahead, so 30 min loses nothing and keeps the (fully
# paginated, ~30-request) rebuild off most polls.
WHALE_CONDMAP_TTL_SECONDS = 30 * 60
# Ignore whale trades older than this when they first show up in the feed.
WHALE_MAX_AGE_SECONDS = 15 * 60
# Follow-up fills by the same wallet/market/side within this window update the
# original whale alert instead of sending a new one.
WHALE_AGG_SECONDS = 15 * 60
# Multi-book steam rule for sportsbook props (PropLine): no single book is
# measurably sharper than the market on props (PropLine accuracy report, NBA:
# every book "in line" with the consensus), so a lone book's move is not a
# signal. A prop line alerts when at least PROPS_STEAM_MIN_BOOKS leader books
# (below) have each shortened it by >= the props drop threshold since they
# started being tracked, or when one leader has and is clearly ahead of the
# rest of the market (first mover, below). The threshold is the dashboard
# "props" slider (props_drop_threshold); PROPS_STEAM_BOOK_MOVE only seeds its
# default.
PROPS_STEAM_MIN_BOOKS = int(os.environ.get("PROPS_STEAM_MIN_BOOKS", "2"))
# "Leader" books for props: the ones "in line" with the market in PropLine's
# accuracy report (NBA, 120 d: Novig +5.9, FanDuel -0.3, DraftKings -0.4,
# Pinnacle -2.9, Bovada -2.9 bp). A props alert fires as soon as
# PROPS_STEAM_MIN_BOOKS of THESE have moved - without waiting for the median of
# every book, which only moves once about half the market (soft books
# included) has already repriced. Books that trail the market (Fanatics,
# 1xBet, Kalshi, Courtside) or share a feed (the Kambi group) are still shown
# but never count toward the trigger. Bovada matters for the Premier League:
# FanDuel prices few EPL props, DraftKings + Bovada cover nearly all of them.
PROPS_LEADER_BOOKS = set(
    b.strip() for b in os.environ.get(
        "PROPS_LEADER_BOOKS", "pinnacle,novig,fanduel,draftkings,bovada").split(",") if b.strip())
# First-mover trigger: waiting for a SECOND leader cost ~9 min on the NBA
# (median gap between the 1st and 2nd leader repricing a line, PropLine
# last_change_at), by which time the soft books had often followed too. So a
# single leader also alerts once it has moved by the props threshold AND its
# new price is at least PROPS_FIRST_MOVER_GAP x threshold below the median of
# the other books quoting the line (at least PROPS_FIRST_MOVER_MIN_OTHERS of
# them), having been within the same margin of the others' opening median
# before the move: it is ahead of the market, not a stale outlier correcting.
# Bovada is left out of this single-book path: on a recorded NBA slate it
# repriced a batch of stale lines (2.15 -> 1.80 with the market at ~1.90) and
# no other book followed - 9 of 9 lone-Bovada triggers were noise. It still
# counts toward the 2-leader rule (the Premier League needs it). Novig is left
# out too (2026-11-18): lone-Novig alerts won 13 of 31 NBA props against 19
# expected (-19% ROI at the books still unmoved; FanDuel -8%, DraftKings -3%),
# typically an exchange price ~4% above the market falling back. Moving WITH
# other books it is as good as the rest, so it stays a leader.
PROPS_FIRST_MOVER_BOOKS = set(
    b.strip() for b in os.environ.get(
        "PROPS_FIRST_MOVER_BOOKS", "pinnacle,fanduel,draftkings").split(",") if b.strip())
# Markets that always need PROPS_STEAM_MIN_BOOKS leaders. The double-double
# sells at 3.00-5.00, where the % threshold is a far smaller probability move
# (3.70 -> 3.40 is -8% but +2.4 points; 1.91 -> 1.75 is +5): the first 10
# settled alerts, all from lone-book moves, all lost.
PROPS_TWO_LEADER_MARKETS = {"player_double_double"}
PROPS_FIRST_MOVER_GAP = float(os.environ.get("PROPS_FIRST_MOVER_GAP", "0.5"))
PROPS_FIRST_MOVER_MIN_OTHERS = int(os.environ.get("PROPS_FIRST_MOVER_MIN_OTHERS", "2"))
# Player-prop sports (sportsbook via PropLine and Polymarket). On these only the
# OVER side can alert: Italian books don't price player-prop Unders, so an
# Under move isn't actionable. Unders are still tracked - they show up as the
# sibling price ("Altre quote") in the Over's alert.
PROP_SPORT_KEYS = {"nba_props", "props_nba", "props_seriea", "props_epl", "props_ucl", "props_uel",
                   "props_uecl", "props_unl"}
# Anti-spam for sportsbook props (measured on the live alerts: 33 -> 12):
# - a line that already alerted re-alerts only when the consensus makes a NEW
#   low at least one props threshold below the price of its last alert (books
#   drifting in and out of the move used to re-fire the same line);
# - lines of the same player moving in the same scan go out as ONE message;
# - after an alert on a player, his OTHER lines stay quiet for this long (a
#   line making a new low still gets through).
PROPS_PLAYER_COOLDOWN = int(os.environ.get("PROPS_PLAYER_COOLDOWN", str(30 * 60)))
PROPS_STEAM_BOOK_MOVE = float(os.environ.get("PROPS_STEAM_BOOK_MOVE", "0.08"))
# Dense pre-tip window for NBA props: starting lineups are out 30 minutes
# before tip-off and the books reprice in 1-2 minutes (Jaren Jackson Jr.
# rebounds 2.04 -> 1.59 in ONE 60s tick, 24 min before tip). Between
# PROPS_DENSE_FROM and PROPS_DENSE_TO minutes before a tip, NBA props are
# polled every PROPS_DENSE_SECONDS instead of every minute (~+40 PropLine
# requests per tip-off slot). Skipped while the props key has fewer than
# PROPS_DENSE_RESERVE requests left today.
PROPS_DENSE_SECONDS = int(os.environ.get("PROPS_DENSE_SECONDS", "20"))
PROPS_DENSE_FROM = int(os.environ.get("PROPS_DENSE_FROM", "35"))
PROPS_DENSE_TO = int(os.environ.get("PROPS_DENSE_TO", "15"))
PROPS_DENSE_RESERVE = int(os.environ.get("PROPS_DENSE_RESERVE", "150"))
# Drop alerts are sent before the cross-checks; the cross-checks then have this
# long to come back and be edited into the message.
ALERT_CONTEXT_TIMEOUT = 20

# Minimum time between auto key-rotation attempts, so a broken generator
# (site down, signup captcha...) doesn't get hammered every scan.
ROTATION_COOLDOWN_SECONDS = 5 * 60

# Tennis, basketball and football all run on OddsPapi (full calendar). The Odds
# API stays available as a switchable provider (and is still used for the
# football best-Italian-price / Betfair cross-check), but is no longer the
# default odds source for any sport.
DEFAULT_PROVIDER = "oddspapi"

# Basketball is tracked only on OddsPapi (the provider with basketball parsing),
# restricted to these competitions. Plain strings are tournament-name substrings
# (case-insensitive): NBA + NBA Summer League + WNBA + EuroBasket. The EuroLeague
# is an EXACT match (2-tuple, see FOOTBALL_WHITELIST_ODDSPAPI) so it doesn't also
# pull in "Euroleague Women" / "Euroleague SuperCup". Names verified live against
# GET /v4/tournaments?sportId=11 ("Euroleague", id 138). Edit to taste.
BASKETBALL_WHITELIST = ["nba", "wnba", "eurobasket", ("international", "euroleague")]

# Hockey runs on OddsPapi. Left open (None): the hockey calendar is small
# enough (even in-season a 1h window sees a handful of leagues) and Pinnacle
# prices it densely, including minor leagues. Restrict with exact 2-tuples
# like football if the off-season friendlies get noisy.
HOCKEY_WHITELIST = None

# Volleyball runs on OddsPapi, H2H-only (see H2H_ONLY_SPORTS in
# oddspapi_client.py). The worldwide calendar is huge (289 tournaments) and
# mostly leagues no Italian book prices, so - like football - restrict to the
# competitions Italian soft books actually cover: the domestic top flights +
# cup, the CEV club cups, and the senior national-team events (men & women).
# Names verified live against GET /v4/tournaments?sportId=23. Exact 2-tuple
# matches (optionally category-scoped) to avoid pulling age-group / continental
# / qualification variants that share a word.
VOLLEY_WHITELIST_ODDSPAPI = [
    ("italy", "superlega"),
    ("italy", "coppa italia superlega"),
    ("italy", "serie a1 women"),
    ("international", "champions league"),          # men CEV Champions League
    ("international", "cev champions league, women"),
    ("international", "cev cup"),
    ("international", "cev cup, women"),
    ("international", "fivb world championship"),
    ("international", "fivb world championship women"),
    ("international", "nations league"),            # VNL men
    ("international", "nations league, women"),      # VNL women
    ("international", "european championship"),      # EuroVolley men
    ("international", "cev eurovolley, women"),       # EuroVolley women
    ("international", "olympic tournament"),
    ("international", "olympic tournament women"),
    ("international", "world cup"),
    ("international", "world cup women"),
]

# Football whitelist for OddsPapi (worldwide calendar, so plain substrings
# would false-match: "bundesliga" also sits inside "2. Bundesliga", "laliga"
# inside "LaLiga2", etc). Domestic top flights use EXACT tournament-name
# matches (2-tuples); UEFA cups use substring matches (3-tuples, trailing
# "contains") so qualifying-round variants like "UEFA Europa League
# Qualification" are still caught. Edit to taste — check real names via
# GET /v4/tournaments?sportId=10 since OddsPapi's exact spelling may differ.
FOOTBALL_WHITELIST_ODDSPAPI = [
    ("england", "premier league"),
    ("spain", "laliga"),
    ("spain", "la liga"),
    ("italy", "serie a"),
    ("italy", "coppa italia"),  # exact match: excludes "Coppa Italia Serie C"
    # added 2026-11-29 (Pinnacle + Italian books): English second tier, German
    # cup, Turkish top flight. Exact names, so no Championship of other nations.
    ("england", "championship"),
    ("germany", "dfb pokal"),
    ("turk", "super lig"),
    # Italian second and third tier: "Serie B" (+ its playoffs) and every
    # "Serie C" group / playoff round. Prefix match, so not "Coppa Italia
    # Serie C"; women's / Primavera editions never match (_NOT_SENIOR).
    ("italy", "serie b", "prefix"),
    ("italy", "serie c", "prefix"),
    ("germany", "bundesliga"),
    ("france", "ligue 1"),
    ("netherlands", "eredivisie"),  # exact match: excludes "Eredivisie SRL" (virtual)
    ("portugal", "liga portugal"),  # exact match: excludes "Liga Portugal 2"/"3"
    # Brazil + Argentina top flight only. Names verified live against
    # /v4/tournaments?sportId=10. Exact matches exclude the many lower/state
    # divisions ("Brasileiro Serie B/C/D", state leagues) and the Argentine
    # "Copa de la Liga" cup.
    ("brazil", "brasileiro serie a"),   # Brasileirao Serie A (id 325)
    ("argentina", "liga profesional"),  # Liga Profesional (id 155)
    # Liga MX runs as two split-season tournaments; excludes "Liga de Expansion
    # MX" (2nd tier) and "Liga Premier" (lower).
    ("mexico", "liga mx, apertura"),    # Liga MX Apertura (id 27464)
    ("mexico", "liga mx, clausura"),    # Liga MX Clausura (id 27466)
    # National teams: UEFA Nations League (id 23755). Exact match excludes
    # "UEFA Nations League, Women", the "... SRL" simulated feed and CONCACAF's.
    ("international", "uefa nations league"),
    # UEFA club cups incl. qualifying rounds. "uefa" keeps out the AFC / CAF /
    # CONCACAF Champions Leagues; women's editions never match (_NOT_SENIOR).
    (None, "uefa champions league", "contains"),
    (None, "uefa europa league", "contains"),
    (None, "uefa conference league", "contains"),
    # Friendlies (club, U19/U20, national teams) were dropped on 2026-10-31 at
    # the user's request: minor sides, books barely price them.
]

# Eastern-European top flights (added 2026-12-18), read from OddsPapi ONLY,
# also while PropLine serves the other game lines (PropLine has none of
# them). Each league: its OddsPapi tournamentId (= Sportradar unique id;
# all ids verified on /v4/tournaments?sportId=10, 2026-12-18) plus exact-name
# fallbacks, all scoped to the country. No settlement: PropLine has no
# scores for them (results stay "n/d", like Serie C).
FOOTBALL_EAST_ODDSPAPI = [
    ("poland", 202), ("poland", "ekstraklasa"), ("poland", "pko bp ekstraklasa"),
    ("czech", 172), ("czech", "1. liga"), ("czech", "chance liga"), ("czech", "first league"),
    ("croatia", 170), ("croatia", "hnl"), ("croatia", "1. hnl"), ("croatia", "supersport hnl"),
    ("serbia", 210), ("serbia", "superliga"), ("serbia", "super liga"),
    ("serbia", "mozzart bet superliga"),
    ("romania", 152), ("romania", "superliga"), ("romania", "liga i"), ("romania", "liga 1"),
    ("ukraine", 218), ("ukraine", "premier league"), ("ukraine", "premier liga"),
    ("israel", 266), ("israel", "premier league"), ("israel", "ligat ha'al"),
    ("cyprus", 171), ("cyprus", "1. division"), ("cyprus", "1st division"), ("cyprus", "first division"),
    ("cyprus", "cyprus league"), ("cyprus", "cyta championship"),
    ("bulgaria", 247), ("bulgaria", "parva liga"), ("bulgaria", "first league"),
    ("bulgaria", "efbet liga"),
    ("slovakia", 211), ("slovakia", "nike liga"), ("slovakia", "niké liga"),
    ("slovakia", "superliga"), ("slovakia", "1. liga"),
]

# Football on The Odds API uses a fixed sport-key whitelist instead
# (FOOTBALL_LEAGUE_KEYS in theoddsapi_client.py), so no name-based filter here.

SPORT_META = {
    "tennis": {"label": "Tennis", "emoji": "🎾"},
    "basketball": {"label": "Basket", "emoji": "🏀"},
    "football": {"label": "Calcio", "emoji": "⚽"},
    "hockey": {"label": "Hockey", "emoji": "🏒"},
    "nfl": {"label": "NFL", "emoji": "🏈"},
    "darts": {"label": "Freccette", "emoji": "🎯"},
    "volley": {"label": "Volley", "emoji": "🏐"},
    "f1": {"label": "Formula 1", "emoji": "🏎️"},
    "mlb": {"label": "MLB", "emoji": "⚾"},
    "nba_props": {"label": "NBA Props", "emoji": "🏀"},
    "props_nba": {"label": "NBA Props (book)", "emoji": "🏀"},
    "props_seriea": {"label": "Serie A Props", "emoji": "⚽"},
    "props_epl": {"label": "Premier League Props", "emoji": "⚽"},
    "props_ucl": {"label": "Champions League Props", "emoji": "⚽"},
    "props_uel": {"label": "Europa League Props", "emoji": "⚽"},
    "props_uecl": {"label": "Conference League Props", "emoji": "⚽"},
    "props_unl": {"label": "Nations League Props", "emoji": "⚽"},
    "outright": {"label": "Outright", "emoji": "🏆"},
}

# Sports sourced from keyless prediction markets: tracked on the fast loop
# (scanned every F1_REFRESH_SECONDS instead of every REFRESH_MINUTES). They use
# the same 60-minute pre-match window as every other sport.
# Limited to F1 and MLB (baseball); UFC was dropped as no Italian book prices it.
PREDICTION_SPORTS = ("f1", "mlb", "nba_props")
# Everything the fast (60s) loop scans: the keyless prediction sports plus the
# NBA book props from PropLine, whose client only spends a request while a game
# is inside the window (one bulk call covers the whole slate).
# Game-line sports that also ride the fast loop, but only while PropLine serves
# them (its client throttles them back when its daily quota runs low); on
# OddsPapi (250 requests per key in all) they stay on the main scan.
FAST_IF_PROPLINE = ("basketball",)
FAST_LOOP_SPORTS = PREDICTION_SPORTS + ("props_nba", "props_seriea", "props_epl",
                                         "props_ucl", "props_uel", "props_uecl", "props_unl",
                                         "darts") + FAST_IF_PROPLINE
# The selectable tennis/football odds providers (the other clients are
# sport-specific and must never be chosen there).
ODDS_PROVIDERS = ("theoddsapi", "oddspapi")
# Where the Pinnacle game lines (h2h + main total) come from for everything
# that would otherwise use OddsPapi: OddsPapi itself, or PropLine with its own
# key (propline_odds_client.py). Switchable from the dashboard; the env var is
# only the initial value. PropLine takes over only once its key is set (until
# then OddsPapi keeps the sports covered). PropLine has no Italy-filterable
# volleyball, so volleyball pauses while PropLine serves the game lines.
GAME_LINE_SOURCES = ("oddspapi", "propline")
DEFAULT_GAME_LINE_SOURCE = os.environ.get("GAME_LINE_SOURCE", "propline")

# Outright (tournament-winner / award) markets on Polymarket, tracked on the
# MAIN scan loop and - unlike everything else - with NO 60-minute window: an
# outright is followed for its whole life, from when the market opens until it
# closes/resolves (months). Each entry pins a Polymarket tag (`tag`) and, when
# the tag is broad, a lowercase title substring (`title`) to select the right
# event; the contender list is built from that event's 'Will <X> win ...?'
# sub-markets. Restricted to competitions Italian books price. Edit to taste;
# names/tags verified live against the Polymarket Gamma API.
OUTRIGHT_MARKETS = [
    {"emoji": "⚽", "tag": "champions-league", "title": "champion"},
    {"emoji": "⚽", "tag": "epl", "title": "champion"},
    {"emoji": "⚽", "tag": "la-liga", "title": "champion"},
    {"emoji": "⚽", "tag": "serie-a", "title": "champion"},
    {"emoji": "⚽", "tag": "ligue-1", "title": "champion"},
    {"emoji": "🏆", "tag": "awards", "title": "ballon"},   # Pallone d'Oro
    {"emoji": "🎾", "tag": "tennis", "title": "winner"},    # Slam winners
    # Golf: the tag pulls in thin minor tours (LPGA/DP World secondary events)
    # that flooded alerts - require a deeper book so only majors + flagship
    # events (Tour Championship, majors) survive.
    {"emoji": "⛳", "tag": "golf", "title": "winner", "min_liquidity": 250_000},
]
# Outrights move over weeks, so re-fetching them every main scan is wasteful and
# adds intraday noise. Refresh them at most this often; in between, the previous
# outright snapshot is carried forward unchanged. Tunable via env.
OUTRIGHT_REFRESH_SECONDS = int(os.environ.get("OUTRIGHT_REFRESH_SECONDS", str(30 * 60)))

PROVIDER_LABELS = {"theoddsapi": "The Odds API", "oddspapi": "OddsPapi",
                   "propline": "PropLine", "propline_odds": "PropLine (quote Pinnacle)"}

# F1 multi-driver markets (race winner, podium, pole, sprint...) are shown as
# "<GP> · <market>" instead of "A vs B" - derived from the tracked list so a
# newly added F1 market is formatted right automatically.
_F1_MULTI_LABELS = {label for _, key, label in pmk.F1_EVENT_MARKETS if key != "h2h"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _line_key(provider: str, sport: str, match_id: Any, sel: dict) -> str:
    """Stable per-selection line_state document id. Kept in one place so the
    batched pre-fetch and the per-selection update below can never drift."""
    point_key = "" if sel.get("point") is None else sel["point"]
    return f"{provider}:{sport}:{match_id}:{sel['market_key']}:{sel['outcome']}:{point_key}"


def _parse_iso_epoch(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _steam_fields(sel: dict) -> dict:
    """Which books moved and which held on a props alert, stored on the alert
    so the signal can be graded book by book. Empty for non-steam alerts."""
    moves = sel.get("steam")
    if not moves:
        return {}
    return {
        "steam_moves": [{"book": m["book"], "from": round(m["from"], 3), "to": round(m["to"], 3),
                         "move": round(m["move"], 4), "leader": m["leader"]} for m in moves],
        "steam_flat": [{"book": f["book"], "price": round(f["price"], 3)}
                       for f in sel.get("steam_flat") or []],
    }


class TennisMonitor:
    def __init__(self, db, drop_threshold: float = DEFAULT_DROP_THRESHOLD):
        self.db = db
        self.telegram = TelegramClient()
        self.clients = {
            "theoddsapi": TheOddsApiClient(),
            "oddspapi": OddsPapiClient(),
            "prediction": PredictionMarketsClient(),
            "propline": PropLineClient(),
            "propline_odds": PropLineOddsClient(),
        }
        self.game_line_source = (DEFAULT_GAME_LINE_SOURCE
                                 if DEFAULT_GAME_LINE_SOURCE in GAME_LINE_SOURCES else "oddspapi")
        self.provider = DEFAULT_PROVIDER
        self.football_provider = "oddspapi"  # switch to "theoddsapi" later in-season
        # optional PropLine-only football leagues (ids of EXTRA_FOOTBALL), off by default
        self.football_extra_leagues: list[str] = []
        # Eastern-European top flights, always from OddsPapi (FOOTBALL_EAST_ODDSPAPI)
        self.football_east_enabled = True
        # Betfair money flow (Romania/Serbia/Croatia) via OddsPapi, own key
        self.money_flow = MoneyFlow(db, self.telegram)
        self.racing = Racing(db, self.telegram)
        self.drop_threshold = drop_threshold
        # Football has many more markets/books moving at once than tennis or
        # basketball, which was flooding alerts at the same 5% default -
        # independently configurable, defaults to the same value as tennis/basket.
        self.football_drop_threshold = drop_threshold
        # Sportsbook props (PropLine) steam threshold - per book AND consensus.
        self.props_drop_threshold = PROPS_STEAM_BOOK_MOVE
        self.tracking_enabled = True
        self.tennis_enabled = True
        self.basketball_enabled = True
        self.football_enabled = True
        self.hockey_enabled = True
        self.nfl_enabled = True
        self.darts_enabled = True
        self.volley_enabled = True
        self.f1_enabled = True
        self.mlb_enabled = True
        self.nba_props_enabled = True
        self.props_nba_enabled = True
        self.props_seriea_enabled = True
        self.props_epl_enabled = True
        self.props_ucl_enabled = True
        self.props_uel_enabled = True
        self.props_uecl_enabled = True
        self.props_unl_enabled = True
        self.outright_enabled = True
        self._last_outright_scan: datetime | None = None
        self.whale_enabled = True
        self.whale_min_usd = pmk.WHALE_MIN_USD  # env seed; dashboard-adjustable
        # tx hash -> None; a dict keeps insertion order so trimming keeps the
        # newest hashes (a set trimmed "arbitrarily" could re-alert recent ones).
        self._whale_seen: dict[str, None] = {}
        self._whale_aggs: dict[tuple, dict] = {}
        self._whale_baselined = False
        self._whale_condmap: dict[str, tuple] = {}
        self._whale_condmap_at: datetime | None = None
        # Main scan and fast (prediction-market) loop have separate locks: the
        # main OddsPapi scan is rate-limited to ~1 req/s and can run for tens of
        # seconds, and it must not hold up the fast loop. They never touch the
        # same sports (the main scan delegates `fast_loop_sports`), so their
        # line_state rows and snapshot fields are disjoint.
        self._lock = asyncio.Lock()
        self._fast_lock = asyncio.Lock()
        # Sports scanned by the fast loop (set by the server when it schedules
        # it); the main scan skips them instead of scanning them twice.
        self.fast_loop_sports: tuple[str, ...] = ()
        # Bound concurrent Telegram sends when several drops fire at once.
        self._send_sem = asyncio.Semaphore(4)
        # (sport, match_id, player key) -> epoch of the player's last props alert
        self._prop_player_alerted: dict[tuple, int] = {}
        self.last_scan_at: datetime | None = None
        self.last_scan_error: str | None = None
        self.last_scan_stats: dict[str, Any] = {}
        # Providers we've already sent a "quota exhausted" Telegram alert for,
        # so we don't re-alert on every scan while it stays exhausted.
        self._quota_alerted: set[str] = set()
        self._ipblock_alerted: set[str] = set()
        # Auto key-rotation state (OddsPapi only; The Odds API can't self-serve).
        self._last_rotation_attempt: datetime | None = None
        self.last_rotation_at: datetime | None = None
        self.last_rotation_error: str | None = None

    @property
    def client(self):
        return self.clients[self.game_provider(self.provider)]

    def game_provider(self, provider: str) -> str:
        """The client that actually serves a sport set to `provider`: OddsPapi
        is swapped for PropLine while PropLine is the game-line source AND
        its key is set - without a key OddsPapi keeps the sports covered."""
        if provider == "oddspapi" and self.game_lines_via_propline:
            return "propline_odds"
        return provider

    @property
    def game_lines_via_propline(self) -> bool:
        client = self.clients.get("propline_odds")
        return self.game_line_source == "propline" and bool(getattr(client, "api_key", None))

    async def close(self):
        for c in self.clients.values():
            await c.close()
        await self.money_flow.close()
        await self.racing.close()
        await self.telegram.close()

    async def load_settings(self):
        cfg = await self.db.settings.find_one({"_id": "config"})
        if cfg:
            self.drop_threshold = float(cfg.get("drop_threshold", self.drop_threshold))
            self.football_drop_threshold = float(
                cfg.get("football_drop_threshold", self.football_drop_threshold)
            )
            self.props_drop_threshold = float(
                cfg.get("props_drop_threshold", self.props_drop_threshold))
            if "tracking_enabled" in cfg:
                self.tracking_enabled = bool(cfg["tracking_enabled"])
            if "tennis_enabled" in cfg:
                self.tennis_enabled = bool(cfg["tennis_enabled"])
            if "basketball_enabled" in cfg:
                self.basketball_enabled = bool(cfg["basketball_enabled"])
            if "football_enabled" in cfg:
                self.football_enabled = bool(cfg["football_enabled"])
            if "hockey_enabled" in cfg:
                self.hockey_enabled = bool(cfg["hockey_enabled"])
            if "nfl_enabled" in cfg:
                self.nfl_enabled = bool(cfg["nfl_enabled"])
            if "darts_enabled" in cfg:
                self.darts_enabled = bool(cfg["darts_enabled"])
            if "volley_enabled" in cfg:
                self.volley_enabled = bool(cfg["volley_enabled"])
            if "f1_enabled" in cfg:
                self.f1_enabled = bool(cfg["f1_enabled"])
            if "mlb_enabled" in cfg:
                self.mlb_enabled = bool(cfg["mlb_enabled"])
            if "nba_props_enabled" in cfg:
                self.nba_props_enabled = bool(cfg["nba_props_enabled"])
            if "props_nba_enabled" in cfg:
                self.props_nba_enabled = bool(cfg["props_nba_enabled"])
            if "props_seriea_enabled" in cfg:
                self.props_seriea_enabled = bool(cfg["props_seriea_enabled"])
            if "props_epl_enabled" in cfg:
                self.props_epl_enabled = bool(cfg["props_epl_enabled"])
            if "props_ucl_enabled" in cfg:
                self.props_ucl_enabled = bool(cfg["props_ucl_enabled"])
            if "props_uel_enabled" in cfg:
                self.props_uel_enabled = bool(cfg["props_uel_enabled"])
            if "props_uecl_enabled" in cfg:
                self.props_uecl_enabled = bool(cfg["props_uecl_enabled"])
            if "props_unl_enabled" in cfg:
                self.props_unl_enabled = bool(cfg["props_unl_enabled"])
            if "outright_enabled" in cfg:
                self.outright_enabled = bool(cfg["outright_enabled"])
            if "whale_enabled" in cfg:
                self.whale_enabled = bool(cfg["whale_enabled"])
            if "whale_min_usd" in cfg:
                self.whale_min_usd = float(cfg["whale_min_usd"])
            if cfg.get("provider") in ODDS_PROVIDERS:
                self.provider = cfg["provider"]
            if cfg.get("football_provider") in ODDS_PROVIDERS:
                self.football_provider = cfg["football_provider"]
            if cfg.get("game_line_source") in GAME_LINE_SOURCES:
                self.game_line_source = cfg["game_line_source"]
            if "moneyflow_enabled" in cfg:
                self.money_flow.enabled = bool(cfg["moneyflow_enabled"])
            if cfg.get("moneyflow_api_key"):
                self.money_flow.api_key = cfg["moneyflow_api_key"]
            if "racing_enabled" in cfg:
                self.racing.enabled = bool(cfg["racing_enabled"])
            if cfg.get("racing_api_key"):
                self.racing.api_key = cfg["racing_api_key"]
            if "football_east_enabled" in cfg:
                self.football_east_enabled = bool(cfg["football_east_enabled"])
            if isinstance(cfg.get("football_extra_leagues"), list):
                self.football_extra_leagues = [i for i in cfg["football_extra_leagues"]
                                               if i in EXTRA_FOOTBALL]
            # OddsPapi key: a key stored here (set from the dashboard, or written
            # by auto-rotation) takes precedence and wins. The ODDSPAPI_KEY env
            # var, applied in the client's __init__, is only the initial seed used
            # until a key is saved to the DB - so you can rotate the key from the
            # dashboard (mobile included) without touching the host or redeploying.
            oddspapi_key = cfg.get("oddspapi_api_key")
            if oddspapi_key:
                self.clients["oddspapi"].api_key = oddspapi_key
            # Same precedence for The Odds API: a dashboard-saved key wins over
            # the THE_ODDS_API_KEY env var (which stays the initial seed).
            theoddsapi_key = cfg.get("theoddsapi_api_key")
            if theoddsapi_key:
                self.clients["theoddsapi"].api_key = theoddsapi_key
            propline_key = cfg.get("propline_api_key")
            if propline_key:
                self.clients["propline"].api_key = propline_key
            propline_odds_key = cfg.get("propline_odds_api_key")
            if propline_odds_key:
                self.clients["propline_odds"].api_key = propline_odds_key
            token = cfg.get("telegram_token")
            chat_id = cfg.get("telegram_chat_id")
            if token:
                self.telegram.token = token
            if chat_id:
                self.telegram.chat_id = chat_id

    async def ensure_indexes(self):
        """Create the indexes the hot paths rely on. Best-effort and
        idempotent (safe to call on every startup):
        - alerts.created_at desc: /api/alerts sorts on it;
        - line_state.updated_at: the end-of-scan stale-row prune range-deletes
          on it;
        - scans.created_at TTL: the scans audit log is write-only and, with the
          fast prediction-market loop, grows by ~1 doc/minute - expire it so it
          can't balloon unbounded.
        """
        try:
            await self.db.alerts.create_index([("created_at", -1)])
            await self.db.line_state.create_index("updated_at")
            await self.db.scans.create_index(
                "created_at", expireAfterSeconds=SCANS_TTL_SECONDS)
        except Exception:
            logger.exception("index creation failed (non-fatal)")

    async def save_settings(self, drop_threshold: float | None = None,
                            football_drop_threshold: float | None = None,
                            props_drop_threshold: float | None = None,
                            tracking_enabled: bool | None = None,
                            tennis_enabled: bool | None = None,
                            basketball_enabled: bool | None = None,
                            football_enabled: bool | None = None,
                            hockey_enabled: bool | None = None,
                            nfl_enabled: bool | None = None,
                            darts_enabled: bool | None = None,
                            volley_enabled: bool | None = None,
                            f1_enabled: bool | None = None,
                            mlb_enabled: bool | None = None,
                            nba_props_enabled: bool | None = None,
                            props_nba_enabled: bool | None = None,
                            props_seriea_enabled: bool | None = None,
                            props_epl_enabled: bool | None = None,
                            props_ucl_enabled: bool | None = None,
                            props_uel_enabled: bool | None = None,
                            props_uecl_enabled: bool | None = None,
                            props_unl_enabled: bool | None = None,
                            outright_enabled: bool | None = None,
                            whale_enabled: bool | None = None,
                            whale_min_usd: float | None = None,
                            provider: str | None = None,
                            football_provider: str | None = None,
                            game_line_source: str | None = None,
                            football_extra_leagues: list[str] | None = None,
                            football_east_enabled: bool | None = None,
                            moneyflow_enabled: bool | None = None,
                            moneyflow_api_key: str | None = None,
                            racing_enabled: bool | None = None,
                            racing_api_key: str | None = None,
                            telegram_token: str | None = None,
                            telegram_chat_id: str | None = None,
                            oddspapi_api_key: str | None = None,
                            theoddsapi_api_key: str | None = None,
                            propline_api_key: str | None = None,
                            propline_odds_api_key: str | None = None):
        update: dict[str, Any] = {}
        if drop_threshold is not None:
            self.drop_threshold = float(drop_threshold)
            update["drop_threshold"] = self.drop_threshold
        if football_drop_threshold is not None:
            self.football_drop_threshold = float(football_drop_threshold)
            update["football_drop_threshold"] = self.football_drop_threshold
        if props_drop_threshold is not None:
            self.props_drop_threshold = float(props_drop_threshold)
            update["props_drop_threshold"] = self.props_drop_threshold
        if tracking_enabled is not None:
            self.tracking_enabled = bool(tracking_enabled)
            update["tracking_enabled"] = self.tracking_enabled
        if tennis_enabled is not None:
            self.tennis_enabled = bool(tennis_enabled)
            update["tennis_enabled"] = self.tennis_enabled
        if basketball_enabled is not None:
            self.basketball_enabled = bool(basketball_enabled)
            update["basketball_enabled"] = self.basketball_enabled
        if football_enabled is not None:
            self.football_enabled = bool(football_enabled)
            update["football_enabled"] = self.football_enabled
        if hockey_enabled is not None:
            self.hockey_enabled = bool(hockey_enabled)
            update["hockey_enabled"] = self.hockey_enabled
        if nfl_enabled is not None:
            self.nfl_enabled = bool(nfl_enabled)
            update["nfl_enabled"] = self.nfl_enabled
        if darts_enabled is not None:
            self.darts_enabled = bool(darts_enabled)
            update["darts_enabled"] = self.darts_enabled
        if volley_enabled is not None:
            self.volley_enabled = bool(volley_enabled)
            update["volley_enabled"] = self.volley_enabled
        if f1_enabled is not None:
            self.f1_enabled = bool(f1_enabled)
            update["f1_enabled"] = self.f1_enabled
        if mlb_enabled is not None:
            self.mlb_enabled = bool(mlb_enabled)
            update["mlb_enabled"] = self.mlb_enabled
        if nba_props_enabled is not None:
            self.nba_props_enabled = bool(nba_props_enabled)
            update["nba_props_enabled"] = self.nba_props_enabled
        if props_nba_enabled is not None:
            self.props_nba_enabled = bool(props_nba_enabled)
            update["props_nba_enabled"] = self.props_nba_enabled
        if props_seriea_enabled is not None:
            self.props_seriea_enabled = bool(props_seriea_enabled)
            update["props_seriea_enabled"] = self.props_seriea_enabled
        if props_epl_enabled is not None:
            self.props_epl_enabled = bool(props_epl_enabled)
            update["props_epl_enabled"] = self.props_epl_enabled
        if props_ucl_enabled is not None:
            self.props_ucl_enabled = bool(props_ucl_enabled)
            update["props_ucl_enabled"] = self.props_ucl_enabled
        if props_uel_enabled is not None:
            self.props_uel_enabled = bool(props_uel_enabled)
            update["props_uel_enabled"] = self.props_uel_enabled
        if props_uecl_enabled is not None:
            self.props_uecl_enabled = bool(props_uecl_enabled)
            update["props_uecl_enabled"] = self.props_uecl_enabled
        if props_unl_enabled is not None:
            self.props_unl_enabled = bool(props_unl_enabled)
            update["props_unl_enabled"] = self.props_unl_enabled
        if outright_enabled is not None:
            self.outright_enabled = bool(outright_enabled)
            update["outright_enabled"] = self.outright_enabled
        if whale_enabled is not None:
            self.whale_enabled = bool(whale_enabled)
            update["whale_enabled"] = self.whale_enabled
        if whale_min_usd is not None:
            self.whale_min_usd = float(whale_min_usd)
            update["whale_min_usd"] = self.whale_min_usd
        if provider is not None:
            if provider not in ODDS_PROVIDERS:
                raise ValueError(f"unknown provider: {provider}")
            self.provider = provider
            update["provider"] = provider
        if football_provider is not None:
            if football_provider not in ODDS_PROVIDERS:
                raise ValueError(f"unknown football_provider: {football_provider}")
            self.football_provider = football_provider
            update["football_provider"] = football_provider
        if game_line_source is not None:
            if game_line_source not in GAME_LINE_SOURCES:
                raise ValueError(f"unknown game_line_source: {game_line_source}")
            self.game_line_source = game_line_source
            update["game_line_source"] = game_line_source
        if football_extra_leagues is not None:
            bad = [i for i in football_extra_leagues if i not in EXTRA_FOOTBALL]
            if bad:
                raise ValueError(f"unknown football league: {bad}")
            self.football_extra_leagues = [i for i in EXTRA_FOOTBALL if i in football_extra_leagues]
            update["football_extra_leagues"] = self.football_extra_leagues
        if football_east_enabled is not None:
            self.football_east_enabled = bool(football_east_enabled)
            update["football_east_enabled"] = self.football_east_enabled
        if moneyflow_enabled is not None:
            self.money_flow.enabled = bool(moneyflow_enabled)
            update["moneyflow_enabled"] = self.money_flow.enabled
        if moneyflow_api_key is not None:
            self.money_flow.api_key = moneyflow_api_key
            update["moneyflow_api_key"] = moneyflow_api_key
        if racing_enabled is not None:
            self.racing.enabled = bool(racing_enabled)
            update["racing_enabled"] = self.racing.enabled
        if racing_api_key is not None:
            self.racing.api_key = racing_api_key
            update["racing_api_key"] = racing_api_key
        if telegram_token is not None:
            self.telegram.token = telegram_token
            update["telegram_token"] = telegram_token
        if telegram_chat_id is not None:
            self.telegram.chat_id = telegram_chat_id
            update["telegram_chat_id"] = telegram_chat_id
        if oddspapi_api_key is not None:
            self.clients["oddspapi"].api_key = oddspapi_api_key
            self.clients["oddspapi"].quota_exhausted = False
            self._quota_alerted.discard("oddspapi")
            update["oddspapi_api_key"] = oddspapi_api_key
        if theoddsapi_api_key is not None:
            self.clients["theoddsapi"].api_key = theoddsapi_api_key
            self.clients["theoddsapi"].quota_exhausted = False
            self._quota_alerted.discard("theoddsapi")
            update["theoddsapi_api_key"] = theoddsapi_api_key
        if propline_api_key is not None:
            self.clients["propline"].api_key = propline_api_key
            self.clients["propline"].quota_exhausted = False
            self._quota_alerted.discard("propline")
            update["propline_api_key"] = propline_api_key
        if propline_odds_api_key is not None:
            self.clients["propline_odds"].api_key = propline_odds_api_key
            self.clients["propline_odds"].quota_exhausted = False
            self._quota_alerted.discard("propline_odds")
            update["propline_odds_api_key"] = propline_odds_api_key
        if update:
            await self.db.settings.update_one(
                {"_id": "config"}, {"$set": update}, upsert=True
            )

    async def set_tracking(self, enabled: bool) -> bool:
        await self.save_settings(tracking_enabled=enabled)
        return self.tracking_enabled

    async def set_provider(self, provider: str) -> str:
        await self.save_settings(provider=provider)
        return self.provider

    async def _maybe_rotate_oddspapi_key(self):
        """Swap in a freshly generated OddsPapi key when the current one's
        quota is exhausted. Cooldown-limited; notifies via Telegram on both
        success and (once per outage) failure so silent coverage loss is
        impossible. Disabled unless ODDSPAPI_AUTO_ROTATE=true: the automated
        signups from a datacenter IP are what got the original host blocked,
        so keys are changed by hand by default."""
        if os.environ.get("ODDSPAPI_AUTO_ROTATE", "false").lower() != "true":
            return
        oddspapi = self.clients["oddspapi"]
        if not oddspapi.quota_exhausted:
            return
        now = _now()
        if (self._last_rotation_attempt is not None
                and (now - self._last_rotation_attempt).total_seconds()
                < ROTATION_COOLDOWN_SECONDS):
            return
        self._last_rotation_attempt = now
        try:
            new_key = await generate_oddspapi_key()
        except KeyRotationError as e:
            logger.error("OddsPapi key rotation failed: %s", e)
            self.last_rotation_error = str(e)
            if not getattr(self, "_rotation_fail_alerted", False):
                self._rotation_fail_alerted = True
                try:
                    await self.telegram.send_message(
                        "⚠️ <b>Quota OddsPapi esaurita</b>\n"
                        "Tentativo di rotazione automatica della key fallito:\n"
                        f"<code>{str(e)[:300]}</code>\n"
                        "Riprovo ogni 5 minuti.")
                except Exception:
                    logger.exception("rotation-failure telegram notify failed")
            return
        await self.save_settings(oddspapi_api_key=new_key)
        oddspapi.quota_exhausted = False
        self.last_rotation_at = now
        self.last_rotation_error = None
        self._rotation_fail_alerted = False
        self._quota_alerted.discard("oddspapi")
        try:
            await self.telegram.send_message(
                "🔄 <b>Key OddsPapi ruotata automaticamente</b>\n"
                "Quota esaurita rilevata: generata e attivata una nuova key "
                f"(ultima 8: <code>{new_key[-8:]}</code>).\n"
                "Nessuna interruzione di copertura necessaria.")
        except Exception:
            logger.exception("rotation telegram notify failed")
        logger.info("OddsPapi key rotated automatically")

    async def scan_once(self, force: bool = False, dry_run_notify: bool = False,
                        sports: tuple[str, ...] | None = None,
                        update_state: bool = True) -> dict:
        """One scan. `sports` restricts the scan plan (used by the fast F1
        loop); partial scans merge into the snapshot and don't clobber the
        main scan's status/stats so the dashboard keeps showing the full
        picture."""
        async with (self._lock if sports is None else self._fast_lock):
            started = _now()
            if not self.tracking_enabled and not force:
                if update_state:
                    self.last_scan_at = started
                    self.last_scan_stats = {"skipped": True, "tracking_enabled": False}
                return {"skipped": True, "tracking_enabled": False}
            try:
                if not dry_run_notify and sports is None:
                    # Best-effort key rotation before scanning, so a quota
                    # death costs at most one scan cycle of coverage.
                    await self._maybe_rotate_oddspapi_key()
                result = await self._scan_impl(dry_run_notify=dry_run_notify,
                                               sports=sports)
                if update_state:
                    self.last_scan_at = started
                    self.last_scan_error = None
                    self.last_scan_stats = result
                # Only the main scan writes a success audit doc; the fast partial
                # loop (every ~1-2 min) would otherwise flood the scans collection
                # (~1k docs/day) for no diagnostic value. Failures are still logged
                # below regardless of scan type.
                if sports is None:
                    await self.db.scans.insert_one({
                        "_id": str(uuid.uuid4()),
                        "started_at": started.isoformat(),
                        "created_at": started,  # BSON date, drives the TTL index
                        "stats": result,
                        "partial": False,
                        "error": None,
                    })
                return result
            except Exception as e:
                logger.exception("scan failed")
                if update_state:
                    self.last_scan_at = started
                    self.last_scan_error = str(e)
                await self.db.scans.insert_one({
                    "_id": str(uuid.uuid4()),
                    "started_at": started.isoformat(),
                    "created_at": started,  # BSON date, drives the TTL index
                    "stats": {},
                    "partial": sports is not None,
                    "error": str(e),
                })
                return {"error": str(e)}

    def _scan_plan(self) -> list[tuple]:
        """(sport, provider_key, tournament_whitelist) to scan this cycle."""
        game = []
        if self.tennis_enabled:
            game.append(("tennis", self.provider, None))
        if self.basketball_enabled:
            game.append(("basketball", "oddspapi", BASKETBALL_WHITELIST))
        if self.football_enabled:
            # Independent toggle from tennis' `provider`: OddsPapi needs a
            # name-based whitelist (worldwide calendar), The Odds API filters
            # via its own fixed sport-key list internally (whitelist=None).
            whitelist = FOOTBALL_WHITELIST_ODDSPAPI if self.football_provider == "oddspapi" else None
            if whitelist is not None and self.football_east_enabled:
                whitelist = whitelist + FOOTBALL_EAST_ODDSPAPI
            game.append(("football", self.football_provider, whitelist))
        if self.hockey_enabled:
            game.append(("hockey", "oddspapi", HOCKEY_WHITELIST))
        if self.volley_enabled:
            # Volleyball: OddsPapi, H2H-only, restricted to the Italy-relevant
            # competitions (whitelist above).
            game.append(("volley", "oddspapi", VOLLEY_WHITELIST_ODDSPAPI))
        # With PropLine as the game-line source, OddsPapi sports move to it
        # (its own league list replaces the OddsPapi whitelists); a sport it
        # can't serve is skipped rather than silently left on OddsPapi.
        plan = []
        for sport, prov, wl in game:
            prov = self.game_provider(prov)
            if prov == "propline_odds":
                if sport not in PROPLINE_GAME_SPORTS:
                    continue
                # football: the optional leagues ride in the whitelist slot
                wl = (list(self.football_extra_leagues) or None) if sport == "football" else None
            plan.append((sport, prov, wl))
        if self.darts_enabled:
            # Darts: sportsbooks via PropLine (no Pinnacle), multi-book rule.
            plan.append(("darts", "propline", None))
        if self.nfl_enabled and self.game_lines_via_propline:
            # NFL comes only from PropLine (Pinnacle moneyline + main total).
            plan.append(("nfl", "propline_odds", None))
        if self.f1_enabled:
            plan.append(("f1", "prediction", None))
        if self.mlb_enabled:
            plan.append(("mlb", "prediction", None))
        if self.nba_props_enabled:
            # NBA player props (Polymarket, liquid + tight books only).
            plan.append(("nba_props", "prediction", None))
        if self.props_nba_enabled:
            # NBA player props from the sportsbooks via PropLine (FanDuel as
            # the tracked source, the other books shown for comparison).
            plan.append(("props_nba", "propline", None))
        if self.props_seriea_enabled:
            # Serie A player props (scorer / shots on target / shots) via
            # PropLine, multi-book steam rule like the NBA props.
            plan.append(("props_seriea", "propline", None))
        if self.props_epl_enabled:
            plan.append(("props_epl", "propline", None))
        if self.props_ucl_enabled:
            plan.append(("props_ucl", "propline", None))
        if self.props_uel_enabled:
            plan.append(("props_uel", "propline", None))
        if self.props_uecl_enabled:
            plan.append(("props_uecl", "propline", None))
        if self.props_unl_enabled:
            plan.append(("props_unl", "propline", None))
        return plan

    def sport_enabled(self, sport: str) -> bool:
        """Whether a sport's matches belong on the dashboard right now (every
        sport has a `<sport>_enabled` toggle)."""
        return bool(getattr(self, f"{sport}_enabled", True))

    async def _fetch_east_football(self, raw: list[dict] | None, start: int, end: int,
                                   sport_errors: dict, dry_run_notify: bool) -> list[dict] | None:
        """Add the OddsPapi-only football leagues to matches read from another
        provider. Their failure never hides the main provider's matches."""
        client = self.clients["oddspapi"]
        try:
            east = await client.get_pinnacle_matches("football", start, end, FOOTBALL_EAST_ODDSPAPI)
        except Exception as e:
            logger.warning("scan football (OddsPapi east) failed: %s", e)
            sport_errors["football_oddspapi"] = str(e)
            east = []
        if getattr(client, "quota_exhausted", False):
            if not dry_run_notify:
                await self._notify_quota_exhausted("oddspapi")
        else:
            self._quota_alerted.discard("oddspapi")
        for m in east or []:
            m["provider"] = "oddspapi"
        if raw is None and "football" not in sport_errors:
            return None  # main provider skipped this cycle: keep the whole snapshot
        return (raw or []) + list(east or [])

    async def _scan_impl(self, dry_run_notify: bool,
                         sports: tuple[str, ...] | None = None) -> dict:
        """Fetch -> evaluate -> alert, one sport at a time: a sport's drop
        alerts go out as soon as ITS odds are in (as background tasks), instead
        of waiting for every other sport of the scan to be fetched first. The
        tasks are awaited at the end only to count them."""
        now_dt = _now()
        now_ts = int(now_dt.timestamp())
        window_start = now_ts + MIN_LEAD_SECONDS  # skip matches about to start
        end_ts = now_ts + WINDOW_SECONDS

        sport_errors: dict[str, str] = {}
        alert_tasks: list[asyncio.Task] = []
        totals = {"fixtures": 0, "selections": 0, "drops": 0}
        # Sports owned by the fast loop are left to it: re-scanning them here
        # only duplicated its requests and lengthened this (slower) scan.
        delegated = self.fast_loop_sports if sports is None else ()

        for sport, prov, whitelist in self._scan_plan():
            if sports is not None and sport not in sports:
                continue
            # FAST_IF_PROPLINE sports belong to the fast loop only while PropLine
            # serves them; otherwise the main scan keeps them.
            on_fast_loop = sport not in FAST_IF_PROPLINE or prov == "propline_odds"
            if sport in delegated and on_fast_loop:
                continue
            if self.fast_loop_sports and sports == self.fast_loop_sports and not on_fast_loop:
                continue
            client = self.clients[prov]
            # Every sport - prediction markets (F1/MLB) included - uses the same
            # 60-minute pre-match window (football: FOOTBALL_WINDOW_SECONDS):
            # only events starting within it are tracked. (Prediction sports
            # scan on the fast loop, so an imminent race/game is polled every
            # F1_REFRESH_SECONDS rather than once per REFRESH_MINUTES.)
            sport_end = now_ts + FOOTBALL_WINDOW_SECONDS if sport in FOOTBALL_SPORTS else end_ts
            raw: list[dict] | None = None
            try:
                raw = await client.get_pinnacle_matches(sport, window_start, sport_end, whitelist)
            except Exception as e:
                logger.warning("scan sport=%s provider=%s failed: %s", sport, prov, e)
                sport_errors[sport] = str(e)
            if sport == "football" and prov != "oddspapi" and self.football_east_enabled:
                raw = await self._fetch_east_football(raw, window_start, sport_end,
                                                      sport_errors, dry_run_notify)
            # Checked on both success and failure: OddsPapi only flags
            # quota_exhausted via a raised error, but The Odds API can also
            # flip it on a *successful* call once requests_remaining hits 0.
            if getattr(client, "quota_exhausted", False):
                if not dry_run_notify:
                    await self._notify_quota_exhausted(prov)
            else:
                self._quota_alerted.discard(prov)  # quota ok/reset: re-arm the alert
            if getattr(client, "ip_blocked", False):
                if not dry_run_notify:
                    await self._notify_ip_blocked(prov)
            else:
                self._ipblock_alerted.discard(prov)
            if raw is None and sport not in sport_errors:
                # The provider skipped this cycle on its own cadence (e.g.
                # Serie A props poll every 2 min): keep the last snapshot and
                # line state untouched rather than blanking the sport.
                continue
            for m in raw or []:
                m["sport"] = sport
                m.setdefault("provider", prov)
            await self._process_sport(sport, raw or [], now_dt, dry_run_notify,
                                      alert_tasks, totals)

        # Outrights (Polymarket): main loop only, no 60-minute window - tracked
        # from market open to close. Same drop-detection pipeline as everything
        # else (one selection per contender), refreshed on their own slow
        # cadence (they barely move intraday); between refreshes the previous
        # outright snapshot simply stays in place.
        if self.outright_enabled and (sports is None or "outright" in sports):
            due = (self._last_outright_scan is None or
                   (now_dt - self._last_outright_scan).total_seconds() >= OUTRIGHT_REFRESH_SECONDS)
            if due:
                try:
                    raw = await self.clients["prediction"].get_outright_matches(OUTRIGHT_MARKETS)
                    for m in raw:
                        m["sport"] = "outright"
                        m["provider"] = "prediction"
                    self._last_outright_scan = now_dt
                    await self._process_sport("outright", raw, now_dt, dry_run_notify,
                                              alert_tasks, totals)
                except Exception as e:
                    logger.warning("outright scan failed: %s", e)
                    sport_errors["outright"] = str(e)

        alerts_sent = 0
        if alert_tasks:
            results = await asyncio.gather(*alert_tasks, return_exceptions=True)
            alerts_sent = sum(1 for r in results if r is True)

        cutoff = (now_dt - timedelta(seconds=LINE_STATE_TTL_SECONDS)).isoformat()
        try:
            await self.db.line_state.delete_many({"updated_at": {"$lt": cutoff}})
        except Exception:
            logger.debug("line_state prune skipped")

        # Scan-level metadata. Matches themselves live per sport under
        # `by_sport` (written by _process_sport as each sport completes), so the
        # main and fast loops never read-modify-write each other's matches; the
        # legacy flat `matches` array is dropped.
        await self.db.snapshots.update_one(
            {"_id": "latest"},
            {"$set": {
                "updated_at": now_dt.isoformat(),
                "provider": self.provider,
                "tennis_enabled": self.tennis_enabled,
                "basketball_enabled": self.basketball_enabled,
                "football_enabled": self.football_enabled,
                "football_provider": self.football_provider,
                "game_line_source": self.game_line_source,
                "football_extra_leagues": self.football_extra_leagues,
                "football_east_enabled": self.football_east_enabled,
                "f1_enabled": self.f1_enabled,
                "mlb_enabled": self.mlb_enabled,
                "nba_props_enabled": self.nba_props_enabled,
                "props_nba_enabled": self.props_nba_enabled,
                "props_seriea_enabled": self.props_seriea_enabled,
                "props_epl_enabled": self.props_epl_enabled,
                "props_ucl_enabled": self.props_ucl_enabled,
                "props_uel_enabled": self.props_uel_enabled,
                "props_uecl_enabled": self.props_uecl_enabled,
                "props_unl_enabled": self.props_unl_enabled,
                "hockey_enabled": self.hockey_enabled,
                "nfl_enabled": self.nfl_enabled,
                "darts_enabled": self.darts_enabled,
                "volley_enabled": self.volley_enabled,
                "outright_enabled": self.outright_enabled,
                "drop_threshold": self.drop_threshold,
                "football_drop_threshold": self.football_drop_threshold,
                "props_drop_threshold": self.props_drop_threshold,
                "tracking_enabled": self.tracking_enabled,
            }, "$unset": {"matches": ""}},
            upsert=True,
        )

        stats = {
            "provider": self.provider,
            "fixtures_tracked": totals["fixtures"],
            "selections_tracked": totals["selections"],
            "drops_found": totals["drops"],
            "alerts_sent": alerts_sent,
            "requests_remaining": self.client.requests_remaining,
        }
        if sport_errors:
            stats["sport_errors"] = sport_errors
        return stats

    async def _process_sport(self, sport: str, matches: list[dict], now_dt: datetime,
                             dry_run_notify: bool, alert_tasks: list,
                             totals: dict) -> None:
        """Evaluate one sport's fresh prices against line_state, launch its drop
        alerts immediately, persist the new line state and publish the sport's
        dashboard rows."""
        now_ts = int(now_dt.timestamp())
        # Pre-pass: filter out started matches and pre-compute every
        # line_state key, so the sport's previous state is read in a single
        # query instead of one find_one per selection (a busy tennis scan is
        # easily 50+ fixtures x 4 selections = 200 sequential, latency-bound
        # round-trips otherwise). Updates are likewise batched into one
        # bulk_write.
        plan_items: list[dict] = []
        all_keys: list[str] = []
        for match in matches:
            start_epoch = match.get("start_epoch")
            if start_epoch is not None and start_epoch <= now_ts:
                # Match already underway: scans take 10-30s (rate-limited) and
                # OddsPapi shifts startTime on delays, which can push a started
                # fixture back into the window with a minutes-old baseline.
                # In-play prices would read as huge "drops", so don't track or
                # alert on it at all.
                continue
            provider = match.get("provider", self.provider)
            threshold = self.football_drop_threshold if sport == "football" else self.drop_threshold
            match_id = match.get("match_id")
            sels: list[tuple[dict, str]] = []
            for sel in match.get("selections") or []:
                key = _line_key(provider, sport, match_id, sel)
                sels.append((sel, key))
                all_keys.append(key)
            plan_items.append({"match": match, "provider": provider,
                               "threshold": threshold, "match_id": match_id, "sels": sels})

        prev_states: dict[str, dict] = {}
        if all_keys:
            async for doc in self.db.line_state.find({"_id": {"$in": all_keys}}):
                prev_states[doc["_id"]] = doc
        line_ops: list[UpdateOne] = []
        matches_payload: list[dict] = []
        prop_groups: dict[tuple, list[tuple]] = {}

        for item in plan_items:
            match = item["match"]
            match_id = item["match_id"]
            start_epoch = match.get("start_epoch")
            provider = item["provider"]
            threshold = item["threshold"]
            line_rows: list[dict] = []
            for sel, key in item["sels"]:
                prev = prev_states.get(key)
                curr = sel["price"]
                open_price = curr
                first_seen = now_dt.isoformat()
                drop_last = 0.0
                is_drop = False
                prev_price = None
                observations = 1

                if prev:
                    observations = int(prev.get("observations", 1)) + 1
                    open_price = prev.get("open_price") or prev.get("price") or curr
                    first_seen = prev.get("first_seen_at") or first_seen
                    if observations >= 3:
                        prev_price = prev.get("price")
                        fresh = True
                        prev_epoch = _parse_iso_epoch(prev.get("updated_at"))
                        if prev_epoch is not None:
                            fresh = (now_ts - prev_epoch) <= MAX_BASELINE_AGE_SECONDS
                        if prev_price and curr < prev_price:
                            drop_last = (prev_price - curr) / prev_price
                    else:
                        # Still building a reliable baseline: a newly-tracked
                        # selection's very first tick can be a thin/unsettled
                        # price before the market forms (seen live: a favorite's
                        # opening quote read ~3.5, then immediately and
                        # permanently settled around ~1.5 - comparing against
                        # that first tick forever kept firing bogus alerts).
                        # Re-anchor open_price to this second observation
                        # instead of trusting the first one.
                        open_price = curr

                drop_from_open = (
                    (open_price - curr) / open_price
                    if open_price and curr < open_price else 0.0
                )

                # In-play oscillation detector: same-day (pn-feed) tennis has
                # no status flag and unreliable start times, but in-play
                # prices oscillate (drop AND bounce), while genuine prematch
                # steam is directional. A >=3% bounce once, or >=1.5% twice,
                # marks the selection suspect-live: keep tracking it, never
                # alert on it again.
                rises = int((prev or {}).get("rises", 0))
                suspect_live = bool((prev or {}).get("suspect_live"))
                if prev_price and curr > prev_price:
                    bounce = (curr - prev_price) / prev_price
                    if bounce >= 0.03:
                        rises += 2
                    elif bounce >= 0.015:
                        rises += 1
                if rises >= 2:
                    suspect_live = True

                # Require the price to actually be down from where it opened, not
                # just from whatever it happened to read last scan. Thin-liquidity
                # fixtures (e.g. lower-profile league matches) can flap a price back
                # and forth between two levels scan to scan without ever really
                # moving from open - gating on drop_from_open too kills those false
                # alerts while still catching genuine (monotonic) steam.
                if (prev and observations >= 3 and fresh and not suspect_live
                        and drop_last >= threshold and drop_from_open >= threshold):
                    is_drop = True

                # Sportsbook props (PropLine): replace the single-price rule with
                # the multi-book steam rule. Each book's price for this line is
                # tracked with its own open (anchored on its first two ticks,
                # like open_price) and only counts once it has 3 observations.
                steam_moves: list[dict] = []
                steam_extra: dict[str, Any] = {}
                if provider == "propline":
                    is_drop = False
                    # The in-play oscillation detector is for feeds with no
                    # live flag (same-day tennis). PropLine flags live games
                    # and they are skipped upstream, so a pregame line that
                    # moves and then reverts must stay alertable.
                    rises, suspect_live = 0, False
                    book_prices = sel.get("book_prices") or {}
                    b_open = dict((prev or {}).get("book_open") or {})
                    b_obs = dict((prev or {}).get("book_obs") or {})
                    for bk, p in book_prices.items():
                        n = int(b_obs.get(bk, 0)) + 1
                        if bk not in b_open or n <= 2:
                            b_open[bk] = p
                        b_obs[bk] = n
                    pth = self.props_drop_threshold
                    for bk, p in book_prices.items():
                        o = b_open.get(bk)
                        if b_obs[bk] >= 3 and o and p < o and (o - p) / o >= pth:
                            steam_moves.append({"key": bk, "book": pl_book_label(bk), "from": o,
                                                "to": p, "move": (o - p) / o,
                                                "leader": bk in PROPS_LEADER_BOOKS})
                    leader_moves = [m for m in steam_moves if m["leader"]]
                    moved_keys = {m["key"] for m in steam_moves}
                    # Books still at (or near) their old price: where the value is.
                    steam_flat = [{"book": pl_book_label(bk), "price": p}
                                  for bk, p in book_prices.items() if bk not in moved_keys]
                    # Leaders' move (median of the leaders that moved).
                    l_open = statistics.median([m["from"] for m in leader_moves]) if leader_moves else 0.0
                    l_now = statistics.median([m["to"] for m in leader_moves]) if leader_moves else 0.0
                    l_move = (l_open - l_now) / l_open if l_open and l_now < l_open else 0.0
                    # Consensus over the books with a settled baseline (shown in
                    # the alert for context; no longer a trigger condition).
                    settled = [bk for bk in book_prices if b_obs[bk] >= 3 and b_open.get(bk)]
                    c_open = statistics.median([b_open[bk] for bk in settled]) if settled else 0.0
                    c_now = statistics.median([book_prices[bk] for bk in settled]) if settled else 0.0
                    c_move = (c_open - c_now) / c_open if c_open and c_now < c_open else 0.0
                    # First mover: ONE leader that moved and now sits clearly
                    # below the rest of the market is steam starting - fire on
                    # it instead of waiting for a second leader. A leader that
                    # only falls back in line with the others is not a signal.
                    first_mover = False
                    gap = pth * PROPS_FIRST_MOVER_GAP
                    prop_market = (str(sel.get("market_key") or "").split(":") + [""])[1]
                    for lm in leader_moves:
                        if (lm["key"] not in PROPS_FIRST_MOVER_BOOKS
                                or prop_market in PROPS_TWO_LEADER_MARKETS):
                            continue
                        others = [bk for bk in settled if bk != lm["key"]]
                        if (len(others) >= PROPS_FIRST_MOVER_MIN_OTHERS
                                # it was in line with the market before moving...
                                and lm["from"] <= statistics.median([b_open[bk] for bk in others]) * (1 + gap)
                                # ...and is now clearly below it
                                and lm["to"] <= statistics.median([book_prices[bk] for bk in others]) * (1 - gap)):
                            first_mover = True
                            break
                    last_alert = (prev or {}).get("steam_alert_price")
                    player_key = str(sel.get("market_key") or "").split(":", 2)[-1]
                    cd_key = (sport, match_id, player_key)
                    cd_at = self._prop_player_alerted.get(cd_key)
                    if (prev and observations >= 3 and fresh and not suspect_live
                            and (len(leader_moves) >= PROPS_STEAM_MIN_BOOKS or first_mover)
                            # A: an already-alerted line needs a new low
                            and (not last_alert or l_now <= last_alert * (1 - pth))
                            # C: other lines of a player alerted recently wait
                            and (last_alert or cd_at is None
                                 or now_ts - cd_at >= PROPS_PLAYER_COOLDOWN)):
                        is_drop = True
                    steam_extra = {"book_open": b_open, "book_obs": b_obs}
                    if last_alert:
                        steam_extra["steam_alert_price"] = last_alert

                # Final freshness gate against a LIVE clock. The pre-pass filters
                # on the scan-start clock, but a rate-limited scan takes 10-30s
                # and providers lag/shift start times - so a match can cross its
                # start (or fall inside the lead) meanwhile. Require
                # MIN_LEAD_SECONDS of real lead at this instant or drop the alert:
                # this is what stops alerts on already-started matches. (Outrights
                # have no start_epoch and are exempt.)
                if is_drop and start_epoch is not None and \
                        start_epoch - int(_now().timestamp()) < MIN_LEAD_SECONDS:
                    is_drop = False

                if is_drop and sport in PROP_SPORT_KEYS and sel.get("outcome") == "under":
                    is_drop = False  # props: Over only (Unders not priced by ITA books)

                if steam_extra and is_drop:
                    # Leaders' price at this alert: the line re-alerts only below it.
                    steam_extra["steam_alert_price"] = l_now

                line_ops.append(UpdateOne(
                    {"_id": key},
                    {"$set": {
                        "price": curr,
                        "open_price": open_price,
                        "observations": observations,
                        "rises": rises,
                        "suspect_live": suspect_live,
                        "first_seen_at": first_seen,
                        "updated_at": now_dt.isoformat(),
                        "match_id": match_id,
                        **steam_extra,
                    }},
                    upsert=True,
                ))

                if is_drop:
                    totals["drops"] += 1
                    # Current prices of the OTHER outcomes of the same market
                    # (e.g. the 1 and X when the 2 dropped, or the Under when the
                    # Over dropped) - same market_key and point, different outcome.
                    siblings = [
                        {"outcome": s.get("outcome"), "label": s.get("label"),
                         "price": s.get("price")}
                        for s in (match.get("selections") or [])
                        if s.get("market_key") == sel.get("market_key")
                        and s.get("point") == sel.get("point")
                        and s.get("outcome") != sel.get("outcome")
                        and s.get("price")
                    ]
                    a_sel, a_prev, a_curr, a_last, a_open = (
                        sel, prev_price, curr, drop_last, drop_from_open)
                    if steam_moves:
                        # The alert reports the leaders' move, every book that
                        # moved, the books still at the old price and the
                        # consensus for context.
                        a_prev, a_curr = l_open, l_now
                        a_last = a_open = l_move
                        a_sel = {**sel,
                                 "steam": sorted(steam_moves, key=lambda m: -m["move"]),
                                 "steam_leaders": len(leader_moves),
                                 "steam_flat": sorted(steam_flat, key=lambda f: -f["price"]),
                                 "steam_consensus": (c_open, c_now, c_move)}
                    args = (match, a_sel, sport, provider, a_prev, a_curr, a_last,
                            a_open, siblings, now_dt, dry_run_notify)
                    if steam_moves:
                        # B: collected per player, sent after this sport's
                        # lines are evaluated (same scan, no added delay).
                        prop_groups.setdefault(cd_key, []).append(args)
                    else:
                        # Fire now, in the background: the Telegram send starts
                        # at the next await (the DB write just below), not after
                        # the rest of the scan.
                        alert_tasks.append(asyncio.create_task(self._fire_drop_alert(*args)))

                line_rows.append({
                    "market_name": sel["market_name"],
                    "label": sel["label"],
                    "price": round(curr, 3),
                    "open_price": round(open_price, 3),
                    "drop_from_open": round(drop_from_open, 4),
                    "drop_last": round(drop_last, 4),
                    "is_drop": is_drop,
                    "suspect_live": suspect_live,
                })

            if line_rows:
                meta = SPORT_META.get(sport, {})
                matches_payload.append({
                    "match_id": match_id,
                    "sport": sport,
                    "sport_label": meta.get("label", sport),
                    # Outrights carry a per-competition emoji (⚽/🎾/⛳/🏆).
                    "sport_emoji": match.get("emoji") or meta.get("emoji", ""),
                    "start_time": match.get("start_epoch"),
                    "tournament": match.get("tournament"),
                    "player1": match.get("player1"),
                    "player2": match.get("player2"),
                    "lines": line_rows,
                })

        # B: one message per player for the props lines that alerted together.
        for cd_key, group in prop_groups.items():
            self._prop_player_alerted[cd_key] = now_ts
            if len(group) == 1:
                alert_tasks.append(asyncio.create_task(self._fire_drop_alert(*group[0])))
            else:
                alert_tasks.append(asyncio.create_task(self._fire_prop_group_alert(group)))
        if len(self._prop_player_alerted) > 5000:  # bounded: drop expired entries
            self._prop_player_alerted = {k: t for k, t in self._prop_player_alerted.items()
                                         if now_ts - t < PROPS_PLAYER_COOLDOWN}

        # One round-trip for all the line-state upserts of this sport.
        if line_ops:
            await self.db.line_state.bulk_write(line_ops, ordered=False)
        # Publish this sport's rows right away (dashboard sees each sport as it
        # completes). Per-sport field: no read-modify-write of the snapshot.
        await self.db.snapshots.update_one(
            {"_id": "latest"},
            {"$set": {f"by_sport.{sport}": matches_payload}},
            upsert=True,
        )
        totals["fixtures"] += len(matches_payload)
        totals["selections"] += sum(len(m["lines"]) for m in matches_payload)

    async def _fire_prop_group_alert(self, group: list[tuple]) -> bool:
        """One Telegram message for several props lines of the SAME player that
        steamed in the same scan (e.g. shots Over 1.5 and Over 2.5). Each item is
        the _fire_drop_alert argument tuple."""
        try:
            match, _, sport, provider = group[0][:4]
            now_dt, dry_run_notify = group[0][9], group[0][10]
            esc = html.escape
            meta = SPORT_META.get(sport, {})
            sport_tag = f"{meta.get('emoji', '')} {meta.get('label', sport)}".strip()
            start_ts = match.get("start_epoch")
            start_str = (datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%H:%M UTC")
                         if start_ts else "")
            items = sorted(group, key=lambda a: -a[6])  # strongest consensus move first
            player = items[0][1].get("player") or items[0][1].get("market_name")
            max_books = max((a[1].get("steam_leaders") or 0) for a in items)
            lines = [f"<b>📈 STEAM PROPS ({len(items)} linee, fino a {max_books} leader) — {esc(sport_tag)}</b>",
                     f"{esc(str(match.get('player1')))} vs {esc(str(match.get('player2')))}",
                     f"{esc(match.get('tournament') or '')}" + (f" · start {start_str}" if start_str else ""),
                     f"👤 <b>{esc(str(player))}</b>"]
            for (_, sel, _, _, c_open, c_now, c_move, _, sib, _, _) in items:
                moved = sel.get("steam") or []
                under = next((x for x in sib if x.get("outcome") == "under"), None)
                lines.append(
                    f"• {esc(sel['market_name'])} — <b>{esc(sel['label'])}</b>: "
                    f"{c_open:.2f} → <b>{c_now:.2f}</b> (<b>-{c_move * 100:.1f}%</b>), "
                    f"{len(moved)} book"
                    + (f" · Under {under['price']:.2f}" if under and under.get("price") else ""))
                lines.append("    🔥 " + " · ".join(
                    f"{esc(m['book'])}{'★' if m.get('leader') else ''} {m['from']:.2f}→{m['to']:.2f}"
                    for m in moved))
                flat = sel.get("steam_flat") or []
                if flat:
                    lines.append("    ⏳ fermi: " + " · ".join(
                        f"{esc(f['book'])} {f['price']:.2f}" for f in flat))
            text = "\n".join(lines)
            tg: dict = {"ok": False}
            if not dry_run_notify:
                try:
                    async with self._send_sem:
                        tg = await self.telegram.send_message(text)
                except Exception as e:
                    tg = {"ok": False, "error": str(e)}
            top = items[0]
            await self.db.alerts.insert_one({
                "_id": str(uuid.uuid4()),
                "type": "drop",
                "provider": provider,
                "sport": sport,
                "created_at": now_dt.isoformat(),
                "player1": match.get("player1"),
                "player2": match.get("player2"),
                "tournament": match.get("tournament"),
                "start_epoch": start_ts,
                "market_name": top[1]["market_name"],
                "label": " · ".join(a[1]["label"] for a in items),
                "prev_price": round(top[4], 3) if top[4] else None,
                "price": round(top[5], 3),
                "drop_last": round(top[6], 4),
                "drop_from_open": round(top[7], 4),
                "match_id": match.get("match_id"),
                "lines": [{"market_name": a[1]["market_name"], "label": a[1]["label"],
                           "market_key": a[1].get("market_key"), "outcome": a[1].get("outcome"),
                           "point": a[1].get("point"),
                           "prev_price": round(a[4], 3), "price": round(a[5], 3),
                           "drop": round(a[6], 4), **_steam_fields(a[1])} for a in items],
                "telegram_ok": bool(tg.get("ok")),
                "telegram_response": tg,
                "message": text,
            })
            return True
        except Exception:
            logger.exception("props group alert failed")
            return False

    async def _fire_drop_alert(self, match: dict, sel: dict, sport: str, provider: str,
                               prev_price: float, curr: float, drop_last: float,
                               drop_from_open: float, siblings: list[dict],
                               now_dt: datetime, dry_run_notify: bool) -> bool:
        """Send one drop alert. The Telegram message goes out FIRST with the
        Pinnacle move; the slower cross-checks (Italian books / Betfair via The
        Odds API, Polymarket, Kalshi - up to several seconds) run afterwards
        and are edited into the same message, so they never delay the alert."""
        try:
            start_epoch = match.get("start_epoch")
            text = self._format_drop_alert(match, sel, prev_price, curr, drop_last,
                                           drop_from_open, None, siblings)
            tg_result: dict = {"ok": False}
            if not dry_run_notify:
                try:
                    async with self._send_sem:
                        tg_result = await self.telegram.send_message(text)
                except Exception as e:
                    tg_result = {"ok": False, "error": str(e)}
            alert_id = str(uuid.uuid4())
            await self.db.alerts.insert_one({
                "_id": alert_id,
                "type": "drop",
                "provider": provider,
                "sport": sport,
                "created_at": now_dt.isoformat(),
                "player1": match.get("player1"),
                "player2": match.get("player2"),
                "tournament": match.get("tournament"),
                "start_epoch": start_epoch,
                # identifiers for the result settlement (settlement.py)
                "match_id": match.get("match_id"),
                "market_key": sel.get("market_key"),
                "outcome": sel.get("outcome"),
                "point": sel.get("point"),
                "market_name": sel["market_name"],
                "label": sel["label"],
                "prev_price": round(prev_price, 3) if prev_price else None,
                "price": round(curr, 3),
                "drop_last": round(drop_last, 4),
                "drop_from_open": round(drop_from_open, 4),
                "best_book_it": None,
                "best_price_it": None,
                "betfair_price": None,
                "polymarket_price": None,
                "kalshi_price": None,
                **_steam_fields(sel),
                "telegram_ok": bool(tg_result.get("ok")),
                "telegram_response": tg_result,
                "message": text,
            })

            try:
                ctx = await asyncio.wait_for(
                    self._alert_market_context(match, sel, sport),
                    timeout=ALERT_CONTEXT_TIMEOUT)
            except Exception as e:
                logger.warning("alert context failed/timed out: %s", e)
                ctx = None
            if ctx:
                text = self._format_drop_alert(match, sel, prev_price, curr, drop_last,
                                               drop_from_open, ctx, siblings)
                msg_id = (tg_result.get("result") or {}).get("message_id")
                if msg_id and not dry_run_notify:
                    try:
                        await self.telegram.edit_message(msg_id, text)
                    except Exception as e:
                        logger.warning("alert context edit failed: %s", e)
                best_it = ctx.get("best_it")
                betfair = ctx.get("betfair")
                polymarket = ctx.get("polymarket")
                kalshi = ctx.get("kalshi")
                await self.db.alerts.update_one({"_id": alert_id}, {"$set": {
                    "best_book_it": best_it.get("bookmaker") if best_it else None,
                    "best_price_it": round(best_it["price"], 3) if best_it else None,
                    "betfair_price": round(betfair, 3) if betfair else None,
                    "polymarket_price": round(polymarket, 3) if polymarket else None,
                    "kalshi_price": round(kalshi, 3) if kalshi else None,
                    "message": text,
                }})
            return True
        except Exception:
            logger.exception("drop alert failed")
            return False

    async def _notify_ip_blocked(self, provider: str):
        if provider in self._ipblock_alerted:
            return
        self._ipblock_alerted.add(provider)
        label = PROVIDER_LABELS.get(provider, provider)
        text = (
            f"<b>🚫 {label} risponde 403 Forbidden</b>\n"
            f"Il server del monitor sembra bloccato a livello di IP (non è un "
            f"problema di key: la rotazione automatica non può risolverlo). "
            f" Gli sport su questo provider sono sospesi finché il blocco non "
            f"viene rimosso."
        )
        try:
            await self.telegram.send_message(text)
        except Exception as e:
            logger.warning("ip-block telegram alert failed: %s", e)

    async def _alert_market_context(self, match: dict, sel: dict, sport: str) -> dict | None:
        """Cross-check prices for the alerted selection, right now:
        - football: best Italy-book price + Betfair EX via The Odds API
          (one request) plus Polymarket;
        - football + tennis: Italian books Snai/Eurobet/AdmiralBet via PropLine
          (h2h and totals), merged with The Odds API's .it books into one
          "best Italian price";
        - basketball: Polymarket + Kalshi (keyless, quota-free).
        Best-effort: every failure just omits its piece from the alert."""
        start_epoch = match.get("start_epoch")
        if not start_epoch:
            return None
        home, away = match.get("player1"), match.get("player2")
        ctx: dict[str, Any] = {}
        outcome = (sel.get("outcome") or "").lower()

        async def oddsapi_lookup() -> None:
            client = self.clients.get("theoddsapi")
            if (sport != "football" or client is None or sel["market_key"] != "h2h"):
                return
            try:
                r = await client.get_alert_market_context(
                    match.get("tournament"), start_epoch, home, away,
                    sel["market_key"], outcome, sel.get("point"))
                if r:
                    ctx.update(r)
            except Exception as e:
                logger.warning("oddsapi alert context failed: %s", e)

        pl_prices: list[dict] = []

        async def propline_it_lookup() -> None:
            client = self.clients.get("propline")
            if (client is None or sport not in ("football", "tennis")
                    or sel["market_key"] not in ("h2h", "totals")):
                return
            try:
                r = await client.best_italian_price(
                    sport, match.get("tournament"), start_epoch, home, away,
                    sel["market_key"], outcome, sel.get("point"))
                if r:
                    pl_prices.extend(r)
            except Exception as e:
                logger.warning("propline italian price failed: %s", e)

        side = {"home": home, "away": away}.get(outcome)
        if sel["market_key"] != "h2h" or not side:
            side = None

        async def kalshi_f1_lookup() -> None:
            if sport != "f1" or sel["market_key"] not in pmk.KALSHI_F1_SERIES:
                return
            try:
                p = await pmk.kalshi_f1_price(side or sel.get("label"), start_epoch,
                                              sel["market_key"])
                if p:
                    ctx["kalshi"] = p
            except Exception as e:
                logger.warning("kalshi f1 lookup failed: %s", e)

        async def pm_lookup() -> None:
            if not side:
                return
            try:
                p = await pmk.polymarket_price(sport, home, away, start_epoch, side)
                if p:
                    ctx["polymarket"] = p
            except Exception as e:
                logger.warning("polymarket lookup failed: %s", e)

        async def kalshi_lookup() -> None:
            if not side or sport not in pmk.KALSHI_SERIES:
                return
            try:
                p = await pmk.kalshi_price(sport, home, away, start_epoch, side)
                if p:
                    ctx["kalshi"] = p
            except Exception as e:
                logger.warning("kalshi lookup failed: %s", e)

        await asyncio.gather(oddsapi_lookup(), pm_lookup(), kalshi_lookup(),
                             kalshi_f1_lookup(), propline_it_lookup())
        # One "best Italian price" across both sources (The Odds API .it books +
        # PropLine's Snai/Eurobet/AdmiralBet); the runners-up are kept for the
        # alert so the whole Italian board is visible.
        it_all = list(pl_prices)
        if ctx.get("best_it"):
            it_all.append(ctx["best_it"])
        if it_all:
            it_all.sort(key=lambda x: -x["price"])
            ctx["best_it"] = it_all[0]
            others = [x for x in it_all[1:] if x["bookmaker"] != it_all[0]["bookmaker"]]
            if others:
                ctx["it_others"] = others[:3]
        return ctx or None

    async def _notify_quota_exhausted(self, provider: str):
        if provider in self._quota_alerted:
            return
        self._quota_alerted.add(provider)
        label = PROVIDER_LABELS.get(provider, provider)
        hint = (
            "\n💡 Genera una nuova key e impostala dalla dashboard "
            "(Settings → OddsPapi key): si applica subito, senza redeploy."
            if provider == "oddspapi" else ""
        )
        text = (
            f"<b>⚠️ Quota API esaurita — {label}</b>\n"
            f"Lo scan per gli sport che usano questo provider è sospeso finché "
            f"la quota non si resetta.{hint}"
        )
        try:
            await self.telegram.send_message(text)
        except Exception as e:
            logger.warning("quota-exhausted telegram alert failed: %s", e)

    def _format_drop_alert(self, match: dict, sel: dict, prev_price: float,
                           curr: float, drop_last: float, drop_from_open: float,
                           ctx: dict | None = None,
                           siblings: list[dict] | None = None) -> str:
        start_ts = match.get("start_epoch")
        start_str = ""
        if start_ts:
            start_str = datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%H:%M UTC")
        meta = SPORT_META.get(match.get("sport"), {})
        sport_tag = f"{meta.get('emoji', '')} {meta.get('label', 'Tennis')}".strip()
        esc = html.escape
        ctx = ctx or {}
        best_it = ctx.get("best_it")
        betfair = ctx.get("betfair")
        polymarket = ctx.get("polymarket")
        kalshi = ctx.get("kalshi")
        extra = ""
        if best_it:
            edge = (best_it["price"] - curr) / curr * 100 if curr else 0
            extra += (f"\n🇮🇹 Miglior prezzo ITA: <b>{esc(best_it['bookmaker'])}</b> "
                      f"@ <b>{best_it['price']:.2f}</b> (Pinnacle {curr:.2f}, "
                      f"{'+' if edge >= 0 else ''}{edge:.1f}%)")
            it_others = ctx.get("it_others") or []
            if it_others:
                extra += "\n    altri ITA: " + " · ".join(
                    f"{esc(o['bookmaker'])} {o['price']:.2f}" for o in it_others)
        if betfair:
            extra += f"\n📊 Betfair EX: <b>{betfair:.2f}</b>"
        pred = " · ".join(
            f"{label} <b>{p:.2f}</b>" for label, p in
            (("Polymarket", polymarket), ("Kalshi", kalshi)) if p)
        if pred:
            extra += f"\n🎯 {pred}"
        sport = match.get("sport")
        # Anything from the keyless prediction markets (F1/MLB games AND the
        # outright winner markets) is Polymarket-sourced, NOT Pinnacle - so it
        # must never be labelled "PINNACLE DROP". Key off the provider so the
        # source in the header is always right.
        is_prediction = match.get("provider") == "prediction"
        p1, p2 = match.get("player1"), match.get("player2")
        if p2 and sport == "f1" and match.get("player2") in _F1_MULTI_LABELS:
            pairing = f"{esc(str(p1))} · {esc(str(p2))}"
        elif p2:
            pairing = f"{esc(str(p1))} vs {esc(str(p2))}"
        elif p1:
            pairing = esc(str(p1))
        else:
            pairing = ""  # outrights have no two-sided pairing
        if is_prediction:
            header = "📉 STEAM Polymarket — " + esc(sport_tag)
            move_line = (f"{prev_price:.2f} → <b>{curr:.2f}</b> "
                         f"(<b>-{drop_last * 100:.1f}%</b>) · quote Polymarket")
        elif match.get("provider") == "propline":
            # Sportsbook props via PropLine: triggered by the leader books; the
            # move shown is theirs (median of the leaders that moved).
            n_lead = sel.get("steam_leaders") or len(sel.get("steam") or [])
            kind = "PROPS" if match.get("sport") in PROP_SPORT_KEYS else "BOOK"
            header = f"📈 STEAM {kind} ({n_lead} leader) — " + esc(sport_tag)
            move_line = (f"Leader {prev_price:.2f} → <b>{curr:.2f}</b> "
                         f"(<b>-{drop_last * 100:.1f}%</b>)")
        else:
            header = "⬇️ PINNACLE DROP — " + esc(sport_tag)
            move_line = (f"{prev_price:.2f} → <b>{curr:.2f}</b> "
                         f"(<b>-{drop_last * 100:.1f}%</b>)")
        tournament = esc(match.get("tournament") or "")
        comp_line = f"{tournament} · start {start_str}" if start_str else tournament
        lines = [f"<b>{header}</b>"]
        if pairing:
            lines.append(pairing)
        if comp_line:
            lines.append(comp_line)
        lines.append(f"{esc(sel['market_name'])} — <b>{esc(sel['label'])}</b>")
        lines.append(move_line)
        # Current prices of the market's other outcomes (1/X/2 for h2h, the
        # over/under twin for totals) so the whole market is visible at a glance.
        if siblings:
            code = {"home": "1", "draw": "X", "away": "2"}
            parts = []
            for s in siblings:
                tag = code.get(s.get("outcome")) or str(s.get("label") or "")
                parts.append(f"{esc(tag)} <b>{s['price']:.2f}</b>")
            lines.append("📊 Altre quote: " + " · ".join(parts))
        steam = sel.get("steam") or []
        if steam:
            lines.append("🔥 In movimento: " + " · ".join(
                f"{esc(m['book'])}{'★' if m.get('leader') else ''} {m['from']:.2f}→<b>{m['to']:.2f}</b> "
                f"(-{m['move'] * 100:.1f}%)" for m in steam))
            flat = sel.get("steam_flat") or []
            if flat:
                lines.append("⏳ Ancora fermi: " + " · ".join(
                    f"{esc(f['book'])} <b>{f['price']:.2f}</b>" for f in flat))
            cons = sel.get("steam_consensus")
            if cons and cons[0] and cons[2] < 0.005:
                # first-mover alert: the rest of the market hasn't moved yet
                lines.append(f"📊 Consenso tutti i book: {cons[1]:.2f} (ancora fermo)")
            elif cons and cons[0]:
                lines.append(f"📊 Consenso tutti i book: {cons[0]:.2f} → {cons[1]:.2f} "
                             f"(-{cons[2] * 100:.1f}%)")
        # Same prop at the other books (PropLine selections carry them); a
        # steam alert already lists every book above.
        others = [] if steam else (sel.get("others") or [])
        if others:
            lines.append("📚 Altri book: " + " · ".join(
                f"{esc(str(o['book']))} <b>{o['price']:.2f}</b>" for o in others))
        lines.append(f"da apertura: -{drop_from_open * 100:.1f}%{extra}")
        return "\n".join(lines)

    def props_dense_due(self, now_epoch: float | None = None,
                        now_mono: float | None = None) -> bool:
        """True when an NBA tip-off is PROPS_DENSE_TO..PROPS_DENSE_FROM minutes
        away (from the schedule the props client already caches: zero
        requests) and the last NBA props fetch is older than the dense step."""
        if not (self.tracking_enabled and self.props_nba_enabled):
            return False
        cl = self.clients.get("propline")
        if cl is None or not getattr(cl, "api_key", None) or getattr(cl, "quota_exhausted", False):
            return False
        left = getattr(cl, "requests_remaining", None)
        if left is not None and left < PROPS_DENSE_RESERVE:
            return False
        hit = (getattr(cl, "_schedule", None) or {}).get("basketball_nba")
        if not hit:
            return False
        now_epoch = time.time() if now_epoch is None else now_epoch
        lo, hi = now_epoch + PROPS_DENSE_TO * 60, now_epoch + PROPS_DENSE_FROM * 60
        if not any(lo <= t <= hi for t in hit[1]):
            return False
        last = (getattr(cl, "_last_fetch", None) or {}).get("props_nba")
        now_mono = time.monotonic() if now_mono is None else now_mono
        # 2s slack so a 20s job never skips a tick by a hair
        return last is None or now_mono - last >= PROPS_DENSE_SECONDS - 2

    async def scan_props_dense(self) -> bool:
        """Extra NBA props tick inside the pre-tip window (see PROPS_DENSE_*).
        Shares the fast loop's lock, so it never overlaps the 60s scan."""
        if not self.props_dense_due():
            return False
        await self.scan_once(sports=("props_nba",), update_state=False)
        return True

    async def scan_racing(self) -> int:
        """Horse racing steam on Betfair, GB/IE (racing.py)."""
        if not self.tracking_enabled:
            return 0
        try:
            return await self.racing.tick()
        except Exception as e:
            logger.warning("racing scan failed: %s", e)
            return 0

    async def scan_money_flow(self) -> int:
        """Betfair money-flow photos (money_flow.py). Team names come from the
        OddsPapi football fixtures the Eastern-European scan already caches."""
        names = {}
        cached = getattr(self.clients.get("oddspapi"), "_fixtures_cache", {}).get(10)
        for fx in (cached[1] if cached else []):
            if fx.get("fixtureId"):
                names[fx["fixtureId"]] = (fx.get("participant1Name"), fx.get("participant2Name"))
        try:
            return await self.money_flow.tick(names)
        except Exception as e:
            logger.warning("money flow scan failed: %s", e)
            return 0

    async def scan_whales(self, dry_run_notify: bool = False) -> dict:
        """Poll Polymarket's whale trade feed and alert on large single orders
        (>= whale_min_usd) placed on markets in the watched sports. Keyless and
        independent of the odds scans / tracking toggle - gated only by
        whale_enabled. First successful read baselines the seen-set without
        alerting so a restart doesn't replay old whale trades.

        Several fills by the same wallet on the same market/side are merged: the
        first one alerts immediately, the follow-ups (within
        WHALE_AGG_SECONDS) update that same Telegram message and alert row with
        the running total instead of sending a new alert each."""
        if not self.whale_enabled:
            return {"whales": 0, "skipped": True}
        pred = self.clients["prediction"]
        now = _now()
        now_ts = int(now.timestamp())
        if (not self._whale_condmap or self._whale_condmap_at is None
                or (now - self._whale_condmap_at).total_seconds() >= WHALE_CONDMAP_TTL_SECONDS):
            try:
                condmap = await pred.get_whale_condition_map(pmk.WHALE_TAGS)
                if condmap:
                    self._whale_condmap = condmap
                    self._whale_condmap_at = now
            except Exception as e:
                logger.warning("whale condmap refresh failed: %s", e)
        try:
            trades = await pred.get_whale_trades(self.whale_min_usd)
        except Exception as e:
            # Not baselined on a failed read: an empty "baseline" would let the
            # next successful poll replay its whole backlog as new alerts.
            logger.warning("whale scan failed: %s", e)
            return {"whales": 0, "error": str(e)}

        fresh: list[tuple[dict, tuple]] = []
        for t in trades:
            tx = t.get("tx")
            if not tx or tx in self._whale_seen:
                continue
            self._whale_seen[tx] = None
            if not self._whale_baselined:
                continue  # first pass: seed the seen-set, don't replay history
            try:
                if t.get("ts") and now_ts - int(t["ts"]) > WHALE_MAX_AGE_SECONDS:
                    continue  # old trade surfacing late: not actionable any more
            except (TypeError, ValueError):
                pass
            info = self._whale_condmap.get(t.get("cond"))
            if info is None:
                continue  # trade isn't on a watched sport's market
            fresh.append((t, info))
        self._whale_baselined = True
        if len(self._whale_seen) > 20000:  # keep the dedup set bounded (newest kept)
            self._whale_seen = dict.fromkeys(list(self._whale_seen)[-8000:])

        # Expire merge windows.
        for k in [k for k, a in self._whale_aggs.items()
                  if (now - a["last_at"]).total_seconds() > WHALE_AGG_SECONDS]:
            del self._whale_aggs[k]

        # Group this poll's fills per (market, side, outcome, wallet), oldest first.
        groups: dict[tuple, list[tuple[dict, tuple]]] = {}
        for t, info in sorted(fresh, key=lambda x: x[0].get("ts") or 0):
            who = t.get("wallet") or t.get("name") or t.get("tx")
            key = (t.get("cond"), t.get("side"), t.get("outcome"), who)
            groups.setdefault(key, []).append((t, info))

        sent = 0
        for key, items in groups.items():
            emoji, label, title = items[0][1]
            last = items[-1][0]
            usd = sum(float(t.get("usd") or 0) for t, _ in items)
            agg = self._whale_aggs.get(key)
            if agg is not None:
                # Same whale adding to a position alerted minutes ago: update
                # that alert in place (running total) rather than a new ping.
                agg["usd"] += usd
                agg["fills"] += len(items)
                agg["price"] = last.get("price") or agg["price"]
                agg["last_at"] = now
                text = self._format_whale_alert(agg, emoji, label, title)
                if agg.get("msg_id") and not dry_run_notify:
                    try:
                        await self.telegram.edit_message(agg["msg_id"], text)
                    except Exception as e:
                        logger.warning("whale alert edit failed: %s", e)
                await self.db.alerts.update_one({"_id": agg["alert_id"]}, {"$set": {
                    "whale_usd": round(agg["usd"]),
                    "whale_fills": agg["fills"],
                    "price": round(agg["price"], 3),
                    "message": text,
                }})
                continue
            agg = {
                "usd": usd, "fills": len(items), "price": last.get("price") or 0.0,
                "side": last.get("side"), "outcome": last.get("outcome"),
                "name": last.get("name"), "last_at": now,
                "alert_id": str(uuid.uuid4()), "msg_id": None,
            }
            text = self._format_whale_alert(agg, emoji, label, title)
            tg: dict = {"ok": False}
            if not dry_run_notify:
                try:
                    tg = await self.telegram.send_message(text)
                except Exception as e:
                    tg = {"ok": False, "error": str(e)}
            agg["msg_id"] = (tg.get("result") or {}).get("message_id")
            await self.db.alerts.insert_one({
                "_id": agg["alert_id"],
                "type": "whale",
                "provider": "prediction",
                "sport": "whale",
                "created_at": now.isoformat(),
                "player1": title,
                "player2": None,
                "tournament": f"{emoji} {label}",
                "market_name": "Polymarket whale",
                "label": agg["outcome"],
                "whale_usd": round(agg["usd"]),
                "whale_side": agg["side"],
                "whale_fills": agg["fills"],
                "price": round(agg["price"], 3),
                "telegram_ok": bool(tg.get("ok")),
                "message": text,
            })
            self._whale_aggs[key] = agg
            sent += 1
        return {"whales": sent}

    def _format_whale_alert(self, t: dict, emoji: str, label: str, title: str) -> str:
        esc = html.escape
        side = t.get("side")
        side_it = {"BUY": "COMPRA", "SELL": "VENDE"}.get(side, str(side))
        price = t.get("price") or 0.0
        dec = 1.0 / price if price else 0.0
        name = str(t.get("name") or "")
        who = f"\n👤 <code>{esc(name)}</code>" if name else ""
        fills = int(t.get("fills") or 1)
        total = f" (totale, {fills} ordini)" if fills > 1 else ""
        return (
            f"<b>🐋 WHALE Polymarket — {esc(emoji)} {esc(label)}</b>\n"
            f"{esc(title)}\n"
            f"<b>{side_it} ${t['usd']:,.0f}</b>{total} su "
            f"<b>{esc(str(t.get('outcome') or ''))}</b> "
            f"@ {price:.3f} (quota {dec:.2f}){who}"
        )

"""Tennis Value-Bet Monitor - FastAPI server."""
from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

from racing import INTERVAL as RACING_INTERVAL
from monitor import FAST_LOOP_SPORTS, GAME_LINE_SOURCES, ODDS_PROVIDERS, PROPS_DENSE_SECONDS, TennisMonitor
from propline_odds_client import EXTRA_FOOTBALL
from settlement import RESULTS_SINCE, Settler, summarize, under_current_rules

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("tennis-monitor")

REFRESH_MINUTES = int(os.environ.get("REFRESH_MINUTES", "10"))  # 6 refresh / ora
# Fast F1/MLB loop (prediction markets are keyless/free, so it doesn't consume
# any provider quota): alert latency is the priority, and a poll only fetches
# the games inside the 60-minute window, so poll every minute. 0 disables it
# (F1/MLB then run on the main loop). Tunable via F1_REFRESH_SECONDS.
F1_REFRESH_SECONDS = int(os.environ.get("F1_REFRESH_SECONDS", "60"))
# Result settlement of sent alerts (won/lost), from PropLine scores/box scores
# and Polymarket resolutions. 0 disables it.
SETTLE_MINUTES = int(os.environ.get("SETTLE_MINUTES", "30"))
# Whale monitor loop (keyless Polymarket Data API, one small request per poll
# thanks to the server-side size filter). 0 disables it.
WHALE_REFRESH_SECONDS = int(os.environ.get("WHALE_REFRESH_SECONDS", "30"))

mongo_url = os.environ["MONGO_URL"]
db_name = os.environ["DB_NAME"]
client = AsyncIOMotorClient(mongo_url)
db = client[db_name]

monitor = TennisMonitor(db)
scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await monitor.load_settings()
    await monitor.ensure_indexes()
    # REFRESH_MINUTES <= 0 disables the automatic scheduler: scans then happen
    # only when triggered (e.g. the frontend polls /api/refresh while open), so
    # no OddsPapi calls are burned when nobody is watching.
    if REFRESH_MINUTES > 0:
        scheduler.add_job(
            monitor.scan_once,
            trigger=IntervalTrigger(minutes=REFRESH_MINUTES),
            id="tennis-scan",
            next_run_time=datetime.now(timezone.utc),  # run immediately at startup
            max_instances=1,
            coalesce=True,
        )
        logger.info("Scan scheduled - every %d minutes", REFRESH_MINUTES)
    else:
        logger.info("Automatic scheduler disabled (REFRESH_MINUTES=%s) - scans are on-demand only", REFRESH_MINUTES)
    # Fast loop for sports whose data source is free (prediction markets):
    # F1/MLB scan every F1_REFRESH_SECONDS, independent of the paid
    # providers' cadence. Partial scans merge into the snapshot without
    # touching the main scan's status.
    if F1_REFRESH_SECONDS > 0:
        # The main scan leaves these sports to the fast loop.
        monitor.fast_loop_sports = FAST_LOOP_SPORTS
        scheduler.add_job(
            monitor.scan_once,
            trigger=IntervalTrigger(seconds=F1_REFRESH_SECONDS),
            id="pm-scan",
            next_run_time=datetime.now(timezone.utc),
            kwargs={"sports": FAST_LOOP_SPORTS, "update_state": False},
            max_instances=1,
            coalesce=True,
        )
        logger.info("Prediction-market fast loop scheduled - every %d seconds", F1_REFRESH_SECONDS)
    # Whale monitor: keyless Polymarket trade feed, independent of the odds scans
    # and the tracking toggle (gated only by whale_enabled inside scan_whales).
    if WHALE_REFRESH_SECONDS > 0:
        scheduler.add_job(
            monitor.scan_whales,
            trigger=IntervalTrigger(seconds=WHALE_REFRESH_SECONDS),
            id="whale-scan",
            next_run_time=datetime.now(timezone.utc),
            max_instances=1,
            coalesce=True,
        )
        logger.info("Whale monitor scheduled - every %d seconds", WHALE_REFRESH_SECONDS)
    # NBA props dense pre-tip window: a cheap tick that scans only when a
    # tip-off is 15-35 minutes away (lineup news), every PROPS_DENSE_SECONDS.
    if PROPS_DENSE_SECONDS > 0:
        scheduler.add_job(
            monitor.scan_props_dense,
            trigger=IntervalTrigger(seconds=PROPS_DENSE_SECONDS),
            id="props-dense",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=10),
            max_instances=1,
            coalesce=True,
        )
    # Horse racing (GB/IE, Betfair via PropLine, own key): the tick spends a
    # request only while a race is due off within RACING_WINDOW_MIN.
    if RACING_INTERVAL > 0:
        scheduler.add_job(
            monitor.scan_racing,
            trigger=IntervalTrigger(seconds=RACING_INTERVAL),
            id="racing",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20),
            max_instances=1,
            coalesce=True,
        )
    # Betfair money flow: cheap minute tick, calls OddsPapi only at checkpoints.
    scheduler.add_job(
        monitor.scan_money_flow,
        trigger=IntervalTrigger(seconds=60),
        id="money-flow",
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        max_instances=1,
        coalesce=True,
    )
    if SETTLE_MINUTES > 0:
        scheduler.add_job(
            _settle_alerts,
            trigger=IntervalTrigger(minutes=SETTLE_MINUTES),
            id="settle",
            next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
            max_instances=1,
            coalesce=True,
        )
        logger.info("Alert settlement scheduled - every %d minutes", SETTLE_MINUTES)
    # Start once, after both jobs are registered: the fast F1/MLB loop must
    # still run when REFRESH_MINUTES=0 (on-demand main scan), which the old
    # start-inside-the-REFRESH_MINUTES-branch placement silently skipped.
    if scheduler.get_jobs():
        scheduler.start()
        logger.info("Scheduler started")
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await monitor.close()
        client.close()


app = FastAPI(title="Tennis Value Monitor", lifespan=lifespan)
api = APIRouter(prefix="/api")


# ---- Models ----------------------------------------------------------------

class SettingsIn(BaseModel):
    drop_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    football_drop_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    props_drop_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    tracking_enabled: bool | None = None
    tennis_enabled: bool | None = None
    basketball_enabled: bool | None = None
    football_enabled: bool | None = None
    hockey_enabled: bool | None = None
    nfl_enabled: bool | None = None
    darts_enabled: bool | None = None
    volley_enabled: bool | None = None
    f1_enabled: bool | None = None
    mlb_enabled: bool | None = None
    nba_props_enabled: bool | None = None
    props_nba_enabled: bool | None = None
    props_seriea_enabled: bool | None = None
    props_epl_enabled: bool | None = None
    props_ucl_enabled: bool | None = None
    props_uel_enabled: bool | None = None
    props_uecl_enabled: bool | None = None
    props_unl_enabled: bool | None = None
    outright_enabled: bool | None = None
    whale_enabled: bool | None = None
    whale_min_usd: float | None = Field(default=None, ge=0.0)
    provider: str | None = None
    football_provider: str | None = None
    game_line_source: str | None = None
    football_extra_leagues: list[str] | None = None
    football_east_enabled: bool | None = None
    moneyflow_enabled: bool | None = None
    moneyflow_api_key: str | None = None
    racing_enabled: bool | None = None
    racing_api_key: str | None = None
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    oddspapi_api_key: str | None = None
    theoddsapi_api_key: str | None = None
    propline_api_key: str | None = None
    propline_odds_api_key: str | None = None


class SettingsOut(BaseModel):
    drop_threshold: float
    football_drop_threshold: float
    props_drop_threshold: float
    tracking_enabled: bool
    tennis_enabled: bool
    basketball_enabled: bool
    football_enabled: bool
    hockey_enabled: bool
    nfl_enabled: bool
    darts_enabled: bool
    volley_enabled: bool
    f1_enabled: bool
    mlb_enabled: bool
    nba_props_enabled: bool
    props_nba_enabled: bool
    props_seriea_enabled: bool
    props_epl_enabled: bool
    props_ucl_enabled: bool
    props_uel_enabled: bool
    props_uecl_enabled: bool
    props_unl_enabled: bool
    outright_enabled: bool
    whale_enabled: bool
    whale_min_usd: float
    provider: str
    football_provider: str
    game_line_source: str
    football_extra_leagues: list[str]
    football_east_enabled: bool
    moneyflow_enabled: bool
    moneyflow_status: str | None = None
    racing_enabled: bool = False
    racing_status: str | None = None
    providers: list[str]
    telegram_configured: bool
    refresh_minutes: int
    # Masked hint of the active OddsPapi key (last 4 chars) so the dashboard can
    # confirm which key is live without ever exposing the full value.
    oddspapi_key_hint: str | None
    theoddsapi_key_hint: str | None
    propline_key_hint: str | None
    # Result of the last PropLine request ("✓ key valida · N richieste rimaste
    # oggi" / "✗ key rifiutata ..."), so a bad key is visible in Settings.
    propline_status: str | None = None
    # Same for the separate PropLine key used for the Pinnacle game lines.
    propline_odds_key_hint: str | None = None
    moneyflow_key_hint: str | None = None
    racing_key_hint: str | None = None
    propline_odds_status: str | None = None


class StatusOut(BaseModel):
    last_scan_at: str | None
    last_scan_error: str | None
    last_scan_stats: dict[str, Any]
    next_scan_at: str | None
    refresh_minutes: int
    drop_threshold: float
    football_drop_threshold: float
    props_drop_threshold: float
    tracking_enabled: bool
    tennis_enabled: bool
    basketball_enabled: bool
    football_enabled: bool
    hockey_enabled: bool
    nfl_enabled: bool
    darts_enabled: bool
    volley_enabled: bool
    f1_enabled: bool
    mlb_enabled: bool
    nba_props_enabled: bool
    props_nba_enabled: bool
    props_seriea_enabled: bool
    props_epl_enabled: bool
    props_ucl_enabled: bool
    props_uel_enabled: bool
    props_uecl_enabled: bool
    props_unl_enabled: bool
    outright_enabled: bool
    whale_enabled: bool
    provider: str
    football_provider: str
    game_line_source: str
    football_extra_leagues: list[str]
    football_east_enabled: bool
    moneyflow_enabled: bool
    moneyflow_status: str | None = None
    racing_enabled: bool = False
    racing_status: str | None = None
    # True only while PropLine actually serves the game lines (source set to
    # PropLine AND its key present; otherwise OddsPapi still does).
    game_lines_via_propline: bool = False
    use_mock_data: bool
    requests_remaining: int | None
    quota_warning: str | None
    last_key_rotation_at: str | None
    last_key_rotation_error: str | None
    # PropLine daily quota as of its last response (dashboard counter).
    propline_requests_remaining: int | None = None
    propline_daily_limit: int | None = None
    propline_status: str | None = None
    propline_checked_at: str | None = None
    propline_odds_requests_remaining: int | None = None
    propline_odds_daily_limit: int | None = None
    propline_odds_status: str | None = None
    propline_odds_checked_at: str | None = None


class TrackingIn(BaseModel):
    enabled: bool


# ---- Endpoints -------------------------------------------------------------

LOW_QUOTA_THRESHOLD = 20  # warn when The Odds API credits fall to/below this

_PROVIDER_LABELS = {"theoddsapi": "The Odds API", "oddspapi": "OddsPapi",
                    "propline": "PropLine props", "propline_odds": "PropLine quote"}


def _quota_warning() -> str | None:
    """Human message if any in-use provider is out of / low on quota."""
    # The client actually serving each sport this cycle (the scan plan swaps
    # OddsPapi for PropLine while PropLine is the game-line source).
    in_use = {prov for sport, prov, _ in monitor._scan_plan()
              if sport in ("tennis", "basketball", "football", "hockey", "volley", "nfl")}
    if monitor.football_enabled and monitor.football_east_enabled:
        in_use.add("oddspapi")  # Eastern-European leagues: OddsPapi only
    if ((monitor.props_nba_enabled or monitor.props_seriea_enabled
         or monitor.props_epl_enabled or monitor.props_ucl_enabled
         or monitor.props_uel_enabled or monitor.props_uecl_enabled
         or monitor.props_unl_enabled)
            and monitor.clients["propline"].api_key):
        in_use.add("propline")  # NBA book props
    msgs = []
    for key in sorted(in_use):
        client = monitor.clients.get(key)
        if client is None or client.use_mock:
            continue
        label = _PROVIDER_LABELS.get(key, key)
        if getattr(client, "quota_exhausted", False):
            msgs.append(f"{label}: quota esaurita")
        elif client.requests_remaining is not None and client.requests_remaining <= LOW_QUOTA_THRESHOLD:
            msgs.append(f"{label}: {client.requests_remaining} crediti rimasti")
    return " · ".join(msgs) if msgs else None


@app.get("/")
async def health():
    """Plain health check at the root so Render's health probe passes."""
    return {"service": "tennis-value-monitor", "status": "ok"}


@api.get("/")
async def root():
    return {"service": "tennis-value-monitor", "status": "ok"}


@api.get("/status", response_model=StatusOut)
async def get_status():
    job = scheduler.get_job("tennis-scan")
    next_run = job.next_run_time.isoformat() if job and job.next_run_time else None
    return StatusOut(
        last_scan_at=monitor.last_scan_at.isoformat() if monitor.last_scan_at else None,
        last_scan_error=monitor.last_scan_error,
        last_scan_stats=monitor.last_scan_stats,
        next_scan_at=next_run,
        refresh_minutes=REFRESH_MINUTES,
        drop_threshold=monitor.drop_threshold,
        football_drop_threshold=monitor.football_drop_threshold,
        props_drop_threshold=monitor.props_drop_threshold,
        tracking_enabled=monitor.tracking_enabled,
        tennis_enabled=monitor.tennis_enabled,
        basketball_enabled=monitor.basketball_enabled,
        football_enabled=monitor.football_enabled,
        hockey_enabled=monitor.hockey_enabled,
        nfl_enabled=monitor.nfl_enabled,
        darts_enabled=monitor.darts_enabled,
        volley_enabled=monitor.volley_enabled,
        f1_enabled=monitor.f1_enabled,
        mlb_enabled=monitor.mlb_enabled,
        nba_props_enabled=monitor.nba_props_enabled,
        props_nba_enabled=monitor.props_nba_enabled,
        props_seriea_enabled=monitor.props_seriea_enabled,
        props_epl_enabled=monitor.props_epl_enabled,
        props_ucl_enabled=monitor.props_ucl_enabled,
        props_uel_enabled=monitor.props_uel_enabled,
        props_uecl_enabled=monitor.props_uecl_enabled,
        props_unl_enabled=monitor.props_unl_enabled,
        outright_enabled=monitor.outright_enabled,
        whale_enabled=monitor.whale_enabled,
        provider=monitor.provider,
        football_provider=monitor.football_provider,
        game_line_source=monitor.game_line_source,
        football_extra_leagues=monitor.football_extra_leagues,
        football_east_enabled=monitor.football_east_enabled,
        moneyflow_enabled=monitor.money_flow.enabled,
        moneyflow_status=monitor.money_flow.status,
        racing_enabled=monitor.racing.enabled,
        racing_status=monitor.racing.status,
        game_lines_via_propline=monitor.game_lines_via_propline,
        use_mock_data=monitor.client.use_mock,
        requests_remaining=monitor.client.requests_remaining,
        quota_warning=_quota_warning(),
        last_key_rotation_at=monitor.last_rotation_at.isoformat() if monitor.last_rotation_at else None,
        last_key_rotation_error=monitor.last_rotation_error,
        **_propline_quota("propline"),
        **_propline_quota("propline_odds"),
    )


@api.get("/snapshot")
async def get_snapshot():
    snap = await db.snapshots.find_one({"_id": "latest"}, {"_id": 0})
    if not snap:
        return {
            "updated_at": None,
            "provider": monitor.provider,
            "drop_threshold": monitor.drop_threshold,
            "tracking_enabled": monitor.tracking_enabled,
            "matches": [],
        }
    # Matches are stored per sport (each loop writes only its own sports);
    # flatten them for the dashboard, hiding sports that are toggled off.
    by_sport = snap.pop("by_sport", None)
    if by_sport:
        snap["matches"] = [m for sport, ms in by_sport.items()
                           if monitor.sport_enabled(sport) for m in (ms or [])]
    return snap


@api.get("/alerts")
async def list_alerts(limit: int = 50, detail: bool = False):
    # The Telegram HTML text, raw response and per-book moves aren't rendered by
    # the dashboard: leave them out of the payload it polls every few seconds.
    # `detail=true` adds the text and the moves, for analysing alerts by book.
    limit = max(1, min(limit, 500))
    projection = {"_id": 0, "telegram_response": 0}
    if not detail:
        projection.update({"message": 0, "steam_moves": 0, "steam_flat": 0,
                           "lines.steam_moves": 0, "lines.steam_flat": 0})
    docs = await db.alerts.find(
        {}, projection
    ).sort("created_at", -1).to_list(limit)
    return {"alerts": docs}


async def _settle_alerts() -> dict:
    try:
        res = await Settler(db, monitor.clients["propline"]).run()
        if res.get("settled"):
            logger.info("settlement: %s", res)
        return res
    except Exception as e:
        logger.exception("settlement failed")
        return {"error": str(e)}


@api.get("/results/summary")
async def results_summary(days: int | None = None):
    """Won/lost totals, hit rate and flat-stake profit/ROI of the drop alerts,
    overall and per source (Pinnacle / props / Polymarket): those sent under
    the current rules, or every alert of the last `days` days if given."""
    if days is None:
        since = RESULTS_SINCE
    else:
        days = max(1, min(days, 365))
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = await db.alerts.find(
        {"type": "drop", "created_at": {"$gte": since}},
        {"_id": 0, "type": 1, "provider": 1, "sport": 1, "result": 1, "created_at": 1,
         "result_profit": 1, "market_name": 1, "lines": 1}).to_list(10000)
    if days is None:
        rows = [r for r in rows if under_current_rules(r)]
    return {"days": days, "since": since, **summarize(rows)}


@api.post("/settle")
async def settle_now():
    """Run the result settlement now (normally every SETTLE_MINUTES)."""
    return await _settle_alerts()


@api.post("/refresh")
async def manual_refresh():
    # Force a scan on demand even if tracking is currently paused.
    stats = await monitor.scan_once(force=True)
    return {"ok": True, "stats": stats}


@api.post("/tracking")
async def set_tracking(body: TrackingIn):
    enabled = await monitor.set_tracking(body.enabled)
    return {"tracking_enabled": enabled}


def _settings_out() -> SettingsOut:
    op_key = monitor.clients["oddspapi"].api_key
    toa_key = monitor.clients["theoddsapi"].api_key
    pl_key = monitor.clients["propline"].api_key
    plo_key = monitor.clients["propline_odds"].api_key
    mf_key = monitor.money_flow.api_key
    rc_key = monitor.racing.api_key
    return SettingsOut(
        propline_odds_key_hint=f"…{plo_key[-4:]}" if plo_key else None,
        moneyflow_key_hint=f"…{mf_key[-4:]}" if mf_key else None,
        racing_key_hint=f"…{rc_key[-4:]}" if rc_key else None,
        propline_odds_status=_propline_status("propline_odds"),
        game_line_source=monitor.game_line_source,
        football_extra_leagues=monitor.football_extra_leagues,
        football_east_enabled=monitor.football_east_enabled,
        moneyflow_enabled=monitor.money_flow.enabled,
        moneyflow_status=monitor.money_flow.status,
        racing_enabled=monitor.racing.enabled,
        racing_status=monitor.racing.status,
        oddspapi_key_hint=f"…{op_key[-4:]}" if op_key else None,
        theoddsapi_key_hint=f"…{toa_key[-4:]}" if toa_key else None,
        propline_key_hint=f"…{pl_key[-4:]}" if pl_key else None,
        propline_status=_propline_status("propline"),
        drop_threshold=monitor.drop_threshold,
        football_drop_threshold=monitor.football_drop_threshold,
        props_drop_threshold=monitor.props_drop_threshold,
        tracking_enabled=monitor.tracking_enabled,
        tennis_enabled=monitor.tennis_enabled,
        basketball_enabled=monitor.basketball_enabled,
        football_enabled=monitor.football_enabled,
        hockey_enabled=monitor.hockey_enabled,
        nfl_enabled=monitor.nfl_enabled,
        darts_enabled=monitor.darts_enabled,
        volley_enabled=monitor.volley_enabled,
        f1_enabled=monitor.f1_enabled,
        mlb_enabled=monitor.mlb_enabled,
        nba_props_enabled=monitor.nba_props_enabled,
        props_nba_enabled=monitor.props_nba_enabled,
        props_seriea_enabled=monitor.props_seriea_enabled,
        props_epl_enabled=monitor.props_epl_enabled,
        props_ucl_enabled=monitor.props_ucl_enabled,
        props_uel_enabled=monitor.props_uel_enabled,
        props_uecl_enabled=monitor.props_uecl_enabled,
        props_unl_enabled=monitor.props_unl_enabled,
        outright_enabled=monitor.outright_enabled,
        whale_enabled=monitor.whale_enabled,
        whale_min_usd=monitor.whale_min_usd,
        provider=monitor.provider,
        football_provider=monitor.football_provider,
        # Only the general odds providers are selectable for tennis/football
        # ('prediction' and 'propline' are sport-specific).
        providers=list(ODDS_PROVIDERS),
        telegram_configured=bool(monitor.telegram.token and monitor.telegram.chat_id),
        refresh_minutes=REFRESH_MINUTES,
    )


@api.get("/settings", response_model=SettingsOut)
async def get_settings():
    return _settings_out()


def _propline_quota(name: str) -> dict:
    """Daily-quota fields of one PropLine client ('propline' = props key,
    'propline_odds' = game-lines key), prefixed with its name."""
    pl = monitor.clients.get(name)
    if pl is None or not getattr(pl, "api_key", None):
        return {}
    ok_at = getattr(pl, "last_ok_at", None)
    return {
        f"{name}_requests_remaining": getattr(pl, "requests_remaining", None),
        f"{name}_daily_limit": getattr(pl, "daily_limit", None),
        f"{name}_status": _propline_status(name),
        f"{name}_checked_at": (datetime.fromtimestamp(ok_at, tz=timezone.utc).isoformat()
                               if ok_at else None),
    }


def _propline_status(name: str) -> str | None:
    fn = getattr(monitor.clients.get(name), "status_text", None)
    return fn() if callable(fn) else None


def _clean_key(raw: str | None) -> str | None:
    """Normalize a pasted API key. Accepts the bare key or the whole sample
    command PropLine e-mails ('curl "https://...&apiKey=KEY"'): the key is
    extracted from it. Blank -> None (unchanged)."""
    if raw is None:
        return None
    raw = raw.strip().strip('"').strip("'").strip()
    m = re.search(r"apiKey=([A-Za-z0-9_-]+)", raw)
    if m:
        return m.group(1)
    return raw or None


@api.put("/settings", response_model=SettingsOut)
async def update_settings(body: SettingsIn):
    if body.provider is not None and body.provider not in ODDS_PROVIDERS:
        raise HTTPException(400, f"Unknown provider: {body.provider}")
    if body.football_provider is not None and body.football_provider not in ODDS_PROVIDERS:
        raise HTTPException(400, f"Unknown football_provider: {body.football_provider}")
    if body.game_line_source is not None and body.game_line_source not in GAME_LINE_SOURCES:
        raise HTTPException(400, f"Unknown game_line_source: {body.game_line_source}")
    bad = [i for i in body.football_extra_leagues or [] if i not in EXTRA_FOOTBALL]
    if bad:
        raise HTTPException(400, f"Unknown football league: {bad}")
    await monitor.save_settings(
        drop_threshold=body.drop_threshold,
        football_drop_threshold=body.football_drop_threshold,
        props_drop_threshold=body.props_drop_threshold,
        tracking_enabled=body.tracking_enabled,
        tennis_enabled=body.tennis_enabled,
        basketball_enabled=body.basketball_enabled,
        football_enabled=body.football_enabled,
        hockey_enabled=body.hockey_enabled,
        nfl_enabled=body.nfl_enabled,
        darts_enabled=body.darts_enabled,
        volley_enabled=body.volley_enabled,
        f1_enabled=body.f1_enabled,
        mlb_enabled=body.mlb_enabled,
        nba_props_enabled=body.nba_props_enabled,
        props_nba_enabled=body.props_nba_enabled,
        props_seriea_enabled=body.props_seriea_enabled,
        props_epl_enabled=body.props_epl_enabled,
        props_ucl_enabled=body.props_ucl_enabled,
        props_uel_enabled=body.props_uel_enabled,
        props_uecl_enabled=body.props_uecl_enabled,
        props_unl_enabled=body.props_unl_enabled,
        outright_enabled=body.outright_enabled,
        whale_enabled=body.whale_enabled,
        whale_min_usd=body.whale_min_usd,
        provider=body.provider,
        football_provider=body.football_provider,
        game_line_source=body.game_line_source,
        football_extra_leagues=body.football_extra_leagues,
        football_east_enabled=body.football_east_enabled,
        moneyflow_enabled=body.moneyflow_enabled,
        moneyflow_api_key=_clean_key(body.moneyflow_api_key),
        racing_enabled=body.racing_enabled,
        racing_api_key=_clean_key(body.racing_api_key),
        telegram_token=body.telegram_token,
        telegram_chat_id=body.telegram_chat_id,
        oddspapi_api_key=(body.oddspapi_api_key.strip() or None)
        if body.oddspapi_api_key is not None else None,
        theoddsapi_api_key=(body.theoddsapi_api_key.strip() or None)
        if body.theoddsapi_api_key is not None else None,
        propline_api_key=_clean_key(body.propline_api_key),
        propline_odds_api_key=_clean_key(body.propline_odds_api_key),
    )
    for name, sent in (("propline", body.propline_api_key),
                       ("propline_odds", body.propline_odds_api_key)):
        pl = monitor.clients.get(name)
        if sent and getattr(pl, "api_key", None) and hasattr(pl, "check_key"):
            await pl.check_key()
    if body.racing_api_key and monitor.racing.api_key:
        monitor.racing._schedule = None
        await monitor.racing._race_times()  # one request: validates the key, loads the race list
    return _settings_out()


@api.get("/moneyflow")
async def money_flow_recent():
    """Betfair money-flow photos of the last 12 h (dashboard panel)."""
    return {"photos": await monitor.money_flow.recent(),
            "status": monitor.money_flow.status,
            "enabled": monitor.money_flow.enabled,
            "has_key": bool(monitor.money_flow.api_key)}


@api.get("/racing")
async def racing_recent():
    """Horse racing steam alerts of the last 12 h (dashboard panel)."""
    now = int(datetime.now(timezone.utc).timestamp())
    board = monitor.racing.board
    board = {**board, "races": [r for r in board.get("races") or [] if r["off"] > now]}
    return {"alerts": await monitor.racing.recent(),
            "board": board,
            "status": monitor.racing.status,
            "enabled": monitor.racing.enabled,
            "has_key": bool(monitor.racing.api_key)}


@api.post("/propline/check")
async def propline_check(which: str = "props"):
    """Test a PropLine key with one request (dashboard button): the props
    key, or with which=odds the game-lines key."""
    return await monitor.clients["propline_odds" if which == "odds" else "propline"].check_key()


@api.post("/telegram/test")
async def telegram_test():
    result = await monitor.telegram.send_message(
        "✅ Tennis Value Monitor · test alert. Se leggi questo messaggio, il bot Telegram è collegato correttamente."
    )
    return {"ok": bool(result.get("ok")), "response": result}


@api.post("/mock/{enabled}")
async def toggle_mock(enabled: bool):
    """Toggle mock data mode for demo / when the API key is not active."""
    for c in monitor.clients.values():
        c.use_mock = enabled
    return {"use_mock_data": monitor.client.use_mock}


app.include_router(api)

# Strip whitespace so "https://a, https://b" (a common footgun) still works.
_cors_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    # Wildcard origins can't be combined with credentials (browsers reject
    # `Access-Control-Allow-Origin: *` on credentialed requests, and Starlette
    # then drops the header entirely). The API is token-free and the frontend
    # sends no cookies, so only enable credentials when origins are explicit.
    allow_credentials="*" not in _cors_origins,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

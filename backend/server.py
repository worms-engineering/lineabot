"""Tennis Value-Bet Monitor - FastAPI server."""
from __future__ import annotations

import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

from monitor import FAST_LOOP_SPORTS, GAME_LINE_SOURCES, ODDS_PROVIDERS, TennisMonitor
from settlement import RESULTS_SINCE, Settler, summarize, under_current_rules

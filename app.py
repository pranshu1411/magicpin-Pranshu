"""Vercel FastAPI entry point."""

import os

from vera.api import app

if os.getenv("VERCEL") and not os.getenv("DATABASE_URL", "").strip():
    raise RuntimeError("Set DATABASE_URL before deploying Vera to Vercel.")

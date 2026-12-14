import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"
APRIL = "2026-04-26T10:35:00Z"
NOVEMBER = "2026-11-04T10:00:00Z"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def seed():
    categories = {path.stem: read(path) for path in (DATA / "categories").glob("*.json")}
    sets = [read(DATA / f"{name}_seed.json")[name] for name in ("merchants", "customers", "triggers")]
    return categories, *sets

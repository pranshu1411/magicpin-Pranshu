"""Generate the canonical pairs with the supplied script and render the export."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot import compose


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate(rows):
    if [row.get("test_id") for row in rows] != [f"T{i:02d}" for i in range(1, 31)]:
        raise ValueError("The submission requires exactly T01 through T30 in order.")
    for row in rows:
        if set(row) != {"test_id", "body", "cta", "send_as", "suppression_key", "rationale"}:
            raise ValueError(f"Invalid submission shape for {row['test_id']}.")
        if not row["rationale"] or not row["suppression_key"]:
            raise ValueError(f"Missing rationale or suppression key for {row['test_id']}.")
        if not row["body"] and not (row["cta"] == "none" and row["rationale"].startswith("Suppressed.")):
            raise ValueError(f"Missing body or explicit suppression for {row['test_id']}.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--expanded", type=Path, default=ROOT / ".generated")
    parser.add_argument("--out", type=Path, default=ROOT / "submission.jsonl")
    args = parser.parse_args()
    expanded = args.expanded.resolve()
    seeds = ROOT / "dataset"
    if expanded == seeds or seeds in expanded.parents:
        parser.error("Use a separate output directory outside the original dataset.")
    subprocess.run([sys.executable, "-X", "utf8", str(seeds / "generate_dataset.py"),
                    "--seed-dir", str(seeds), "--out", str(expanded)], check=True)
    rows = []
    for pair in read(expanded / "test_pairs.json")["pairs"]:
        trigger = read(expanded / "triggers" / f"{pair['trigger_id']}.json")
        merchant = read(expanded / "merchants" / f"{pair['merchant_id']}.json")
        category = read(expanded / "categories" / f"{merchant['category_slug']}.json")
        customer_id = pair["customer_id"]
        customer = read(expanded / "customers" / f"{customer_id}.json") if customer_id else None
        rows.append({"test_id": pair["test_id"], **compose(category, merchant, trigger, customer)})
    validate(rows)
    args.out.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    suppressed = sum(not row["body"] for row in rows)
    print(f"Wrote {len(rows)} entries to {args.out} ({suppressed} suppressed).")


if __name__ == "__main__":
    main()

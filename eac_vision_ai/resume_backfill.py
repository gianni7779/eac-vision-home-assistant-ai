"""Resume unfinished archive recovery after an add-on restart.

Runs separately from the NVR server, at low priority. A completed day is never
rescanned; backfill.py checkpoints after every ten clips and deduplicates events.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

DATA = Path("/data")
BACKFILL = Path("/opt/eac/backfill.py")
DAY_PATTERN = re.compile(r"ai_backfill_(\d{4}-\d{2}-\d{2})\.json\Z")


def pending_days() -> list[str]:
    days = []
    for path in DATA.glob("ai_backfill_*.json"):
        match = DAY_PATTERN.fullmatch(path.name)
        if not match:
            continue
        try:
            day = date.fromisoformat(match.group(1))
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(state, dict) and state.get("finished") is False and 0 <= (date.today() - day).days <= 7:
            days.append(match.group(1))
    return sorted(days)


def main() -> None:
    for day in pending_days():
        log_path = DATA / f"ai_backfill_{day}.log"
        with log_path.open("a", encoding="utf-8") as log:
            print(f"Resuming unfinished archive recovery for {day}", file=log, flush=True)
            subprocess.run(
                ["nice", "-n", "19", sys.executable, str(BACKFILL), "--day", day],
                cwd=str(BACKFILL.parent), stdout=log, stderr=subprocess.STDOUT,
                check=False,
            )


if __name__ == "__main__":
    main()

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
DETAIL_PATTERN = re.compile(r"ai_backfill_detail_(\d{2})-(\d{2})_(\d{4}-\d{2}-\d{2})\.json\Z")


def pending_jobs() -> list[tuple[str, list[str], Path]]:
    detail = []
    general = []
    for path in DATA.glob("ai_backfill_*.json"):
        match = DAY_PATTERN.fullmatch(path.name)
        focused = DETAIL_PATTERN.fullmatch(path.name)
        if not match and not focused:
            continue
        try:
            day_text = match.group(1) if match else focused.group(3)
            day = date.fromisoformat(day_text)
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(state, dict) and state.get("finished") is False and 0 <= (date.today() - day).days <= 7:
            if focused:
                start, end = int(focused.group(1)), int(focused.group(2))
                if 0 <= start < end <= 24:
                    detail.append((day_text, ["--day", day_text, "--from-hour", str(start),
                                              "--to-hour", str(end), "--fps", "5", "--force-every-ms",
                                              "2500", "--rescan", "--pause-seconds", "1"],
                                   DATA / f"ai_backfill_detail_{start:02d}-{end:02d}_{day_text}.log"))
            else:
                general.append((day_text, ["--day", day_text], DATA / f"ai_backfill_{day_text}.log"))
    return sorted(detail) + sorted(general)


def main() -> None:
    for day, args, log_path in pending_jobs():
        with log_path.open("a", encoding="utf-8") as log:
            print(f"Resuming unfinished archive recovery for {day}", file=log, flush=True)
            subprocess.run(
                ["nice", "-n", "19", sys.executable, str(BACKFILL), *args],
                cwd=str(BACKFILL.parent), stdout=log, stderr=subprocess.STDOUT,
                check=False,
            )


if __name__ == "__main__":
    main()

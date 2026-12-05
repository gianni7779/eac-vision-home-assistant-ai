#!/bin/sh
set -eu
python3 /opt/eac/resume_backfill.py &
exec python3 /opt/eac/server.py

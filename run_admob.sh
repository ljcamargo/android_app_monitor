#!/bin/bash
# DEPRECATED — renamed to ./admob_report.sh (AdMob only, self-healing auth).
# For the complete weekly run use ./weekly_report.sh.
echo "note: run_admob.sh is deprecated; forwarding to admob_report.sh" >&2
exec "$(dirname "$0")/admob_report.sh" "$@"

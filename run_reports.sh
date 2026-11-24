#!/bin/bash
# DEPRECATED — renamed to ./vitals_report.sh (Play vitals + engagement, no AdMob).
# For the complete weekly run use ./weekly_report.sh.
echo "note: run_reports.sh is deprecated; forwarding to vitals_report.sh" >&2
exec "$(dirname "$0")/vitals_report.sh" "$@"

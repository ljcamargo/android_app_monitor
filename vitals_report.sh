#!/bin/bash
# vitals_report.sh — Play vitals + engagement only (no AdMob).
#
# Component helper. For the normal weekly run use ./weekly_report.sh, which does
# this AND AdMob and joins everything into one report per app.
#
# Usage:
#   ./vitals_report.sh                      # 6 weeks of vitals + reports
#   ./vitals_report.sh --days 28 --reviews  # shorter window + user reviews
#   ./vitals_report.sh --fetch-only         # fetch only, report later
#   ./vitals_report.sh -- --only org.example.app   # args after -- go to generate_report.py
set -u

DAYS=42
FETCH_ONLY=0
FETCH_ARGS=()
REPORT_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --days)        DAYS="$2"; shift 2 ;;
        --days=*)      DAYS="${1#*=}"; shift ;;
        --fetch-only)  FETCH_ONLY=1; shift ;;
        --reviews)     FETCH_ARGS+=("$1"); shift ;;
        --reviews-count|--reviews-days) FETCH_ARGS+=("$1" "$2"); shift 2 ;;
        --reviews-count=*|--reviews-days=*|--reviews-only) FETCH_ARGS+=("$1"); shift ;;
        --packages|--fast) FETCH_ARGS+=("$1"); shift ;;
        --packages=*)  FETCH_ARGS+=("$1"); shift ;;
        --)            shift; REPORT_ARGS+=("$@"); break ;;
        -h|--help)     sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)             REPORT_ARGS+=("$1"); shift ;;
    esac
done

cd "$(dirname "$0")" || exit 1
[ -f .env ] || { echo "Error: .env not found (copy .env.example to .env)."; exit 1; }

echo "==> Fetching Play vitals (${DAYS} days)"
python3 fetch_data.py --days "$DAYS" "${FETCH_ARGS[@]+"${FETCH_ARGS[@]}"}" || exit 1

echo "==> Fetching Play Console engagement"
python3 fetch_play_console.py --days "$DAYS" || echo "    ! engagement fetch failed (non-fatal)"

if [ "$FETCH_ONLY" = "1" ]; then
    echo "==> --fetch-only: skipping reports"
    exit 0
fi

echo "==> Generating reports (AdMob auto-detected if present)"
python3 generate_report.py "${REPORT_ARGS[@]+"${REPORT_ARGS[@]}"}"

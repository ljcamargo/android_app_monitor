#!/bin/bash
# admob_report.sh — AdMob only (self-healing auth).
#
# Component helper. For the normal weekly run use ./weekly_report.sh, which
# includes this and merges the result into the per-app reports.
#
# It checks the refresh token first; if Google rejected it, the OAuth flow is
# started automatically and the new token is written to .env (you only confirm
# in the browser).
#
# Usage:
#   ./admob_report.sh                 # 56 days, discover ad units, fetch + report
#   ./admob_report.sh --days 7        # shorter window
#   ./admob_report.sh --fetch-only    # only save JSON
#   ./admob_report.sh --reauth        # force a new OAuth token first
set -u

DAYS=56
FETCH_ONLY=0
FORCE_REAUTH=0
EXTRA_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --days)       DAYS="$2"; shift 2 ;;
        --days=*)     DAYS="${1#*=}"; shift ;;
        --fetch-only) FETCH_ONLY=1; shift ;;
        --reauth)     FORCE_REAUTH=1; shift ;;
        -h|--help)    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)            EXTRA_ARGS+=("$1"); shift ;;
    esac
done

cd "$(dirname "$0")" || exit 1
[ -f .env ] || { echo "Error: .env not found (copy .env.example to .env)."; exit 1; }

if [ "$FORCE_REAUTH" = "1" ]; then
    python3 admob_oauth_setup.py || { echo "OAuth setup failed."; exit 1; }
else
    python3 fetch_admob.py --check-auth
    RC=$?
    case "$RC" in
        0) ;;
        3) echo "==> Refresh token rejected — starting the OAuth flow."
           [ -t 0 ] || { echo "No terminal attached; run ./admob_report.sh --reauth interactively."; exit 1; }
           python3 admob_oauth_setup.py || { echo "OAuth setup failed."; exit 1; } ;;
        4) echo "AdMob is not configured. See README → AdMob OAuth Setup."; exit 1 ;;
        *) echo "AdMob auth check failed (network/API/account)."; exit 1 ;;
    esac
fi

if [ "$FETCH_ONLY" = "1" ]; then
    python3 fetch_admob.py --days "$DAYS" --discover --fetch-only "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"
else
    python3 fetch_admob.py --days "$DAYS" --discover "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"
fi

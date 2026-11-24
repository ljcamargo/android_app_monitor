#!/bin/bash
# weekly_report.sh — ONE command for the whole pipeline.
#
# Designed to be run **weekly**, while fetching a **multi-week window** so that
# analysis.py can separate a trend from week-to-week noise (a 7-day window is
# reported as "insufficient data" by design).
#
#   1. AdMob auth preflight → if the refresh token was rejected, run the OAuth
#      setup (you just confirm in the browser) and write the new token to .env.
#      If that fails, AdMob is skipped with a warning and everything else still runs.
#   2. Fetch Play vitals (+ optional reviews), auto-detecting optional metric sets.
#   3. Fetch Play Console engagement exports (installs, installed base, ratings, store).
#   4. Fetch AdMob (chunked automatically for long windows).
#   5. Generate one report per app, joining every source that covers the period.
#
# Usage:
#   ./weekly_report.sh                      # 6 weeks of vitals, 8 weeks of AdMob
#   ./weekly_report.sh --reviews            # + user reviews
#   ./weekly_report.sh --days 28            # shorter window
#   ./weekly_report.sh --no-admob           # skip AdMob entirely
#   ./weekly_report.sh --fetch-only         # fetch data, no LLM calls
#   ./weekly_report.sh --local              # local LLM instead of the HTTP provider
#   ./weekly_report.sh --auth-only          # only renew/verify the AdMob token, then stop
#   ./weekly_report.sh --no-browser         # print the OAuth URL instead of opening a browser
#   ./weekly_report.sh -- --only org.example.app    # args after -- go to generate_report.py
#
# Anything after "--" is forwarded verbatim to generate_report.py.
set -u

DAYS=42                # vitals window (6 weeks)
AUTH_ONLY=0            # stop after the AdMob auth step (handy to just renew the token)
AUTH_ARGS=()           # forwarded to admob_oauth_setup.py (--no-browser, --timeout …)
ADMOB_DAYS=""          # defaults to max(DAYS, 56) — AdMob is exact data, so trends are cheap
DO_VITALS=1
DO_ADMOB=1
DO_ENGAGEMENT=1
FETCH_ONLY=0
REVIEWS=0              # user reviews are opt-in (--reviews): needs the androidpublisher scope
FETCH_ARGS=()
REPORT_ARGS=()

usage() {
    # print the leading comment block (the docstring above)
    awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 && !/^#/ {exit}' "$0"
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --days)          DAYS="$2"; shift 2 ;;
        --days=*)        DAYS="${1#*=}"; shift ;;
        --admob-days)    ADMOB_DAYS="$2"; shift 2 ;;
        --admob-days=*)  ADMOB_DAYS="${1#*=}"; shift ;;
        --no-admob)      DO_ADMOB=0; shift ;;
        --auth-only)     AUTH_ONLY=1; shift ;;
        --no-browser)    AUTH_ARGS+=(--no-browser); shift ;;
        --oauth-timeout) AUTH_ARGS+=(--timeout "$2"); shift 2 ;;
        --oauth-timeout=*) AUTH_ARGS+=(--timeout "${1#*=}"); shift ;;
        --no-vitals)     DO_VITALS=0; shift ;;
        --no-engagement) DO_ENGAGEMENT=0; shift ;;
        --fetch-only)    FETCH_ONLY=1; shift ;;
        --reviews)       REVIEWS=1; FETCH_ARGS+=("$1"); shift ;;
        --reviews-count|--reviews-days)
                         FETCH_ARGS+=("$1" "$2"); shift 2 ;;
        --reviews-count=*|--reviews-days=*)
                         FETCH_ARGS+=("$1"); shift ;;
        --local|--no-verify|--full-daily)
                         REPORT_ARGS+=("$1"); shift ;;
        --provider|--model|--only|--skip|--delay|--file|--admob-file|--engagement-file)
                         REPORT_ARGS+=("$1" "$2"); shift 2 ;;
        --provider=*|--model=*|--only=*|--skip=*|--delay=*|--file=*|--admob-file=*|--engagement-file=*)
                         REPORT_ARGS+=("$1"); shift ;;
        -h|--help)       usage 0 ;;
        --)              shift; REPORT_ARGS+=("$@"); break ;;
        *)               echo "Unknown option: $1 (try --help)"; exit 2 ;;
    esac
done

cd "$(dirname "$0")" || exit 1

if [ ! -f .env ]; then
    if [ -f .env.example ]; then
        cp .env.example .env
        echo "Created .env from .env.example — fill in your credentials, then re-run."
    else
        echo "Error: .env not found."
    fi
    exit 1
fi

if [ -z "$ADMOB_DAYS" ]; then
    ADMOB_DAYS=$(( DAYS > 56 ? DAYS : 56 ))
fi

# read a value straight from .env (the shell does not source it; python-dotenv does)
env_val() {
    grep -E "^[[:space:]]*$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- \
        | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33m    ! %s\033[0m\n' "$*"; }
ok()   { printf '\033[32m    ✓ %s\033[0m\n' "$*"; }

ADMOB_USABLE=0
FAILURES=0

# ---------------------------------------------------------------------------
# Step 1 — AdMob auth preflight (interactive part happens first, on purpose)
# ---------------------------------------------------------------------------
if [ "$DO_ADMOB" = "1" ]; then
    step "Step 1/4 · Checking AdMob credentials"
    python3 fetch_admob.py --check-auth
    AUTH_RC=$?
    case "$AUTH_RC" in
        0) ADMOB_USABLE=1; ok "AdMob ready" ;;
        4)
            warn "AdMob is not configured (no ADMOB_REFRESH_TOKEN / client credentials)."
            warn "See README → AdMob OAuth Setup. Skipping AdMob for this run."
            ;;
        3)
            warn "The AdMob refresh token was rejected (expired or revoked)."
            warn "In OAuth 'Testing' mode Google expires these tokens after 7 days; publishing"
            warn "the consent screen (Publishing status → In production) stops this."
            if [ ! -t 0 ]; then
                # No keyboard to confirm a browser prompt: do not hang, skip AdMob.
                warn "No terminal attached (cron/CI/redirected input), so the Google consent"
                warn "cannot be confirmed. Skipping AdMob; run ./weekly_report.sh --auth-only"
                warn "once from a terminal to renew the token."
            else
                if [[ " ${AUTH_ARGS[*]-} " == *" --no-browser "* ]]; then
                    warn "Starting the OAuth flow now: open the printed URL in your browser, sign in"
                    warn "with the Google Account that has access to AdMob and accept the read-only"
                    warn "scope. This run continues on its own once Google redirects back."
                else
                    warn "Starting the OAuth flow now: a browser window will open — sign in with the"
                    warn "Google Account that has access to AdMob and accept the read-only scope."
                    warn "When you come back, this run continues on its own (no re-run needed)."
                fi
                if python3 admob_oauth_setup.py "${AUTH_ARGS[@]+"${AUTH_ARGS[@]}"}"; then
                    ok "New token written to .env"
                    if python3 fetch_admob.py --check-auth; then
                        ADMOB_USABLE=1
                        ok "Continuing with AdMob included"
                    else
                        warn "New token still not usable. Skipping AdMob."
                    fi
                else
                    warn "OAuth setup failed or was cancelled. Skipping AdMob for this run."
                fi
            fi
            ;;
        *)
            warn "AdMob check failed (network/API/account issue). Skipping AdMob for this run."
            ;;
    esac
else
    step "Step 1/4 · AdMob skipped (--no-admob)"
fi

if [ "$AUTH_ONLY" = "1" ]; then
    step "Summary (--auth-only)"
    if [ "$ADMOB_USABLE" = "1" ]; then
        ok "AdMob credentials are usable"; exit 0
    fi
    warn "AdMob credentials are NOT usable"; exit 1
fi

# ---------------------------------------------------------------------------
# Step 2 — Play vitals (+ reviews)
# ---------------------------------------------------------------------------
if [ "$DO_VITALS" = "1" ]; then
    step "Step 2/4 · Fetching Play vitals (${DAYS} days)"
    if ! python3 fetch_data.py --days "$DAYS" "${FETCH_ARGS[@]+"${FETCH_ARGS[@]}"}"; then
        echo "ERROR: vitals fetch failed. Aborting." >&2
        exit 1
    fi
else
    step "Step 2/4 · Vitals skipped (--no-vitals)"
fi

# ---------------------------------------------------------------------------
# Step 3 — Play Console engagement exports (optional, non-fatal)
# ---------------------------------------------------------------------------
if [ "$DO_ENGAGEMENT" = "1" ]; then
    step "Step 3/4 · Fetching Play Console engagement (${DAYS} days)"
    if python3 fetch_play_console.py --days "$DAYS"; then
        ok "engagement data (if the bucket is configured)"
    else
        warn "engagement fetch failed (non-fatal) — reports will say it is missing"
    fi
else
    step "Step 3/4 · Engagement skipped (--no-engagement)"
fi

if [ "$FETCH_ONLY" = "1" ]; then
    if [ "$DO_ADMOB" = "1" ] && [ "$ADMOB_USABLE" = "1" ]; then
        step "Fetch-only · AdMob (${ADMOB_DAYS} days)"
        python3 fetch_admob.py --days "$ADMOB_DAYS" --discover --fetch-only \
            || warn "AdMob fetch failed (non-fatal)"
    fi
    step "Fetch-only mode: skipping LLM reports"
    exit 0
fi

# ---------------------------------------------------------------------------
# Step 4a — AdMob fetch (data only; the report is generated once, later)
# ---------------------------------------------------------------------------
if [ "$DO_ADMOB" = "1" ] && [ "$ADMOB_USABLE" = "1" ]; then
    step "Step 4/4 · Fetching AdMob (${ADMOB_DAYS} days)"
    if ! python3 fetch_admob.py --days "$ADMOB_DAYS" --discover --fetch-only; then
        warn "AdMob fetch failed — continuing without it"
        ADMOB_USABLE=0
    fi
else
    step "Step 4/4 · AdMob data not collected"
fi

# ---------------------------------------------------------------------------
# Step 4b — Reports (joins vitals + AdMob + engagement automatically)
# ---------------------------------------------------------------------------
step "Generating reports"
REPORT_CMD=(python3 generate_report.py)
if [ "$DO_ADMOB" = "0" ] || [ "$ADMOB_USABLE" = "0" ]; then
    REPORT_CMD+=(--no-admob)
fi
if [ "$DO_ENGAGEMENT" = "0" ]; then
    REPORT_CMD+=(--no-engagement)
fi
if ! "${REPORT_CMD[@]}" "${REPORT_ARGS[@]+"${REPORT_ARGS[@]}"}"; then
    echo "ERROR: report generation failed." >&2
    FAILURES=$((FAILURES + 1))
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
step "Summary"
echo "    window:        ${DAYS} days of vitals, ${ADMOB_DAYS} days of AdMob"
[ "$DO_ADMOB" = "1" ] && { [ "$ADMOB_USABLE" = "1" ] && ok "AdMob: included" || warn "AdMob: skipped"; }
if [ "$DO_ENGAGEMENT" = "1" ]; then
    BUCKET=$(env_val PLAY_CONSOLE_BUCKET)
    if [ -n "$BUCKET" ]; then ok "Play Console engagement: $BUCKET"; else warn "Play Console engagement: not configured (PLAY_CONSOLE_BUCKET)"; fi
fi
echo "    data:          $(ls -t data/*.json 2>/dev/null | head -3 | tr '\n' ' ')"
echo "    reports:       $(ls -t data/*.md 2>/dev/null | head -1)"
echo "    LLM:           $(python3 -c 'import llm; print(llm.describe())' 2>/dev/null)"
echo
echo "    Reports older than this run can be moved to data/archive/ to keep data/ readable."

if [ "$FAILURES" -gt 0 ]; then
    exit 1
fi
exit 0

#!/usr/bin/env python3
"""
generate_report.py — Turn fetched JSON data into one AI-written Markdown report
per app.

Design principle: **the model writes prose, it does not do arithmetic.**
`analysis.py` computes the trends (direction, % change, R², spikes, weekly
rollups, correlations) and this script hands the model a compact block of
already-computed facts plus a strict output contract. That is what keeps reports
from degenerating into "crash rate was 0.00% on Monday, 0.00% on Tuesday...".

Sources are auto-detected by package name and period, so a report can combine:
  * Play vitals  (data/vitals_*.json)      — stability + active-user proxy
  * AdMob        (data/admob_*.json)       — revenue, eCPM, requests/session proxy
  * Play Console (data/engagement_*.json)  — installs, uninstalls, ratings, store
  * Reviews      (inside the vitals file)  — user voices

Usage
-----
  python3 generate_report.py                    # latest vitals file
  python3 generate_report.py --file data/vitals_20261124_001056.json
  python3 generate_report.py --no-admob         # vitals only
  python3 generate_report.py --admob-file data/admob_20261124_001434.json
  python3 generate_report.py --full-daily       # also send the raw daily table
  python3 generate_report.py --local            # local LLM via LOCAL_LLM_COMMAND
"""

import os
import re
import json
import glob
import time
import argparse
from datetime import date

from dotenv import load_dotenv

import analysis
import llm

load_dotenv()

try:  # the configured provider decides which model name is valid
    DEFAULT_MODEL = llm.default_model()
except ValueError:  # nothing configured yet — --model/--local still work
    DEFAULT_MODEL = ""


# ---------------------------------------------------------------------------
# LLM plumbing (provider selection, timeouts, retries and pacing live in llm.py)
#
# The backend is whatever `llm.resolve_provider()` picks: Gemini, DeepSeek, any
# OpenAI-compatible endpoint, or a local CLI. Nothing here is Gemini-specific.
# ---------------------------------------------------------------------------
def call_llm(prompt, model=None, provider=None):
    return llm.call(prompt, model=model, provider=provider)


def call_local_llm(prompt):
    return llm.call_local_llm(prompt)


# ---------------------------------------------------------------------------
# Numeric grounding check
#
# Fast/small models sometimes invent a plausible number ("active users fell
# 7.9%, R²=0.41") instead of quoting the computed one. We compare every number
# in the draft against the numbers we actually supplied and, when something
# cannot be traced back, ask the model for one corrective rewrite. It is a
# heuristic, so a failure is reported, never fatal.
# ---------------------------------------------------------------------------
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}|\d{4}-W\d{2}")
NUMBER_PATTERN = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def _parse_numbers(text):
    """[(value, decimals)] for every number in `text`, dates excluded."""
    parsed = []
    for raw in NUMBER_PATTERN.findall(DATE_PATTERN.sub(" ", text)):
        token = raw.replace(",", "").lstrip("+")
        try:
            value = float(token)
        except ValueError:
            continue
        decimals = len(token.split(".")[1]) if "." in token else 0
        parsed.append((value, min(decimals, 3)))
    return parsed


def _matches(value, decimals, allowed):
    """True if `value` is explained by one of the allowed numbers.

    A fact written as "31.5%" allows 31.5; a ratio written as 0.72 also allows
    the "72%" spelling of the same number. Tolerance follows the precision the
    report used, so 7.9 is NOT explained by a fact of 0.08.
    """
    tolerance = 0.5 * (10 ** -decimals) + 1e-9
    for candidate in allowed:
        for variant in (candidate, candidate * 100, candidate / 100):
            if abs(variant - value) <= tolerance + abs(variant) * 1e-9:
                return True
    return False


REPAIR_TEMPLATE = """You wrote the report below from the FACTS block. Some numbers in it cannot be
traced back to the supplied data, which means they were invented or mis-derived.

FACTS AND TABLES (the only allowed source of numbers):
{facts}

YOUR DRAFT:
{report}

UNSUPPORTED NUMBERS: {bad}

Rewrite the complete report. Keep everything that was already grounded. For each unsupported number,
replace it with the correct value from FACTS or delete the claim. Do not introduce any new number.
If a metric's tag is [FLAT-NOISE], [EVENTS], [FLAT-ZERO] or [NO-DATA], do not attach a percentage,
a direction or an R² to it at all — call it flat/noisy/event-driven.
"""


PERCENT_PATTERN = re.compile(r"([-+]?\d[\d,]*(?:\.\d+)?)\s*%")
R2_PATTERN = re.compile(r"R\s*[²2]\s*[=:]?\s*(\d\.\d+)")


def _percent_values(text):
    values = []
    for raw in PERCENT_PATTERN.findall(text):
        token = raw.replace(",", "").lstrip("+")
        try:
            values.append((abs(float(token)), min(len(token.split(".")[1]), 3) if "." in token else 0))
        except ValueError:
            continue
    return values


def unsupported_numbers(report, source_text, limit=12):
    """Numbers in `report` that cannot be traced back to the supplied facts.

    Two high-signal checks only, to stay precise:
      * R² values must match an R² we computed.
      * Any percentage must be one of the percentages we computed (or the percent
        spelling of a ratio we reported).
    """
    offenders = []

    allowed_r2 = {value for value in R2_PATTERN.findall(source_text)}
    for value in R2_PATTERN.findall(report):
        if value not in allowed_r2:
            offenders.append(f"R²={value}")

    allowed_pct = {value for value, _d in _percent_values(source_text)}
    # Ratios we reported (e.g. launch penetration 0.72) may legitimately be
    # quoted as 72%.
    allowed_pct |= {round(abs(value) * 100, 2) for value, _d in _parse_numbers(source_text)}
    # Volume/count facts are not percentages, but their percent spelling is not
    # something we ever want to see invented; keep the check to percentages.
    for value, decimals in _percent_values(report):
        tolerance = 0.5 * (10 ** -decimals) + 1e-6
        if any(abs(candidate - value) <= tolerance for candidate in allowed_pct):
            continue
        offenders.append(f"{value:g}%")

    seen, unique = set(), []
    for token in offenders:
        if token not in seen:
            seen.add(token)
            unique.append(token)
    return unique[:limit]


META_HINTS = ("here is", "below is", "rewritten report", "sure,", "certainly", "of course",
              "we need", "need identify", "let me ", "unsupported number", "the draft")


def strip_preamble(report):
    """Drop model chatter before the first Markdown heading.

    Repair passes in particular like to open with "Here is the rewritten report…",
    which is not part of the report.
    """
    lines = report.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            if index == 0:
                return report
            preamble = " ".join(lines[:index]).lower()
            if any(hint in preamble for hint in META_HINTS):
                return "\n".join(lines[index:])
            return report
    return report


def verify_and_repair(report, facts_text, use_local, model, provider=None, attempts=1):
    """Return (report, remaining_unsupported_numbers)."""
    bad = unsupported_numbers(report, facts_text)
    for _ in range(attempts):
        if not bad:
            break
        prompt = REPAIR_TEMPLATE.format(facts=facts_text, report=report, bad=", ".join(bad))
        repaired = (call_local_llm(prompt) if use_local
                    else call_llm(prompt, model=model, provider=provider))
        if not repaired:
            break
        report = strip_preamble(repaired)
        bad = unsupported_numbers(report, facts_text)
    return report, bad


# ---------------------------------------------------------------------------
# Data file discovery
# ---------------------------------------------------------------------------
def get_latest_data_file():
    files = glob.glob("data/vitals_*.json") + glob.glob("data/reviews_*.json")
    if not files:
        return None
    return max(files, key=os.path.getctime)


def _load_json(path):
    with open(path) as f:
        return json.load(f)


def _period_days(period):
    try:
        start = date.fromisoformat(str(period["start"])[:10])
        end = date.fromisoformat(str(period["end"])[:10])
        return start, end
    except (KeyError, TypeError, ValueError):
        return None, None


def _best_by_overlap(pattern, vitals_period, explicit=None):
    """Newest file whose period overlaps the vitals period the most.

    Overlap decides first (we want the source that actually covers the window),
    and file freshness breaks ties — otherwise a stale, slightly longer file
    keeps winning over the one we just fetched.
    """
    if explicit:
        return explicit if os.path.exists(explicit) else None
    v_start, v_end = _period_days(vitals_period or {})
    candidates = []
    for path in glob.glob(pattern):
        try:
            data = _load_json(path)
        except (json.JSONDecodeError, OSError):
            continue
        a_start, a_end = _period_days(data.get("period") or {})
        if not (a_start and a_end):
            continue
        lo = max(a_start, v_start) if v_start else a_start
        hi = min(a_end, v_end) if v_end else a_end
        overlap = (hi - lo).days + 1
        if overlap > 0:
            candidates.append((path, overlap, os.path.getmtime(path)))
    if not candidates:
        return None
    # Keep the files that cover (nearly) the whole window, then take the freshest:
    # a fresh 37-day file beats a stale 41-day one, but a stale 7-day file never wins.
    best_overlap = max(overlap for _p, overlap, _m in candidates)
    good = [c for c in candidates if c[1] >= best_overlap * 0.9]
    return max(good, key=lambda c: c[2])[0]


def find_matching_admob(vitals_period, explicit=None):
    """Pick the AdMob file whose period overlaps the vitals period the most."""
    return _best_by_overlap("data/admob_*.json", vitals_period, explicit)


def find_matching_engagement(vitals_period, explicit=None):
    """Pick the Play Console engagement file overlapping the vitals period."""
    return _best_by_overlap("data/engagement_*.json", vitals_period, explicit)


# ---------------------------------------------------------------------------
# Reviews
# ---------------------------------------------------------------------------
def format_reviews_for_prompt(reviews_data, limit=40):
    if not reviews_data or reviews_data.get("count", 0) == 0:
        return "No user reviews available for this period.", ""
    latest = reviews_data.get("latest") or []
    ratings = [r.get("starRating") for r in latest if r.get("starRating")]
    lines = [f"Total reviews fetched: {len(latest)}"]
    if ratings:
        dist = {s: sum(1 for r in ratings if r == s) for s in range(1, 6)}
        lines.append(
            "Star distribution: " + ", ".join(f"{s}★: {dist[s]}" for s in range(5, 0, -1))
            + f" (mean {sum(ratings) / len(ratings):.2f})"
        )
    for i, rev in enumerate(latest[:limit], 1):
        text = (rev.get("text") or "").strip()
        if len(text) > 400:
            text = text[:400] + "..."
        lines.append(
            f"{i}. [{rev.get('lastModified', '?')[:10]}] {rev.get('starRating', '?')}★ "
            f"({rev.get('reviewerLanguage', '?')}, v{rev.get('appVersionName') or '?'}) "
            f"— {text or '(no text)'}"
        )
    return "\n".join(lines), ""


# ---------------------------------------------------------------------------
# Facts assembly
# ---------------------------------------------------------------------------
def active_users_series(app_data):
    """distinctUsers of anr/crash = users who actively used the app that day."""
    metrics = app_data.get("metrics") or {}
    for set_name in ("crashRate", "anrRate"):
        s = analysis.series(metrics.get(set_name), "distinctUsers")
        if s:
            return s
    return {}


def admob_requests_series(app_data):
    out = {}
    for ud in (app_data.get("ad_units") or {}).values():
        for row in ud.get("rows") or []:
            d = row.get("date")
            if not d:
                continue
            out[d] = out.get(d, 0.0) + (row.get("ad_requests") or 0)
    return out


def vitals_daily_table(app_data, max_rows=60):
    """Raw daily table (only used with --full-daily; facts are preferred)."""
    metrics = app_data.get("metrics") or {}
    rows = {}
    columns = []
    for set_name, spec in analysis.VITALS_METRIC_SETS.items():
        if set_name not in metrics:
            continue
        dim_groups = [None]
        if "startType" in spec.get("dimensions", []):
            dim_groups = [{"startType": v} for v in
                          sorted(analysis.grouped_series(metrics[set_name], spec["primary"], "startType"))]
        for dims in dim_groups:
            label = spec["primary"] + (f"[{dims['startType']}]" if dims else "")
            columns.append((label, analysis.series(metrics[set_name], spec["primary"], dims)))
    if not columns:
        return ""
    days = sorted({d for _, s in columns for d in s})[-max_rows:]
    table_rows = []
    for day in days:
        table_rows.append([day] + [analysis.fmt(s.get(day), "rate") for _, s in columns])
    return analysis.markdown_table(["date"] + [c for c, _ in columns], table_rows)


def build_facts_block(pkg, vitals_data, admob_data, engagement_data):
    """Compute everything we want the model to talk about. Returns a text block."""
    facts, notes, tables = [], [], []
    active = active_users_series(vitals_data)

    v_facts, v_notes, v_tables = analysis.vitals_facts(vitals_data)
    facts.extend(v_facts)
    notes.extend(v_notes)
    tables.extend(v_tables)

    if admob_data:
        a_facts, a_notes, a_tables = analysis.admob_facts(admob_data, None, active_users=active)
        facts.extend(a_facts)
        notes.extend(a_notes)
        tables.extend(a_tables)

        # Cross-source correlation: ad requests track session volume, so a
        # strong correlation means both sources agree about user activity.
        req = admob_requests_series(admob_data)
        r, n = analysis.correlation(req, active)
        if r is not None:
            strength = "strong" if abs(r) >= 0.7 else "moderate" if abs(r) >= 0.4 else "weak"
            facts.append(
                f"Cross-source check: daily ad requests vs daily active users correlate "
                f"r={r:+.2f} over {n} shared days ({strength}). Ad requests are the most "
                "precise session-volume proxy available, because Play rounds user counts."
            )

    if engagement_data:
        e_facts, e_notes, e_tables = analysis.engagement_facts(engagement_data, active_users=active)
        facts.extend(e_facts)
        notes.extend(e_notes)
        tables.extend(e_tables)

    if not admob_data and not engagement_data:
        notes.append(
            "No monetization or Play Console engagement data was attached. "
            "Download trends, installs, ratings and store conversion are NOT visible "
            "in this report — only the rounded active-user proxy from vitals. "
            "Run fetch_admob.py and/or fetch_play_console.py to include them."
        )

    lines = []
    if facts:
        lines.append("FACTS (computed from the data — quote these numbers, do not recompute them):")
        lines.extend(f"- {f}" for f in facts)
    if notes:
        lines.append("")
        lines.append("DATA-QUALITY NOTES (respect these; they explain why some numbers must not be over-read):")
        lines.extend(f"- {n}" for n in notes)
    for title, table in tables:
        lines.append("")
        lines.append(f"{title}:")
        lines.append(table)
    return "\n".join(lines)


PROMPT_TEMPLATE = """You are a mobile product analyst writing a weekly report for the developer of the \
Android app `{pkg}`. Reporting period: {period}.

Your job is to surface what CHANGED and what to DO, not to describe rows of data.

{source_list}

{facts}

{reviews_section}

{instructions}

OUTPUT CONTRACT — write Markdown, in this exact order (skip a section only if the data for it is
absent, and then say so in one line):

## TL;DR
3 bullets maximum. Each bullet must contain a number and a direction (e.g. "+12% / −8% vs the
first half of the period"). If nothing moved, say that plainly — one bullet is enough.

## Engagement & Growth
Active users, launches, launch penetration, ad-request volume as a session proxy, installs,
uninstalls, ratings, store conversion — whatever is available. Use the fact tags: only metrics tagged
[UP]/[DOWN]/[WEAK-*] get a direction and a %; everything else is described as flat/noisy/event-driven.
When user counts are rounded or the base is tiny, say so and give the honest confidence level.

## Monetization
Only if monetization facts are present. Decompose earnings into impressions x eCPM and say which
side moved. Call out per-format differences (banner vs interstitial vs app-open) and dead ad units.

## Stability & Performance
If the facts say metrics are flat at zero, write ONE line saying stability is not the story this
period and move on. Never write a paragraph per zeroed metric. If issues are listed, name the
cluster, the affected users, and the version where it appears.

## What Changed & When
Releases, anomaly windows, spikes, and correlated events, in chronological order. If a release
shipped mid-period, check whether any metric changed after it and say so — including "no visible
effect".

## Actions
At most 5 items, ordered by expected impact. Each item: the action, the number that motivates it,
and how to verify the result next week. No generic advice that would apply to any app.

## Data Quality & Caveats
Bullet list of what this report cannot see and which numbers are noisy.

Be concise: hard ceiling of ~700 words. Use tables only when they compress information (weekly
rollups, per-format splits). Never invent a metric, a date, or a number that is not in FACTS or the
tables. The status tag at the start of each fact is the single source of truth for whether a metric
trended: if it is not [UP]/[DOWN]/[WEAK-UP]/[WEAK-DOWN], do not describe a trend.
"""


def build_instructions(has_reviews, has_admob, has_engagement):
    lines = [
        "ANALYSIS RULES:",
        "1. Every fact starts with a status tag. Only [UP], [DOWN], [WEAK-UP] and [WEAK-DOWN] may be "
        "described as rising/declining, and only those may be given a % change or R². Metrics tagged "
        "[FLAT-NOISE], [EVENTS], [FLAT-ZERO] or [NO-DATA] must be described as flat, noisy, "
        "event-driven or unavailable — quote at most their mean, never a trend, % change or R².",
        "2. Trend comes from the tags. Do not re-derive trends from the tables and do not describe "
        "day-to-day movement as a trend.",
        "3. A metric that is 0 for the whole period is good news, not an insight. One sentence total.",
        "4. Prefer relative change over absolute values when the base is small, and say when a "
        "percentage is computed on a tiny base (e.g. 1 user).",
        "5. If two sources disagree (e.g. vitals show flat users but ad requests fall), say so — that "
        "usually means one of them is rounded or the data is incomplete.",
        "6. Translate the tags into words in your prose (\"declining\", \"flat\", \"event-driven\"); never "
        "print the bracket tags themselves.",
    ]
    if has_admob and not has_engagement:
        lines.append(
            "7. Installs/uninstalls/ratings/store data is NOT available in this run. Do not speculate "
            "about download or retention trends; use ad-request volume as the session proxy, label it "
            "as such, and mention that Play Console engagement data would confirm it."
        )
    if has_reviews:
        lines.append(
            "8. Reviews are present: add a final `## User Reviews Summary` section with themes, quotes "
            "and sentiment, and connect complaints to the numbers above when they line up. Do not "
            "invent quotes."
        )
    return "\n".join(lines)


def generate_prompt(pkg, vitals_data, admob_data=None, engagement_data=None, full_daily=False,
                    with_facts=False):
    """Build the report prompt. With `with_facts`, also return the facts block."""
    period = (vitals_data.get("period") or {}) if vitals_data else {}
    period_s = f"{str(period.get('start'))[:10]} to {str(period.get('end'))[:10]}" if period else "unknown"

    facts = build_facts_block(pkg, vitals_data or {}, admob_data, engagement_data)
    if full_daily:
        table = vitals_daily_table(vitals_data or {})
        if table:
            facts += "\n\nRaw daily vitals (reference only):\n" + table

    reviews_section = ""
    has_reviews = bool((vitals_data or {}).get("reviews", {}).get("count"))
    if has_reviews:
        formatted, _ = format_reviews_for_prompt(vitals_data["reviews"])
        reviews_section = "USER REVIEWS (verbatim, do not invent others):\n" + formatted

    sources = ["- Play vitals (Google Play Developer Reporting API)"]
    if admob_data:
        sources.append("- AdMob network report (monetization + session proxy)")
    if engagement_data:
        sources.append("- Play Console bulk exports (installs, uninstalls, ratings, store listing)")
    if has_reviews:
        sources.append("- User reviews (Android Publisher API)")

    prompt = PROMPT_TEMPLATE.format(
        pkg=pkg,
        period=period_s,
        source_list="DATA SOURCES ATTACHED:\n" + "\n".join(sources),
        facts=facts,
        reviews_section=reviews_section,
        instructions=build_instructions(has_reviews, bool(admob_data), bool(engagement_data)),
    )
    if with_facts:
        return prompt, facts
    return prompt


def main():
    parser = argparse.ArgumentParser(description="Generate LLM reports from fetched data.")
    parser.add_argument("--file", type=str, help="Vitals JSON file to process (default: latest)")
    parser.add_argument("--admob-file", type=str, help="AdMob JSON file to correlate (default: auto)")
    parser.add_argument("--engagement-file", type=str, help="Play Console engagement JSON (default: auto)")
    parser.add_argument("--no-admob", action="store_true", help="Do not attach AdMob data")
    parser.add_argument("--no-engagement", action="store_true", help="Do not attach Play Console engagement data")
    parser.add_argument("--local", action="store_true", help="Use local LLM instead of Gemini")
    parser.add_argument("--model", type=str, default=None,
                        help=f"Model name override (current: {DEFAULT_MODEL or 'provider default'})")
    parser.add_argument("--provider", type=str, default=None,
                        help="Force an LLM backend: gemini | deepseek | openai | local "
                             "(default: auto-detected, see llm.py)")
    parser.add_argument("--full-daily", action="store_true", help="Also send the raw daily vitals table")
    parser.add_argument("--prompt-only", action="store_true", help="Print the prompt and exit (debug)")
    parser.add_argument("--no-verify", action="store_true",
                        help="Skip the numeric grounding check (by default, numbers that cannot be "
                             "traced back to the data trigger one corrective rewrite)")
    parser.add_argument("--only", type=str, default=None,
                        help="Only generate the report for this package (useful to retry one app)")
    parser.add_argument("--skip", type=str, default=None,
                        help="Comma-separated packages to skip (e.g. ones already reported)")
    parser.add_argument("--delay", type=float, default=None,
                        help="Seconds to wait between LLM calls (default: LLM_CALL_DELAY or 2s)")
    args = parser.parse_args()

    data_file = args.file or get_latest_data_file()
    if not data_file:
        print("No data files found in data/ directory.")
        return
    print(f"Processing data from {data_file}...")
    print(f"LLM backend: {llm.describe(provider=args.provider, model=args.model)}"
          + (" (local CLI)" if args.local else ""))
    all_data = _load_json(data_file)

    # One AdMob/engagement file is shared by all apps in the run; resolve it per
    # app period so the overlap is right.
    skip = {p.strip() for p in (args.skip or "").split(",") if p.strip()}
    delay = args.delay if args.delay is not None else llm.call_delay()
    first_call = True
    for pkg, data in all_data.items():
        if args.only and pkg != args.only:
            continue
        if pkg in skip:
            print(f"Skipping {pkg} (--skip).")
            continue
        period = data.get("period") or {}
        admob_path = None
        engagement_path = None
        if not args.no_admob:
            admob_path = find_matching_admob(period, args.admob_file)
        if not args.no_engagement:
            engagement_path = find_matching_engagement(period, args.engagement_file)

        admob_data = None
        if admob_path:
            admob_root = _load_json(admob_path)
            admob_data = (admob_root.get("apps") or {}).get(pkg)
            if admob_data is None:
                # AdMob may key apps differently; try a suffix match on package.
                for key, value in (admob_root.get("apps") or {}).items():
                    if key.endswith(pkg) or pkg.endswith(key):
                        admob_data = value
                        break
        engagement_data = None
        if engagement_path:
            eng_root = _load_json(engagement_path)
            engagement_data = (eng_root.get("apps") or {}).get(pkg)

        sources = [os.path.basename(data_file)]
        if admob_data:
            sources.append(os.path.basename(admob_path))
        if engagement_data:
            sources.append(os.path.basename(engagement_path))
        print(f"Generating report for {pkg} (sources: {', '.join(sources)})...")

        prompt, facts_text = generate_prompt(pkg, data, admob_data, engagement_data,
                                             args.full_daily, with_facts=True)
        if args.prompt_only:
            out = data_file.replace(".json", f"_{pkg.replace('.', '_')}.prompt.txt")
            with open(out, "w") as f:
                f.write(prompt)
            print(f"Prompt saved to {out}")
            continue

        report = (call_local_llm(prompt) if args.local
                  else call_llm(prompt, model=args.model, provider=args.provider))

        if not report:
            raise ValueError(f"Failed to generate report for {pkg}")
        report = strip_preamble(report)
        if not args.no_verify:
            report, bad = verify_and_repair(report, facts_text, args.local, args.model,
                                            provider=args.provider)
            if bad:
                print(f"  Warning: these numbers in the report are not traceable to the data: "
                      f"{', '.join(bad)}")
        report_filename = data_file.replace(".json", f"_{pkg.replace('.', '_')}.md")
        with open(report_filename, "w") as f:
            if not re.match(r"^\s*#", report):
                f.write(f"# App report: {pkg}\n\n")
            f.write(report)
        print(f"Report saved to {report_filename}")
        if not first_call and delay:
            time.sleep(delay)
        first_call = False


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
analysis.py — deterministic, LLM-free metric analysis shared by the fetchers and
the reporters.

Why this module exists
----------------------
Sending an LLM a pile of daily rows produces reports that describe the data
("crash rate was 0.00% on day X") instead of analysing it ("crash rate has been
at zero for six weeks; the metric that actually moved is cold-start users, down
18% over four weeks"). Trend detection is arithmetic, so we do it here — once,
identically — and hand the model a compact block of *computed* facts. The model
then writes prose about numbers that are already correct.

Everything in this module is pure Python (no API clients, no LLM, no app-specific
knowledge), so it can be reused by any data source: Play vitals, AdMob, Play
Console engagement exports, or future sources.

Public API (high level)
-----------------------
    iter_metric_rows(metric_set)         -> iterate parsed rows of a metric set
    series(metric_set, metric, dims)     -> {date: value}
    trends(dates, values)                -> dict of computed statistics
    describe(trends, label, unit)        -> one-line human summary
    weekly(dates, values)                -> [(week, value)] daily mean per ISO week
    weekday_profile(dates, values)       -> {weekday: mean}
    spikes(dates, values)                -> [(date, value, robust z)]
    correlation(a, b)                    -> Pearson r over overlapping dates
    markdown_table(headers, rows)        -> str
    vitals_facts(app_data)               -> (facts: list[str], notes: list[str])
    admob_facts(app_data, period)        -> (facts, notes)
    engagement_facts(app_data)           -> (facts, notes)
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date

# ---------------------------------------------------------------------------
# Tunable thresholds (documented so users can reason about the labels)
# ---------------------------------------------------------------------------
TREND_MIN_DAYS = 10         # below this we say "insufficient data" (weekly windows are too short)
TREND_MIN_CHANGE = 0.10     # 10% change (half-vs-half or fitted total) to call a direction
TREND_R2_STRONG = 0.50      # linear fit explains most of the variance
TREND_R2_WEAK = 0.20        # weak but mentionable linear fit
TREND_ZOOM = 1.5            # |slope| * weeks must exceed this * mean to matter
SPIKE_MAD_K = 3.5           # robust (MAD) z-score above which we flag a spike
ZERO_EPS = 1e-9

# ---------------------------------------------------------------------------
# Vitals metric-set registry (single source of truth for fetch + analysis)
#
# Google Play Developer Reporting API v1beta1. `optional` sets are skipped
# silently when the API rejects them (e.g. render metrics are game-only, and
# some sets are unavailable for apps with too little traffic).
# ---------------------------------------------------------------------------
VITALS_METRIC_SETS = {
    "anrRate": {
        "method": "anrrate",
        "resource": "anrRateMetricSet",
        "dimensions": [],
        "metrics": [
            "anrRate",
            "userPerceivedAnrRate",
            "anrRate7dUserWeighted",
            "anrRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "anrRate",
        "label": "ANR rate",
        "kind": "rate",
        "optional": False,
    },
    "crashRate": {
        "method": "crashrate",
        "resource": "crashRateMetricSet",
        "dimensions": [],
        "metrics": [
            "crashRate",
            "userPerceivedCrashRate",
            "crashRate7dUserWeighted",
            "crashRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "crashRate",
        "label": "Crash rate",
        "kind": "rate",
        "optional": False,
    },
    "slowStartRate": {
        "method": "slowstartrate",
        "resource": "slowStartRateMetricSet",
        "dimensions": ["startType"],
        "metrics": [
            "slowStartRate",
            "slowStartRate7dUserWeighted",
            "slowStartRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "slowStartRate",
        "label": "Slow start rate",
        "kind": "rate",
        "optional": False,
    },
    "lmkRate": {
        "method": "lmkrate",
        "resource": "lmkRateMetricSet",
        "dimensions": [],
        "metrics": [
            "userPerceivedLmkRate",
            "userPerceivedLmkRate7dUserWeighted",
            "userPerceivedLmkRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "userPerceivedLmkRate",
        "label": "User-perceived low-memory kills",
        "kind": "rate",
        "optional": True,
    },
    "stuckBackgroundWakelockRate": {
        "method": "stuckbackgroundwakelockrate",
        "resource": "stuckBackgroundWakelockRateMetricSet",
        "dimensions": [],
        "metrics": [
            "stuckBgWakelockRate",
            "stuckBgWakelockRate7dUserWeighted",
            "stuckBgWakelockRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "stuckBgWakelockRate",
        "label": "Stuck background wakelock rate",
        "kind": "rate",
        "optional": False,
    },
    "excessiveWakeupRate": {
        "method": "excessivewakeuprate",
        "resource": "excessiveWakeupRateMetricSet",
        "dimensions": [],
        "metrics": [
            "excessiveWakeupRate",
            "excessiveWakeupRate7dUserWeighted",
            "excessiveWakeupRate28dUserWeighted",
            "distinctUsers",
        ],
        "primary": "excessiveWakeupRate",
        "label": "Excessive wakeup rate",
        "kind": "rate",
        "optional": False,
    },
    "slowRenderingRate": {
        "method": "slowrenderingrate",
        "resource": "slowRenderingRateMetricSet",
        "dimensions": [],
        "metrics": [
            "slowRenderingRate20Fps",
            "slowRenderingRate30Fps",
            "distinctUsers",
        ],
        "primary": "slowRenderingRate20Fps",
        "label": "Slow rendering rate (games only)",
        "kind": "rate",
        "optional": True,
    },
    "bitmapMemoryUsage": {
        "method": "bitmapmemoryusage",
        "resource": "bitmapMemoryUsageMetricSet",
        "dimensions": [],
        "metrics": [
            "bitmapMemoryUsageP50",
            "bitmapMemoryUsageP90",
            "bitmapMemoryUsageP99",
            "distinctUsers",
        ],
        "primary": "bitmapMemoryUsageP90",
        "label": "Bitmap memory usage P90",
        "kind": "memory",
        "optional": True,
    },
    "anonRssAndSwapMemoryUsage": {
        "method": "anonrssandswapmemoryusage",
        "resource": "anonRssAndSwapMemoryUsageMetricSet",
        "dimensions": [],
        "metrics": [
            "anonRssAndSwapMemoryUsageP50",
            "anonRssAndSwapMemoryUsageP90",
            "anonRssAndSwapMemoryUsageP99",
            "distinctUsers",
        ],
        "primary": "anonRssAndSwapMemoryUsageP90",
        "label": "RSS+swap memory usage P90",
        "kind": "memory",
        "optional": True,
    },
}


# ---------------------------------------------------------------------------
# Row / value parsing
# ---------------------------------------------------------------------------
def parse_day(row):
    """Return 'YYYY-MM-DD' from a row's startTime, or None."""
    st = row.get("startTime") or {}
    if not st.get("year"):
        return None
    return f"{st['year']:04d}-{st.get('month', 1):02d}-{st.get('day', 1):02d}"


def _num(metric_value):
    """Extract a float from a google.type.Decimal / integer / double value."""
    if not isinstance(metric_value, dict):
        return None
    for key in ("decimalValue", "integerValue", "doubleValue", "microsValue"):
        if key in metric_value:
            raw = metric_value[key]
            try:
                if isinstance(raw, dict):
                    return float(raw.get("value", 0) or 0)
                return float(raw)
            except (TypeError, ValueError):
                return None
    return None


def row_dims(row):
    """{'startType': 'COLD', 'versionCode': '7081'} from a row's dimensions."""
    out = {}
    for dim in row.get("dimensions") or []:
        name = dim.get("dimension")
        if not name:
            continue
        if "stringValue" in dim:
            out[name] = dim["stringValue"]
        elif "int64Value" in dim:
            out[name] = str(dim["int64Value"])
    return out


def iter_metric_rows(metric_set):
    """Yield (date, dims, {metric_name: value}) for a stored metric set."""
    if not isinstance(metric_set, dict):
        return
    for row in metric_set.get("rows") or []:
        day = parse_day(row)
        if not day:
            continue
        values = {}
        for mv in row.get("metrics") or []:
            name = mv.get("metric")
            val = _num(mv)
            if name and val is not None:
                values[name] = val
        yield day, row_dims(row), values


def series(metric_set, metric, dims=None):
    """{date: value} for one metric, optionally filtered by dimensions.

    dims: dict of exact dimension matches, e.g. {"startType": "COLD"}.
    """
    out = {}
    for day, rdims, values in iter_metric_rows(metric_set):
        if dims and any(rdims.get(k) != v for k, v in dims.items()):
            continue
        if metric in values:
            out[day] = values[metric]
    return out


def grouped_series(metric_set, metric, group_dim):
    """{group_value: {date: value}} — e.g. per versionCode or per startType."""
    out = defaultdict(dict)
    for day, rdims, values in iter_metric_rows(metric_set):
        group = rdims.get(group_dim)
        if group is None or metric not in values:
            continue
        out[str(group)][day] = values[metric]
    return dict(out)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
def _mean(vals):
    return sum(vals) / len(vals) if vals else 0.0


def _median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def _stdev(vals):
    if len(vals) < 2:
        return 0.0
    m = _mean(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))


def linear_fit(values):
    """Least-squares fit of value vs index. Returns (slope_per_step, r2)."""
    n = len(values)
    if n < 3:
        return 0.0, 0.0
    xs = list(range(n))
    mx, my = _mean(xs), _mean(values)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, values))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in values)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, values))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return slope, max(0.0, min(1.0, r2))


def count_granularity(values):
    """Smallest power-of-ten step between distinct values (Google rounds user
    counts to 1-2 significant figures, which makes small apps very noisy)."""
    uniq = sorted({v for v in values if v > 0})
    if len(uniq) < 2:
        return None
    steps = [b - a for a, b in zip(uniq, uniq[1:]) if b - a > 0]
    if not steps:
        return None
    return min(steps)


def _span_days(pairs):
    """Days between first and last key; tolerates ISO-week keys ('2026-W42')."""
    if len(pairs) < 2:
        return 0
    try:
        return (date.fromisoformat(pairs[-1][0]) - date.fromisoformat(pairs[0][0])).days
    except ValueError:
        return 0


def trends(dates, values, min_points=TREND_MIN_DAYS):
    """Compute the statistics we report for one metric over a period.

    `min_points` is the number of observations needed before a direction is
    claimed: daily series need ~2 weeks, weekly series need ~4 weeks.

    `dates` must be sorted; `values` aligned. Returns a dict with the numbers
    plus a coarse `direction` label, so callers (and the LLM) never have to
    eyeball a table to decide whether something is a trend.
    """
    pairs = [(d, v) for d, v in zip(dates, values) if v is not None]
    vals = [v for _, v in pairs]
    out = {
        "n": len(vals),
        "days_span": _span_days(pairs),
        "first_date": pairs[0][0] if pairs else None,
        "last_date": pairs[-1][0] if pairs else None,
        "mean": _mean(vals),
        "median": _median(vals),
        "min": min(vals) if vals else 0.0,
        "max": max(vals) if vals else 0.0,
        "stdev": _stdev(vals),
        "cv": 0.0,
        "all_zero": bool(vals) and all(abs(v) <= ZERO_EPS for v in vals),
        "direction": "no data",
        "change_pct": None,
        "slope_per_week": 0.0,
        "r2": 0.0,
        "granularity": None,
        "spikes": [],
    }
    if not vals:
        return out
    out["cv"] = (_stdev(vals) / _mean(vals)) if _mean(vals) else 0.0
    out["granularity"] = count_granularity(vals)
    out["nonzero_days"] = len([v for v in vals if abs(v) > ZERO_EPS])

    if out["all_zero"]:
        out["direction"] = "flat at zero"
        return out

    if len(vals) < min_points:
        out["direction"] = "insufficient data"
        return out

    # A metric that is non-zero on only a handful of days has no trend to
    # report, no matter what the arithmetic says: e.g. 3 crashes in 45 days can
    # produce a "+120% change" that means nothing. Say so instead.
    if out["nonzero_days"] <= max(2, int(len(vals) * 0.12)) and min_points >= TREND_MIN_DAYS:
        out["direction"] = "isolated events"
        out["peaks"] = sorted(((d, v) for d, v in pairs if v > 0), key=lambda p: -p[1])[:5]
        return out

    # Half-vs-half comparison is robust to noisy single days at the edges.
    half = len(vals) // 2
    first, second = _mean(vals[:half]), _mean(vals[half:])
    if first > ZERO_EPS:
        out["change_pct"] = (second - first) / first * 100.0
    elif second > ZERO_EPS:
        # Zero in the first half, non-zero now: not a percentage change.
        out["direction"] = "emerging"
        return out

    slope, r2 = linear_fit(vals)
    weeks = len(vals) / 7.0
    out["slope_per_week"] = slope * 7
    out["r2"] = r2

    mean = out["mean"]
    # Two ways to measure the size of the move: the half-vs-half difference
    # (robust to edge noise) and the total change implied by the linear fit
    # (better for short, monotone series). Either one can qualify a trend.
    fitted_change = (slope * (len(vals) - 1) / mean * 100.0) if mean else 0.0
    half_change = out["change_pct"] or 0.0
    out["fitted_change_pct"] = fitted_change
    changed = max(abs(half_change), abs(fitted_change)) >= TREND_MIN_CHANGE * 100
    if r2 >= TREND_R2_STRONG and changed:
        out["direction"] = "declining" if slope < 0 else "rising"
    elif r2 >= TREND_R2_WEAK and changed:
        out["direction"] = "weak decline" if slope < 0 else "weak rise"
    else:
        out["direction"] = "no clear trend"

    # Robust spike detection (median absolute deviation), ignoring zeros for
    # volume metrics that legitimately contain empty days.
    nonzero = [v for v in vals if v > 0]
    if len(nonzero) >= 5:
        med = _median(nonzero)
        mad = _median([abs(v - med) for v in nonzero]) or 0.0
        if mad > 0:
            for d, v in pairs:
                if v > 0 and (0.6745 * (v - med) / mad) >= SPIKE_MAD_K:
                    out["spikes"].append((d, v, round(0.6745 * (v - med) / mad, 1)))
    out["peaks"] = sorted(((d, v) for d, v in pairs if v > 0), key=lambda p: -p[1])[:5]
    out["weeks"] = weeks
    return out


def describe(t, label, unit="rate", spike_limit=3):
    """One-line human description of a `trends()` dict."""
    if t["n"] == 0:
        return f"{label}: no data reported in this period."
    if t["direction"] == "flat at zero":
        return f"{label}: 0 for every one of the {t['n']} days (no user impact recorded)."
    if t["direction"] == "insufficient data":
        return (f"{label}: only {t['n']} day(s) with data — not enough to call a trend; "
                f"mean {fmt(t['mean'], unit)}.")
    if t["direction"] == "isolated events":
        peaks = sorted(t.get("peaks") or [], key=lambda p: -p[1])[:spike_limit]
        where = (", ".join(f"{d} ({fmt(v, unit)})" for d, v in peaks)
                 if peaks else "a few days")
        return (f"{label}: not a trend — non-zero on only {t['nonzero_days']} of {t['n']} days "
                f"({where}); treat as individual events, not a shift in user behaviour.")
    if t["direction"] == "emerging":
        return (f"{label}: 0 in the first half of the period, now around "
                f"{fmt(t['mean'], unit)} — a new signal worth checking.")
    if t["direction"] == "no clear trend":
        # Deliberately no percentage here: a number in the fact gets quoted as if
        # it were a trend, which is exactly the misreading we want to prevent.
        base = (f"{label}: NO TREND (mean {fmt(t['mean'], unit)}, range "
                f"{fmt(t['min'], unit)}–{fmt(t['max'], unit)}; R²={t['r2']:.2f}) — "
                "flat/noisy, so state no direction and cite no percentage")
        if t["spikes"]:
            top = sorted(t["spikes"], key=lambda s: -s[1])[:spike_limit]
            base += "; isolated peaks on " + ", ".join(f"{d} ({fmt(v, unit)})" for d, v, _ in top)
        return base + "."
    change = t["change_pct"]
    change_s = f"{change:+.1f}%" if change is not None else "n/a"
    base = (f"{label}: mean {fmt(t['mean'], unit)} (range {fmt(t['min'], unit)}–"
            f"{fmt(t['max'], unit)}); 2nd half vs 1st half {change_s}; "
            f"direction '{t['direction']}' (R²={t['r2']:.2f}, "
            f"{t['slope_per_week']:+.4g}/week)")
    if t["spikes"]:
        top = sorted(t["spikes"], key=lambda s: -s[1])[:spike_limit]
        base += "; spikes on " + ", ".join(f"{d} ({fmt(v, unit)})" for d, v, _ in top)
    return base + "."


TAG_BY_DIRECTION = {
    "rising": "UP",
    "declining": "DOWN",
    "weak rise": "WEAK-UP",
    "weak decline": "WEAK-DOWN",
    "no clear trend": "FLAT-NOISE",
    "isolated events": "EVENTS",
    "flat at zero": "FLAT-ZERO",
    "insufficient data": "NO-DATA",
    "emerging": "NEW",
    "no data": "NO-DATA",
}


def tagged(text, t):
    """Prefix a fact with a machine-readable status tag.

    Tags give the language model an unambiguous instruction per fact (only UP /
    DOWN / WEAK-* may be described as a trend), which is much more reliable than
    hoping it reads the caveat buried in the sentence.
    """
    return f"[{TAG_BY_DIRECTION.get(t.get('direction'), 'NO-DATA')}] {text}"


def fmt(value, unit="rate"):
    """Format a value according to its metric kind."""
    if value is None:
        return "n/a"
    if unit == "rate":
        return f"{value * 100:.2f}%"
    if unit == "count":
        return f"{value:,.0f}"
    if unit == "ratio":
        return f"{value:.2f}"
    if unit == "money":
        return f"{value:,.2f}"
    if unit == "number":
        return f"{value:.2f}"
    if unit == "memory":
        # The API reports memory metric sets in kilobytes.
        return f"{value / 1024:,.1f} MB"
    return f"{value:,.4g}"


def weekly_trends(dates, values, min_days_per_week=5):
    """Trend computed on weekly means (partial weeks are dropped).

    Daily series of a small app are dominated by weekday/weekend swings and the
    rounding of user counts; week-over-week is what a human reads as a trend.
    Returns (weeks, trends_dict).
    """
    buckets = defaultdict(list)
    for d, v in zip(dates, values):
        if v is None:
            continue
        y, w, _ = date.fromisoformat(d).isocalendar()
        buckets[(y, w)].append(v)
    # Drop partial weeks at both ends so a 1-day week cannot fake a trend.
    full = [(y, w, vals) for (y, w), vals in sorted(buckets.items())
            if len(vals) >= min_days_per_week]
    weeks = [f"{y}-W{w:02d}" for y, w, _ in full]
    means = [_mean(vals) for _, _, vals in full]
    return weeks, trends(weeks, means, min_points=4)


def trend_line(dates, values, label, unit="rate", prefer_weekly=True):
    """Describe a series, preferring the weekly view when the daily one is noise.

    Returns (text, chosen_trends, used_weekly).
    """
    daily = trends(dates, values)
    if not prefer_weekly:
        return describe(daily, label, unit), daily, False
    weeks, weekly_t = weekly_trends(dates, values)
    if (len(weeks) >= 4
            and weekly_t["direction"] not in ("no clear trend", "insufficient data", "flat at zero")
            and daily["direction"] in ("no clear trend", "weak decline", "weak rise")):
        return (describe(weekly_t, f"{label} (weekly means, {len(weeks)} full weeks)", unit),
                weekly_t, True)
    return describe(daily, label, unit), daily, False


def weekly(dates, values, agg="mean"):
    """Daily series -> ISO-week aggregates. agg: "sum", "mean" or "max".

    Returns [(week, value, n_days)].
    """
    buckets = defaultdict(list)
    for d, v in zip(dates, values):
        if v is None:
            continue
        y, w, _ = date.fromisoformat(d).isocalendar()
        buckets[f"{y}-W{w:02d}"].append(v)
    out = []
    for week in sorted(buckets):
        vals = buckets[week]
        if agg == "sum":
            value = sum(vals)
        elif agg == "max":
            value = max(vals)
        else:
            value = _mean(vals)
        out.append((week, value, len(vals)))
    return out


def weekday_profile(dates, values):
    """{weekday_name: mean} plus the % difference to the overall mean."""
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    buckets = defaultdict(list)
    for d, v in zip(dates, values):
        if v is None:
            continue
        buckets[date.fromisoformat(d).weekday()].append(v)
    if not buckets:
        return {}
    overall = _mean([v for vs in buckets.values() for v in vs])
    out = {}
    for idx, vals in buckets.items():
        m = _mean(vals)
        out[names[idx]] = {"mean": m, "pct_vs_mean": ((m - overall) / overall * 100) if overall else 0.0}
    return out


def correlation(a, b):
    """Pearson r between two {date: value} series on their overlapping dates."""
    common = sorted(set(a) & set(b))
    xs = [a[d] for d in common]
    ys = [b[d] for d in common]
    if len(common) < 5:
        return None, 0
    mx, my = _mean(xs), _mean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None, len(common)
    r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)
    return r, len(common)


def markdown_table(headers, rows, align=None):
    """Small dependency-free markdown table renderer."""
    cols = len(headers)
    align = align or ["---"] * cols
    out = ["| " + " | ".join(str(h) for h in headers) + " |",
           "|" + "|".join(align) + "|"]
    for row in rows:
        cells = [("" if c is None else str(c)) for c in row]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Facts builders — turn a source's JSON into a compact block of computed facts
# ---------------------------------------------------------------------------
def _kind_unit(kind):
    return {"rate": "rate", "count": "count", "money": "money", "memory": "memory"}.get(kind, "rate")


def vitals_facts(app_data, max_days=0):
    """Computed engagement + stability facts from one app's vitals data.

    Returns (facts, notes, tables) where `facts` are one-line strings meant to be
    quoted by an LLM, `notes` flag data-quality caveats, and `tables` are ready
    markdown snippets (weekly rollups, release timeline).
    """
    facts, notes, tables = [], [], []
    metrics = app_data.get("metrics") or {}

    # ---- Engagement proxies from distinctUsers -----------------------------
    # Every rate metric set exposes `distinctUsers`, i.e. the number of users
    # that metric was normalised against. It is the only -- and heavily
    # rounded -- user-count signal available from the Play reporting API, and
    # the different metric sets describe different cohorts (all users / users
    # who launched the app / users doing background work).
    def user_series(set_name, dims=None):
        if set_name not in metrics:
            return {}
        return series(metrics[set_name], "distinctUsers", dims)

    role_specs = [
        ("Active users (distinct users who actively used the app)", ["crashRate", "anrRate"], None),
        ("Users who launched the app (cold-start cohort)", ["slowStartRate"], {"startType": "COLD"}),
        ("Foreground users (low-memory-kill cohort)", ["lmkRate"], None),
        ("Users doing any work incl. background (wakelock/wakeup cohort)",
         ["excessiveWakeupRate", "stuckBackgroundWakelockRate"], None),
    ]
    emitted, seen_signatures = {}, set()
    for label, set_names, dims in role_specs:
        for set_name in set_names:
            s = user_series(set_name, dims)
            if len(s) < 3 or not any(v > 0 for v in s.values()):
                continue
            signature = tuple(round(s[d]) for d in sorted(s))
            if signature in seen_signatures:
                break  # same numbers as an already reported cohort
            seen_signatures.add(signature)
            dates = sorted(s)
            text, t, _w = trend_line(dates, [s[d] for d in dates], label, "count")
            facts.append(tagged(text, t))
            emitted[label] = s
            break

    active = emitted.get("Active users (distinct users who actively used the app)") or {}
    launches = emitted.get("Users who launched the app (cold-start cohort)") or {}
    if active and launches:
        ratio_d, ratios = [], []
        for d in sorted(set(active) & set(launches)):
            if active[d] > 0:
                ratio_d.append(d)
                ratios.append(launches[d] / active[d])
        if len(ratio_d) >= 7:
            text, t, _w = trend_line(ratio_d, ratios,
                                     "Launch penetration (launching users / active users)", "ratio")
            facts.append(tagged(text, t))
    if active:
        missing_launch = [s for s in ("slowStartRate", "crashRate", "anrRate") if s not in metrics]
        if missing_launch:
            notes.append(
                "These metric sets returned no rows for this app: " + ", ".join(missing_launch)
                + " — usually because usage is too low for Play to report them."
            )

    # ---- Stability metrics -------------------------------------------------
    zero_sets, moved_facts = [], []
    for set_name, spec in VITALS_METRIC_SETS.items():
        if set_name not in metrics:
            continue
        unit = _kind_unit(spec.get("kind"))
        dim_groups = [None]
        if "startType" in spec.get("dimensions", []):
            dim_groups = [{"startType": v} for v in sorted(grouped_series(metrics[set_name], spec["primary"], "startType"))] or [None]
        for dims in dim_groups:
            s = series(metrics[set_name], spec["primary"], dims)
            if not s:
                continue
            label = spec["label"] + (f" [{dims['startType']}]" if dims else "")
            dates = sorted(s)
            t = trends(dates, [s[d] for d in dates])
            if t["direction"] == "flat at zero":
                zero_sets.append(label)
                continue
            text, _t, _weekly = trend_line(dates, [s[d] for d in dates], label, unit)
            moved_facts.append(tagged(text, _t))

    if zero_sets:
        facts.append("Metrics that stayed at exactly 0 for the whole period "
                     "(no user impact; do not spend report space on them): "
                     + ", ".join(zero_sets) + ".")
    facts.extend(moved_facts)

    # ---- Rolling (API-provided) windows for context ------------------------
    for set_name, spec in VITALS_METRIC_SETS.items():
        if set_name not in metrics:
            continue
        rolling = f"{spec['primary']}28dUserWeighted"
        s = series(metrics[set_name], rolling)
        # Skip the summary line for metrics that never left zero: nothing to see.
        if len(s) >= 7 and any(v > ZERO_EPS for v in s.values()):
            first_d, last_d = min(s), max(s)
            facts.append(
                f"{spec['label']}: 28-day user-weighted value moved from "
                f"{fmt(s[first_d], _kind_unit(spec.get('kind')))} ({first_d}) to "
                f"{fmt(s[last_d], _kind_unit(spec.get('kind')))} ({last_d}) "
                "— use this as the stable, month-scale picture instead of single days."
            )

    # ---- Error counts by report type --------------------------------------
    err_rows = []
    for report_type, s in grouped_series(metrics.get("errorCounts"), "errorReportCount", "reportType").items():
        dates = sorted(s)
        total = sum(s.values())
        err_rows.append([report_type, int(total), len([v for v in s.values() if v > 0])])
    if err_rows:
        tables.append(("Reported error events (absolute, from errorCountSet)",
                       markdown_table(["Report type", "Total reports", "Days with >=1 report"], err_rows,
                                      ["---", "---:", "---:"])))

    # ---- Error issues (grouped causes) ------------------------------------
    issues = app_data.get("error_issues") or {}
    for kind, items in issues.items():
        if not items:
            continue
        ranked = sorted(items, key=lambda i: -_safe_int(i.get("errorReportCount")))[:5]
        rows = []
        for i in ranked:
            ver = (i.get("lastAppVersion") or {}).get("versionCode")
            rows.append([
                i.get("cause") or i.get("name", "?"),
                i.get("errorReportCount", "?"),
                i.get("distinctUsers", "?"),
                ver or "?",
                (i.get("lastErrorReportTime") or "")[:10] or "?",
            ])
        tables.append((f"Grouped {kind} issues (Play Console issue clusters)",
                       markdown_table(["Cause / signature", "Reports", "Users", "Last version", "Last seen"],
                                      rows, ["---", "---:", "---:", "---:", "---"])))

    # ---- Anomalies (API-detected) -----------------------------------------
    anomalies = app_data.get("anomalies") or []
    if anomalies:
        rows = []
        for a in anomalies:
            spec = a.get("timelineSpec") or {}
            st = spec.get("startTime") or {}
            et = spec.get("endTime") or {}
            mv = a.get("metric") or {}
            rows.append([
                (a.get("metricSet") or "").rsplit("/", 1)[-1],
                mv.get("metric", "?"),
                f"{st.get('year')}-{st.get('month', 1):02d}-{st.get('day', 1):02d}"
                f" .. {et.get('year')}-{et.get('month', 1):02d}-{et.get('day', 1):02d}",
                _num(mv) if mv else "?",
            ])
        tables.append(("Anomalies detected by Google Play (only regressions are flagged)",
                       markdown_table(["Metric set", "Metric", "Period", "Value"], rows)))
    else:
        facts.append("Google Play anomaly detection flagged no regressions in this period.")

    # ---- Releases ----------------------------------------------------------
    releases = app_data.get("releases") or {}
    versions_seen = releases.get("versions_seen") or {}
    if versions_seen:
        names = releases.get("names") or {}
        rows = [[vc, names.get(vc, ""), first] for vc, first in sorted(versions_seen.items(), key=lambda kv: kv[1])]
        tables.append(("App versions observed in vitals (first day each appears = rollout date)",
                       markdown_table(["versionCode", "Version name", "First seen"], rows)))
        if len(rows) > 1:
            facts.append(
                "A new version shipped during the period ("
                + ", ".join(f"{r[1] or r[0]} first seen {r[2]}" for r in rows[1:])
                + "). Check whether metrics changed right after that date."
            )

    # ---- Data quality ------------------------------------------------------
    if active:
        gran = count_granularity(list(active.values()))
        if gran and gran >= 10:
            notes.append(
                f"User counts from the Play API are rounded to multiples of {gran:g}; "
                "day-to-day differences smaller than that (and percentage changes on "
                "small bases) are noise, not a signal."
            )
        if max(active.values() or [0]) <= 30:
            notes.append(
                "The app is below the traffic level where Play vitals are statistically "
                "meaningful; treat rate metrics as anecdotal and prefer absolute error "
                "counts and issue clusters."
            )
    missing = [s for s, spec in VITALS_METRIC_SETS.items()
               if not spec["optional"] and s not in metrics]
    if missing:
        notes.append("Not returned by the API for this app: " + ", ".join(missing) + ".")
    return facts, notes, tables


def _safe_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def admob_facts(app_data, period, active_users=None):
    """Computed monetization facts from one app's AdMob data.

    `active_users` optionally maps {date: distinctUsers} so we can express
    monetization per active user (an engagement-intensity proxy).
    Returns (facts, notes, tables).
    """
    facts, notes, tables = [], [], []
    units = app_data.get("ad_units") or {}
    per_day = defaultdict(lambda: defaultdict(float))
    per_format_day = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    unit_meta = {}
    for unit_id, ud in units.items():
        unit_meta[unit_id] = ud.get("ad_format", "UNKNOWN")
        for row in ud.get("rows") or []:
            d = row.get("date")
            if not d:
                continue
            for key in ("ad_requests", "matched_requests", "impressions", "clicks", "estimated_earnings"):
                per_day[d][key] += row.get(key) or 0
            for key in ("ad_requests", "matched_requests", "impressions", "clicks", "estimated_earnings"):
                per_format_day[ud.get("ad_format", "UNKNOWN")][d][key] += row.get(key) or 0

    if not per_day:
        return ["No AdMob rows were returned for this app in the period."], notes, tables

    dates = sorted(per_day)

    def totals(days=None):
        agg = defaultdict(float)
        for d in (days or dates):
            for k, v in per_day[d].items():
                agg[k] += v
        return agg

    tot = totals()
    def ratio(a, b):
        return (a / b) if b else 0.0

    metrics = {
        "Ad requests per day": ([per_day[d]["ad_requests"] for d in dates], "count"),
        "Impressions per day": ([per_day[d]["impressions"] for d in dates], "count"),
        "Estimated earnings per day": ([per_day[d]["estimated_earnings"] for d in dates], "money"),
        "eCPM": ([ratio(per_day[d]["estimated_earnings"], per_day[d]["impressions"]) * 1000 for d in dates], "money"),
        "Match rate": ([ratio(per_day[d]["matched_requests"], per_day[d]["ad_requests"]) for d in dates], "rate"),
        "Show rate (impressions / matched)": ([ratio(per_day[d]["impressions"], per_day[d]["matched_requests"]) for d in dates], "rate"),
        "CTR": ([ratio(per_day[d]["clicks"], per_day[d]["impressions"]) for d in dates], "rate"),
    }
    if active_users:
        aligned = [d for d in dates if active_users.get(d)]
        if len(aligned) >= 7:
            metrics["Ad requests per active user (session-intensity proxy)"] = (
                [per_day[d]["ad_requests"] / active_users[d] for d in aligned], "ratio")
            metrics["Impressions per active user"] = (
                [per_day[d]["impressions"] / active_users[d] for d in aligned], "ratio")
            facts.append(
                f"Active users available for {len(aligned)} of {len(dates)} AdMob days — the "
                "per-user ratios below use only those days."
            )

    for label, (vals, unit) in metrics.items():
        if not any(v for v in vals if v is not None):
            continue
        text, t, _weekly = trend_line(dates, vals, label, unit)
        facts.append(tagged(text, t))

    # Revenue decomposition: earnings = impressions x eCPM, so state which
    # driver moved instead of letting the model guess.
    half = len(dates) // 2
    if half >= 5:
        a = totals(dates[:half])
        b = totals(dates[half:])
        n_a, n_b = len(dates[:half]), len(dates[half:])
        def per(d, k, n):
            return d[k] / n if n else 0.0
        imp_a, imp_b = per(a, "impressions", n_a), per(b, "impressions", n_b)
        ecpm_a = ratio(a["estimated_earnings"], a["impressions"]) * 1000
        ecpm_b = ratio(b["estimated_earnings"], b["impressions"]) * 1000
        req_a, req_b = per(a, "ad_requests", n_a), per(b, "ad_requests", n_b)
        def pct(x, y):
            return f"{(y - x) / x * 100:+.1f}%" if x else "n/a"
        facts.append(
            "Revenue decomposition (2nd half vs 1st half of the period): "
            f"ad requests {req_a:,.0f} → {req_b:,.0f}/day ({pct(req_a, req_b)}), "
            f"impressions {imp_a:,.0f} → {imp_b:,.0f}/day ({pct(imp_a, imp_b)}), "
            f"eCPM {ecpm_a:,.2f} → {ecpm_b:,.2f} ({pct(ecpm_a, ecpm_b)}), "
            f"earnings/day {per(a, 'estimated_earnings', n_a):,.2f} → {per(b, 'estimated_earnings', n_b):,.2f} "
            f"({pct(per(a, 'estimated_earnings', n_a), per(b, 'estimated_earnings', n_b))}). "
            "Earnings = impressions x eCPM: say explicitly which side moved."
        )
        # Give the same four series their statistical verdict, so the model cannot
        # quote the half-vs-half numbers as if they were established trends.
        verdicts = []
        for label, vals in (
            ("ad requests", [per_day[d]["ad_requests"] for d in dates]),
            ("impressions", [per_day[d]["impressions"] for d in dates]),
            ("eCPM", [ratio(per_day[d]["estimated_earnings"], per_day[d]["impressions"]) * 1000
                      for d in dates]),
            ("earnings", [per_day[d]["estimated_earnings"] for d in dates]),
        ):
            _w, wt = weekly_trends(dates, vals)
            verdicts.append(f"{label}: {wt['direction']} (R²={wt['r2']:.2f})")
        facts.append("Trend verdicts for the revenue drivers (weekly basis, use these words): "
                     + "; ".join(verdicts) + ".")

    # Per-format table (weekly, compact -> cheap in tokens, and comparable).
    fmt_rows = []
    for fmt, by_day in sorted(per_format_day.items()):
        dd = sorted(by_day)
        if not dd:
            continue
        agg = defaultdict(float)
        for d in dd:
            for k, v in by_day[d].items():
                agg[k] += v
        fmt_rows.append([
            fmt,
            f"{agg['ad_requests']:,.0f}",
            f"{agg['impressions']:,.0f}",
            f"{ratio(agg['matched_requests'], agg['ad_requests']) * 100:.1f}%",
            f"{ratio(agg['impressions'], agg['matched_requests']) * 100:.1f}%",
            f"{ratio(agg['clicks'], agg['impressions']) * 100:.2f}%",
            f"{ratio(agg['estimated_earnings'], agg['impressions']) * 1000:,.2f}",
            f"{agg['estimated_earnings']:,.2f}",
        ])
    if fmt_rows:
        tables.append(("AdMob totals by ad format",
                       markdown_table(["Format", "Requests", "Impressions", "Match", "Show", "CTR", "eCPM", "Earnings"],
                                      fmt_rows, ["---", "---:", "---:", "---:", "---:", "---:", "---:", "---:"])))

    # Week-over-week table for the revenue-driver metrics (daily sums; the last
    # week is usually partial, which the Days column makes obvious).
    wk_rows = []
    req_by_week = {w: (v, n) for w, v, n in weekly(dates, [per_day[d]["ad_requests"] for d in dates], "sum")}
    imp_by_week = {w: (v, n) for w, v, n in weekly(dates, [per_day[d]["impressions"] for d in dates], "sum")}
    earn_by_week = {w: (v, n) for w, v, n in weekly(dates, [per_day[d]["estimated_earnings"] for d in dates], "sum")}
    for week in sorted(req_by_week):
        imp, n_days = imp_by_week.get(week, (0, 0))
        earn, _n = earn_by_week.get(week, (0, 0))
        wk_rows.append([week, str(n_days), f"{req_by_week[week][0]:,.0f}", f"{imp:,.0f}",
                        f"{earn / imp * 1000:,.2f}" if imp else "-", f"{earn:,.2f}"])
    if len(wk_rows) >= 2:
        tables.append(("AdMob weekly rollup",
                       markdown_table(["Week", "Days", "Requests", "Impressions", "eCPM", "Earnings"],
                                      wk_rows, ["---", "---:", "---:", "---:", "---:", "---:"])))

    # Dead weight: ad units with requests but (almost) no impressions.
    dead = []
    for unit_id, ud in units.items():
        rows = ud.get("rows") or []
        reqs = sum(r.get("ad_requests") or 0 for r in rows)
        imps = sum(r.get("impressions") or 0 for r in rows)
        if reqs >= 50 and imps == 0:
            dead.append(f"{unit_id} ({unit_meta.get(unit_id)}) got {reqs:,.0f} requests but 0 impressions")
    if dead:
        facts.append("Ad units producing requests but no impressions: " + "; ".join(dead) + ".")

    return facts, notes, tables


def engagement_facts(app_data, active_users=None):
    """Computed facts from Play Console bulk exports.

    Fields come from the monthly CSVs: installs/uninstalls/install events,
    `installed_base` (the "Active Device Installs" column = installed base),
    ratings (`average_rating` per day, `total_average_rating` cumulative) and
    store-listing visitors/acquirers/conversion.
    """
    facts, notes, tables = [], [], []
    daily = app_data.get("daily") or {}
    if not daily:
        return ["No Play Console engagement rows were returned for this app."], notes, tables

    dates = sorted(daily)

    def col(name):
        return [daily[d].get(name) for d in dates]

    spec = [
        ("installs", "Daily installs", "count"),
        ("install_events", "Daily install events (all sources)", "count"),
        ("installed_base", "Installed base (Active Device Installs)", "count"),
        ("store_listing_visitors", "Store listing visitors", "count"),
        ("store_listing_acquirers", "Store listing acquirers", "count"),
        ("store_listing_conversion_rate", "Store listing conversion rate", "rate"),
        ("average_rating", "Average rating of ratings received that day", "number"),
        ("total_average_rating", "Cumulative average rating", "number"),
    ]
    for key, label, unit in spec:
        vals = col(key)
        if all(v is None for v in vals):
            continue
        if key == "installed_base":
            # A stock, not a flow: report level + change, not a "trend of installs".
            present = [(d, daily[d]["installed_base"]) for d in dates if daily[d].get("installed_base")]
            if len(present) >= 2:
                first_d, first_v = present[0]
                last_d, last_v = present[-1]
                change = (last_v - first_v) / first_v * 100 if first_v else 0.0
                t = trends([d for d, _ in present], [v for _, v in present])
                facts.append(
                    f"Installed base: {first_v:,.0f} on {first_d} → {last_v:,.0f} on {last_d} "
                    f"({change:+.1f}%). This is the device base (stock), not installs."
                )
                del t
            continue
        t = trends(dates, vals)
        if t["n"] >= 3:
            facts.append(tagged(describe(t, label, unit), t))

    # ---- Acquisition vs churn ---------------------------------------------
    installs = col("installs")
    # "Daily Device Uninstalls" is always 0 in practice; the meaningful churn
    # signal is the user-level uninstall column (or the event counter).
    churn_col = "device_uninstalls"
    for candidate in ("user_uninstalls", "uninstall_events", "device_uninstalls"):
        if any(v is not None for v in col(candidate)):
            churn_col = candidate
            break
    churn = col(churn_col)
    if any(v is not None for v in installs) and any(v is not None for v in churn):
        tot_i = sum(v or 0 for v in installs)
        tot_u = sum(v or 0 for v in churn)
        if tot_i:
            verdict = ("net loss" if tot_u > tot_i else "net growth")
            facts.append(
                f"Over the period: {tot_i:,.0f} installs vs {tot_u:,.0f} uninstalls "
                f"({churn_col}), i.e. uninstall/install ratio {tot_u / tot_i:.2f} → {verdict}."
            )

    base_col = "installed_base" if any(v is not None for v in col("installed_base")) else None

    # ---- Retention proxies -------------------------------------------------
    # (a) installs relative to the active base: how much of the base turns over.
    if active_users and any(v is not None for v in installs):
        common = [d for d in dates if daily[d].get("installs") is not None and active_users.get(d)]
        if len(common) >= 7:
            ratios = [daily[d]["installs"] / active_users[d] for d in common if active_users[d] > 0]
            if ratios:
                m = _mean(ratios)
                verdict = ("fast turnover — retention, not acquisition, is the constraint"
                           if m > 0.10 else "the base is stable; growth has to come from acquisition")
                facts.append(
                    f"Install-to-active-user ratio averages {m:.2f} (installs ≈ {m * 100:.1f}% of daily "
                    f"active users) → {verdict}."
                )
    # (b) DAU / installed base: the closest thing to a whole-product retention rate.
    if active_users and base_col:
        common = [d for d in dates if daily[d].get(base_col) and active_users.get(d)]
        if len(common) >= 7:
            ratios = [active_users[d] / daily[d][base_col] for d in common]
            t = trends(common, ratios)
            facts.append(tagged(describe(
                t, "Engagement rate (active users / installed base) — a retention proxy", "rate"
            ), t))
            # The *level* is the insight here, even when there is no trend: a 2%
            # engagement rate means the installed base is mostly dormant.
            level = _mean(ratios) * 100
            if level < 10:
                facts.append(
                    f"Level check: the engagement rate averages {level:.1f}%, i.e. only about "
                    f"{level * 10:.0f} of every 1,000 devices with the app installed used it on a "
                    "typical day. The installed base is largely dormant, so growth depends on "
                    "re-activation or new installs rather than on retaining active users."
                )
            notes.append(
                "Active users come from Play vitals (rounded to 1-2 significant figures) and the "
                "installed base from the Play Console export, so the ratio is coarse but directional."
            )

    wk_rows = []
    for key, label in (("installs", "Installs"), (churn_col, "Uninstalls"),
                       ("installed_base", "Installed base"),
                       ("store_listing_visitors", "Store visitors"),
                       ("store_listing_acquirers", "Store acquirers")):
        if all(daily[d].get(key) is None for d in dates):
            continue
        agg = "max" if key == "installed_base" else "sum"
        wmap = dict((w, v) for w, v, _ in weekly(dates, col(key), agg))
        if wmap:
            wk_rows.append((label, wmap))
    if wk_rows:
        weeks = sorted({w for _, wmap in wk_rows for w in wmap})
        body = []
        for week in weeks:
            body.append([week] + [(f"{wmap[week]:,.0f}" if week in wmap else "") for _, wmap in wk_rows])
        tables.append(("Play Console weekly rollup",
                       markdown_table(["Week"] + [label for label, _ in wk_rows], body,
                                      ["---"] + ["---:"] * len(wk_rows))))

    return facts, notes, tables

#!/usr/bin/env python3
"""
fetch_data.py — Fetch Google Play data (vitals + engagement signals + reviews)
for the apps listed in PACKAGE_NAMES and store it as JSON under data/.

What it collects
----------------
1. Vitals metric sets (Play Developer Reporting API v1beta1):
   ANR rate, crash rate, slow start rate, LMK rate, stuck background wakelocks,
   excessive wakeups, and (when the app supports them) slow rendering + memory.
   For every rate we also request:
     * `userPerceived*`     — only crashes/ANRs the user actually saw
     * `*7dUserWeighted`    — rolling 7-day, user-weighted (the stable picture)
     * `*28dUserWeighted`   — rolling 28-day, user-weighted
     * `distinctUsers`      — the only user-count signal the Play API exposes
2. Anomalies: regressions Google itself already detected (`anomalies.list`).
3. Error issues: grouped crash/ANR clusters with cause, affected users, version.
4. Releases: which versionCodes were serving, and the first day each appeared in
   the vitals time series (a free, API-only release timeline).
5. Optional user reviews (Android Publisher API) with `--reviews`.

The JSON is intentionally close to the raw API responses: analysis.py knows how
to turn it into trend facts, and old data files keep working.

Usage
-----
  python3 fetch_data.py                       # 7 days of vitals (default)
  python3 fetch_data.py --days 28             # 4 weeks -> trends become legible
  python3 fetch_data.py --days 42 --reviews   # 6 weeks + latest reviews
  python3 fetch_data.py --reviews-only        # reviews only, no vitals
  python3 fetch_data.py --fast                # skip optional metric sets
"""

import os
import re
import json
import time
import argparse
from datetime import datetime, timedelta

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from dotenv import load_dotenv

import analysis

load_dotenv()

REPORTING_SCOPE = "https://www.googleapis.com/auth/playdeveloperreporting"
PUBLISHER_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
# Dimension used to break crash/ANR/slow-start down by shipped version.
VERSION_DIMENSION = "versionCode"
# The client library ships a cached API description that lags behind the live
# API, so brand-new metric sets (e.g. memory usage) are unknown to it.
DISCOVERY_URL = "https://playdeveloperreporting.googleapis.com/$discovery/rest?version=v1beta1"


def _credentials_path():
    path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not path or not os.path.exists(path):
        raise FileNotFoundError(
            f"Service account file not found at {path!r}. Set GOOGLE_APPLICATION_CREDENTIALS in .env."
        )
    return path


def get_reporting_service(refresh_discovery=False):
    """Build the Play Developer Reporting client.

    `refresh_discovery=True` fetches the live discovery document instead of the
    one bundled with google-api-python-client, which exposes metric sets the
    library does not know about yet (memory usage, for instance).
    """
    credentials = service_account.Credentials.from_service_account_file(
        _credentials_path(), scopes=[REPORTING_SCOPE]
    )
    service = None
    if not refresh_discovery:
        service = build("playdeveloperreporting", "v1beta1", credentials=credentials)
        # The description bundled with google-api-python-client lags the live API, so
        # newer metric sets (memory, render) can be missing. Upgrade silently instead
        # of making the user discover --refresh-discovery on their own.
        expected = {spec["method"] for spec in analysis.VITALS_METRIC_SETS.values()}
        if expected - available_vitals_methods(service):
            missing = sorted(expected - available_vitals_methods(service))
            print(f"  (client library is missing metric sets: {', '.join(missing)}; "
                  "loading the live API description)")
            refresh_discovery = True
    if refresh_discovery:
        import urllib.request
        from googleapiclient.discovery import build_from_document

        document = urllib.request.urlopen(DISCOVERY_URL, timeout=30).read().decode("utf-8")
        return build_from_document(document, credentials=credentials)
    return service


def available_vitals_methods(service):
    """Resource names the API description knows about (guards version drift)."""
    try:
        return set(service._rootDesc["resources"]["vitals"]["resources"].keys())
    except (AttributeError, KeyError):
        return set()


def get_androidpublisher_service():
    """Service for the Android Publisher API (used for reviews)."""
    credentials = service_account.Credentials.from_service_account_file(
        _credentials_path(), scopes=[PUBLISHER_SCOPE]
    )
    return build("androidpublisher", "v3", credentials=credentials)


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------
def execute_with_freshness_check(resource, name, body):
    """Run a vitals query, retrying once if the API rejects the end date.

    The Play reporting API lags a few days; it answers with the newest date it
    has ("current freshness") and we resend the query with that end date.
    Returns (response, adjusted_end_time_or_None).
    """
    try:
        return resource.query(name=name, body=body).execute(), None
    except HttpError as e:
        error_msg = str(e)
        if "field should be at most the current freshness" in error_msg:
            match = re.search(r"freshness (\d{4}-\d{2}-\d{2})", error_msg)
            if match:
                fresh_date = datetime.strptime(match.group(1), "%Y-%m-%d")
                print(f"  Adjusting end_date to freshness: {match.group(1)}")
                new_end_time = {"year": fresh_date.year, "month": fresh_date.month, "day": fresh_date.day}
                body["timelineSpec"]["endTime"] = new_end_time
                return resource.query(name=name, body=body).execute(), new_end_time
        raise


def _query_metric_set(service, package_name, set_name, spec, timeline_spec):
    """Query one metric set, degrading gracefully when a metric is rejected.

    Some metric sets exist but reject specific metrics for a given app (for
    example the render metrics are game-only). We first try the full metric
    list, then fall back to the primary metric + distinctUsers, and finally give
    up — returning None so the caller can note the metric set as unavailable.
    """
    if spec["method"] not in available_vitals_methods(service):
        return None, None, (
            f"metric set '{set_name}' is unknown to the installed API client description "
            "(run with --refresh-discovery or upgrade google-api-python-client)"
        )
    resource = getattr(service.vitals(), spec["method"])()
    name = f"apps/{package_name}/{spec['resource']}"
    attempts = [spec["metrics"]]
    minimal = [spec["primary"], "distinctUsers"]
    if minimal != spec["metrics"]:
        attempts.append(minimal)
    last_error = None
    for metrics in attempts:
        body = {"timelineSpec": timeline_spec, "metrics": metrics}
        if spec.get("dimensions"):
            body["dimensions"] = spec["dimensions"]
        try:
            response, adjusted = execute_with_freshness_check(resource, name, body)
            return response or {"rows": []}, adjusted, None
        except HttpError as e:
            last_error = str(e)
            if "freshness" in last_error:
                raise
            continue
    return None, None, last_error


def fetch_vitals(service, package_name, start_date, end_date, include_optional=True):
    """Fetch every supported vitals metric set for one package."""
    data = {"package_name": package_name, "metrics": {}, "unavailable_metrics": {}}
    timeline_spec = {
        "aggregationPeriod": "DAILY",
        "startTime": {"year": start_date.year, "month": start_date.month, "day": start_date.day},
        "endTime": {"year": end_date.year, "month": end_date.month, "day": end_date.day},
    }

    for set_name, spec in analysis.VITALS_METRIC_SETS.items():
        if spec.get("optional") and not include_optional:
            continue
        print(f"  Fetching {set_name}...")
        response, adjusted, error = _query_metric_set(service, package_name, set_name, spec, timeline_spec)
        if adjusted:
            timeline_spec["endTime"] = adjusted
        if response is None:
            if not spec.get("optional"):
                data["unavailable_metrics"][set_name] = (error or "unknown error")[:200]
                print(f"    -> unavailable ({str(error)[:80]})")
            else:
                print("    -> not available for this app (skipped)")
            continue
        data["metrics"][set_name] = response
        time.sleep(0.15)

    # Error counts by report type (absolute counts, always meaningful even for
    # apps so small that every rate rounds to 0).
    print("  Fetching errorCounts...")
    try:
        response, adjusted = execute_with_freshness_check(
            service.vitals().errors().counts(),
            f"apps/{package_name}/errorCountMetricSet",
            {
                "timelineSpec": timeline_spec,
                "metrics": ["errorReportCount", "distinctUsers"],
                "dimensions": ["reportType"],
            },
        )
        if adjusted:
            timeline_spec["endTime"] = adjusted
        data["metrics"]["errorCounts"] = response or {"rows": []}
    except HttpError as e:
        data["unavailable_metrics"]["errorCounts"] = str(e)[:200]
        print(f"    -> unavailable ({str(e)[:80]})")
    time.sleep(0.15)

    # Version breakdown: lets the report tie metric moves to a release.
    print("  Fetching per-version crash/ANR/slow-start...")
    for label, set_name in (
        ("crashRateByVersion", "crashRate"),
        ("anrRateByVersion", "anrRate"),
        ("slowStartByVersion", "slowStartRate"),
    ):
        spec = analysis.VITALS_METRIC_SETS[set_name]
        dims = list(spec["dimensions"]) + [VERSION_DIMENSION]
        if spec["method"] not in available_vitals_methods(service):
            continue
        resource = getattr(service.vitals(), spec["method"])()
        body = {
            "timelineSpec": timeline_spec,
            "metrics": [spec["primary"], "distinctUsers"],
            "dimensions": dims,
        }
        try:
            response, adjusted = execute_with_freshness_check(
                resource, f"apps/{package_name}/{spec['resource']}", body
            )
            if adjusted:
                timeline_spec["endTime"] = adjusted
            if response and response.get("rows"):
                data["metrics"][label] = response
        except HttpError as e:
            print(f"    -> {label} unavailable ({str(e)[:60]})")
        time.sleep(0.15)

    # Anomalies: regressions Google already detected.
    print("  Fetching anomalies...")
    try:
        anomalies, token = [], None
        while True:
            kwargs = {"parent": f"apps/{package_name}", "pageSize": 100}
            if token:
                kwargs["pageToken"] = token
            resp = service.anomalies().list(**kwargs).execute()
            anomalies.extend(resp.get("anomalies") or [])
            token = resp.get("nextPageToken")
            if not token:
                break
        data["anomalies"] = anomalies
    except HttpError as e:
        data["anomalies"] = []
        data["unavailable_metrics"]["anomalies"] = str(e)[:200]
    time.sleep(0.15)

    # Grouped error issues (crash / ANR clusters with causes).
    print("  Fetching error issues...")
    data["error_issues"] = fetch_error_issues(service, package_name, start_date, end_date)

    # Release info: serving versions + first day each version appears in vitals.
    data["releases"] = collect_releases(service, package_name, data["metrics"])

    data["period"] = {"start": start_date.isoformat(), "end": end_date.isoformat()}
    return data


def fetch_error_issues(service, package_name, start_date, end_date, page_size=25):
    """Grouped crash/ANR issues (cause, users, reports, last version)."""
    issues = {}
    for issue_type in ("CRASH", "ANR"):
        try:
            resp = service.vitals().errors().issues().search(
                parent=f"apps/{package_name}",
                pageSize=page_size,
                filter=f"errorIssueType = {issue_type}",
                interval_startTime_year=start_date.year,
                interval_startTime_month=start_date.month,
                interval_startTime_day=start_date.day,
                interval_endTime_year=end_date.year,
                interval_endTime_month=end_date.month,
                interval_endTime_day=end_date.day,
            ).execute()
            found = resp.get("errorIssues") or []
            if found:
                issues[issue_type] = found
        except HttpError as e:
            print(f"    -> issues {issue_type} unavailable ({str(e)[:60]})")
        time.sleep(0.15)
    return issues


def collect_releases(service, package_name, metrics):
    """Map versionCode -> version name, and record the first day each appears.

    The Play reporting API has no release-date resource, but the versionCode
    dimension of the vitals time series effectively gives us one. Version *names*
    come from the release filter options (no extra OAuth scope required).
    """
    versions_seen = {}
    for set_name in ("crashRateByVersion", "anrRateByVersion", "slowStartByVersion"):
        for day, dims, _values in analysis.iter_metric_rows(metrics.get(set_name)):
            version = dims.get(VERSION_DIMENSION)
            if not version:
                continue
            if version not in versions_seen or day < versions_seen[version]:
                versions_seen[version] = day

    names = {}
    try:
        resp = service.apps().fetchReleaseFilterOptions(name=f"apps/{package_name}").execute()
        for track in resp.get("tracks") or []:
            for release in track.get("servingReleases") or []:
                for code in release.get("versionCodes") or []:
                    names[str(code)] = release.get("displayName") or ""
    except HttpError:
        pass
    return {"versions_seen": versions_seen, "names": names}


def fetch_reviews(pub_service, package_name, count, max_age_days=0):
    """Fetch the latest user reviews for a package (API has no date filter)."""
    print(f"  Fetching up to {count} latest reviews...")
    response = pub_service.reviews().list(
        packageName=package_name, maxResults=min(count, 100)
    ).execute()
    time.sleep(0.15)

    raw_reviews = response.get("reviews", [])
    if not raw_reviews:
        print("  No reviews found.")
        return {"count": 0, "latest": []}

    cutoff_dt = None
    if max_age_days > 0:
        cutoff_dt = datetime.utcnow() - timedelta(days=max_age_days)
        print(f"  Filtering to reviews from the last {max_age_days} days "
              f"(since {cutoff_dt.strftime('%Y-%m-%d')})")

    reviews = []
    for rev in raw_reviews:
        comments = rev.get("comments") or []
        if not comments:
            continue
        uc = comments[0].get("userComment", {})
        last_modified_secs = (uc.get("lastModified") or {}).get("seconds", 0)
        last_modified_str = "unknown"
        if last_modified_secs:
            review_dt = datetime.fromtimestamp(int(last_modified_secs))
            last_modified_str = review_dt.strftime("%Y-%m-%d %H:%M:%S")
            if cutoff_dt and review_dt < cutoff_dt:
                continue
        reviews.append({
            "reviewId": rev.get("reviewId"),
            "authorName": rev.get("authorName", "Anonymous"),
            "starRating": uc.get("starRating"),
            "text": uc.get("text", ""),
            "thumbsUpCount": uc.get("thumbsUpCount", 0),
            "thumbsDownCount": uc.get("thumbsDownCount", 0),
            "lastModified": last_modified_str,
            "reviewerLanguage": uc.get("reviewerLanguage", ""),
            "appVersionName": uc.get("appVersionName", ""),
        })

    return {"count": len(reviews), "latest": reviews}


def main():
    parser = argparse.ArgumentParser(description="Fetch Google Play data (vitals, engagement, reviews).")
    parser.add_argument("--packages", type=str, help="Comma separated list of package names")
    parser.add_argument("--days", type=int, default=28,
                        help="Days of vitals to fetch (default 28; use >=14 so trends are meaningful)")
    parser.add_argument("--reviews", action="store_true", help="Also fetch user reviews for each app")
    parser.add_argument("--reviews-only", action="store_true", help="Skip vitals, only fetch latest user reviews")
    parser.add_argument("--reviews-count", type=int, default=50, help="Number of latest reviews per app (max 100)")
    parser.add_argument("--reviews-days", type=int, default=0,
                        help="Filter reviews by age in days (0 = no filter). Defaults to --days with --reviews.")
    parser.add_argument("--fast", action="store_true",
                        help="Skip optional metric sets (memory, render) and per-version breakdowns")
    parser.add_argument("--refresh-discovery", action="store_true",
                        help="Fetch the live API description instead of the client library's cached copy "
                             "(needed for the newest metric sets, e.g. memory usage)")
    args = parser.parse_args()

    package_names = []
    if args.packages:
        package_names = [p.strip() for p in args.packages.split(",") if p.strip()]
    elif os.getenv("PACKAGE_NAMES"):
        package_names = [p.strip() for p in os.getenv("PACKAGE_NAMES").split(",") if p.strip()]
    else:
        raise ValueError("No package names provided. Use --packages or set PACKAGE_NAMES in .env")

    reporting_service = None
    pub_service = None
    if args.reviews_only or args.reviews:
        pub_service = get_androidpublisher_service()
    if not args.reviews_only:
        reporting_service = get_reporting_service(refresh_discovery=args.refresh_discovery)

    if args.reviews_days > 0:
        reviews_max_age = args.reviews_days
    elif args.reviews_only:
        reviews_max_age = 0
    else:
        reviews_max_age = args.days

    # The vitals API lags a couple of days; the freshness retry corrects it.
    end_date_dt = datetime.utcnow() - timedelta(days=2)
    start_date_dt = end_date_dt - timedelta(days=args.days)
    end_date_inclusive = end_date_dt + timedelta(days=1)

    data_dir = "data"
    os.makedirs(data_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    all_data = {}
    for pkg in package_names:
        print(f"Fetching data for {pkg}...")
        if args.reviews_only:
            data = {"package_name": pkg}
        else:
            data = fetch_vitals(reporting_service, pkg, start_date_dt, end_date_inclusive,
                                include_optional=not args.fast)

        if args.reviews or args.reviews_only:
            data["reviews"] = fetch_reviews(pub_service, pkg, args.reviews_count, reviews_max_age)

        all_data[pkg] = data

    prefix = "reviews" if args.reviews_only else "vitals"
    filepath = os.path.join(data_dir, f"{prefix}_{timestamp}.json")
    with open(filepath, "w") as f:
        json.dump(all_data, f, indent=2)
    print(f"Data saved to {filepath}")


if __name__ == "__main__":
    main()

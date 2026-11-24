#!/usr/bin/env python3
"""
fetch_play_console.py — Fetch *engagement* data (installs, installed base, ratings,
store-listing visitors/conversion) for your apps from the Play Console bulk
exports, and save it as data/engagement_<timestamp>.json.

Why this exists
---------------
The Play Developer Reporting API only exposes vitals (crashes, ANRs, start times,
memory, ...) plus a heavily rounded `distinctUsers` count. It has **no** installs,
uninstalls, ratings, store-listing or retention data — and Google does not offer a
REST endpoint for them. The only official programmatic source is the monthly CSV
dump Google publishes to a private Cloud Storage bucket:

    gs://pubsite_prod_rev_<DEVELOPER_BUCKET_ID>/stats/installs/
    gs://pubsite_prod_rev_<DEVELOPER_BUCKET_ID>/stats/ratings/
    gs://pubsite_prod_rev_<DEVELOPER_BUCKET_ID>/stats/store_performance/
    gs://pubsite_prod_rev_<DEVELOPER_BUCKET_ID>/reviews/          (not used here)

One-time setup (2 minutes)
--------------------------
1. Play Console -> Download reports -> Statistics -> "Copy Cloud Storage URI".
   The URI looks like gs://pubsite_prod_rev_1234567890123456789.
   NOTE: that number is the *developer bucket id*, which is usually NOT the same
   as PLAY_DEVELOPER_ACCOUNT_ID used by the reporting API. Always copy it from
   the Play Console instead of deriving it.
2. Grant read access to your service account on that bucket:
   Cloud Storage -> bucket -> Permissions -> Add principal ->
   the service account email (…@….iam.gserviceaccount.com) -> role
   "Cloud Storage > Storage Legacy Bucket Reader".
3. Put the bucket name in .env:
       PLAY_CONSOLE_BUCKET=pubsite_prod_rev_1234567890123456789

No Cloud Storage access? Download the CSVs by hand and use --local-dir.

Usage
-----
  python3 fetch_play_console.py --days 42
  python3 fetch_play_console.py --days 42 --local-dir ~/Downloads/play_reports
  python3 fetch_play_console.py --days 42 --bucket pubsite_prod_rev_1234567890123456789

What you get, and what you don't
--------------------------------
* `installs_<pkg>_YYYYMM_overview.csv` gives daily installs, uninstalls, upgrades,
  install/update/uninstall events **and `Active Device Installs`** — the installed
  base. Combined with the vitals active-user count this yields the most useful
  engagement/retention proxy available without the Play Console UI:
  DAU / installed base.
* `ratings_<pkg>_YYYYMM_overview.csv` gives the cumulative average rating (the daily
  column is 0.0 on days with no new rating, which means "no data", not "rated 0").
* `store_performance_<pkg>_YYYYMM_traffic_source.csv` (or `_country`) gives store
  listing visitors/acquirers. These files are split by dimension, so rows are summed
  per day and the conversion rate is recomputed.
* True 1/7/28-day retention cohorts are NOT in the exports (Play Console UI only).
"""

import os
import re
import csv
import io
import json
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, date

from dotenv import load_dotenv

load_dotenv()

STORAGE_SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"

# Files we read, per report family. `suffixes` is a preference order: the first
# one present for a month wins. `sum_rows` means the file is partitioned by a
# dimension (traffic source / country), so rows must be aggregated per day.
CATEGORIES = {
    "installs": {"suffixes": ("_overview",), "sum_rows": False},
    "ratings": {"suffixes": ("_overview",), "sum_rows": False},
    "store_performance": {"suffixes": ("_traffic_source", "_country", "_overview"), "sum_rows": True},
}

# Column alias -> canonical field. Play changes headers over time (and between
# report generations), so we normalise instead of hard-coding one layout.
COLUMN_ALIASES = {
    "date": "date",
    "packagename": "package",
    "package": "package",
    # installs
    "dailydeviceinstalls": "installs",
    "dailyuserinstalls": "user_installs",
    "dailyinstallationevents": "install_events",
    "dailydeviceuninstalls": "device_uninstalls",
    "dailyuseruninstalls": "user_uninstalls",
    "dailyuninstallationevents": "uninstall_events",
    "dailydeviceupgrades": "upgrades",
    "dailyupdateevents": "update_events",
    "totaluserinstalls": "total_user_installs",
    "currentuserinstalls": "current_user_installs",
    "currentdeviceinstalls": "current_device_installs",
    "activedeviceinstalls": "installed_base",
    "activeuserinstalls": "installed_base",
    # ratings
    "dailyaveragerating": "average_rating",
    "totalaveragerating": "total_average_rating",
    # store performance (both generations spell it differently)
    "storelistingvisitors": "store_listing_visitors",
    "storelistingacquirers": "store_listing_acquirers",
    "storelistingacquisitions": "store_listing_acquirers",
    "storelistingconversionrate": "store_listing_conversion_rate",
}
# Fields that add up when a file is partitioned by dimension.
ADDITIVE_FIELDS = {
    "installs", "user_installs", "install_events", "device_uninstalls", "user_uninstalls",
    "uninstall_events", "upgrades", "update_events",
    "store_listing_visitors", "store_listing_acquirers",
}
# Rates that must be recomputed after aggregation, never summed.
RECOMPUTED_RATES = {"store_listing_conversion_rate"}


# ---------------------------------------------------------------------------
# CSV plumbing
# ---------------------------------------------------------------------------
def decode_csv_bytes(raw):
    """Play exports are UTF-16 with a BOM (and occasionally UTF-8)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def normalize_header(raw):
    key = re.sub(r"[^a-z0-9]", "", (raw or "").strip().lower())
    return COLUMN_ALIASES.get(key)


def normalize_date(raw):
    raw = (raw or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _to_number(raw):
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if text in ("", "-", "nan", "None", "NaN"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_csv(raw, package_filter=None):
    """Yield (date, package, {canonical_field: value}) from one export file.

    Zero ratings mean "no rating that day" in the ratings report, so they are
    dropped for rating fields instead of being reported as a 0-star average.
    """
    text = decode_csv_bytes(raw)
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        return
    canonical = [normalize_header(h) for h in header]
    if "date" not in canonical:
        return
    date_idx = canonical.index("date")
    pkg_key = "package" if "package" in canonical else None
    pkg_idx = canonical.index(pkg_key) if pkg_key else None
    for row in reader:
        if not row or len(row) <= date_idx:
            continue
        day = normalize_date(row[date_idx])
        if not day:
            continue
        pkg = row[pkg_idx].strip() if pkg_idx is not None and len(row) > pkg_idx else None
        if package_filter and pkg and pkg != package_filter:
            continue
        values = {}
        for idx, field in enumerate(canonical):
            if not field or field in ("date", "package") or idx >= len(row):
                continue
            number = _to_number(row[idx])
            if number is None:
                continue
            if field == "average_rating" and number == 0:
                continue  # "no rating that day"
            values[field] = number
        if values:
            yield day, pkg, values


def merge_daily(target, day, values, sum_rows):
    """Merge one CSV row into {date: {field: value}}."""
    bucket = target.setdefault(day.isoformat(), {})
    for field, number in values.items():
        if field in RECOMPUTED_RATES:
            continue
        if sum_rows and field in ADDITIVE_FIELDS:
            bucket[field] = (bucket.get(field) or 0) + number
        elif field in ADDITIVE_FIELDS and field not in bucket:
            bucket[field] = number
        else:
            # Stock values (installed base, cumulative rating) and single-row
            # files: keep the latest / largest, never the sum.
            bucket[field] = max(bucket.get(field) or 0, number) if field in (
                "installed_base", "current_device_installs", "current_user_installs",
                "total_user_installs") else number


# ---------------------------------------------------------------------------
# Source selection
# ---------------------------------------------------------------------------
def months_between(start, end):
    months, cursor = set(), date(start.year, start.month, 1)
    while cursor <= end:
        months.add(f"{cursor.year:04d}{cursor.month:02d}")
        cursor = date(cursor.year + (cursor.month // 12), (cursor.month % 12) + 1, 1)
    return months


def blob_matches(name, category, packages, months):
    """True if this blob is the file we want for `category`."""
    base = os.path.basename(name)
    if not base.lower().endswith(".csv"):
        return False
    if not any(f"_{pkg}_" in base for pkg in packages):
        return False
    if not any(month in base for month in months):
        return False
    suffix = base.rsplit(".csv", 1)[0]
    return any(suffix.endswith(s) for s in CATEGORIES[category]["suffixes"])


def pick_best_blobs(names, category, packages, months):
    """One file per (package, month) using the category's suffix preference."""
    chosen = {}
    suffixes = CATEGORIES[category]["suffixes"]
    for name in names:
        base = os.path.basename(name)
        if not base.lower().endswith(".csv"):
            continue
        stem = base.rsplit(".csv", 1)[0]
        pkg = next((p for p in packages if f"_{p}_" in base), None)
        month = next((m for m in months if m in base), None)
        if not pkg or not month:
            continue
        rank = next((i for i, s in enumerate(suffixes) if stem.endswith(s)), None)
        if rank is None:
            continue
        key = (pkg, month)
        if key not in chosen or rank < chosen[key][0]:
            chosen[key] = (rank, name)
    return [name for _rank, name in chosen.values()]


def list_bucket_files(bucket_name, packages, months):
    """Return [(blob_path, category)] for everything we need."""
    from google.cloud import storage
    from google.oauth2 import service_account

    credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not credentials_path or not os.path.exists(credentials_path):
        raise FileNotFoundError(
            f"Service account file not found at {credentials_path!r}. "
            "Set GOOGLE_APPLICATION_CREDENTIALS in .env."
        )
    credentials = service_account.Credentials.from_service_account_file(
        credentials_path, scopes=[STORAGE_SCOPE]
    )
    client = storage.Client(credentials=credentials, project=credentials.project_id)
    bucket = client.bucket(bucket_name)

    selected = []
    for category in CATEGORIES:
        names = []
        for blob in client.list_blobs(bucket, prefix=f"stats/{category}/"):
            if blob_matches(blob.name, category, packages, months):
                names.append(blob.name)
        for name in pick_best_blobs(names, category, packages, months):
            selected.append((name, category))
    return client, bucket, selected


def collect(client_or_none, bucket, files, start, end, packages):
    """Read the chosen files and build {pkg: {date: {field: value}}}."""
    data = defaultdict(lambda: defaultdict(dict))
    files_by_pkg = defaultdict(list)
    for name, category in sorted(files):
        raw = (bucket.blob(name).download_as_bytes() if bucket is not None
               else open(name, "rb").read())
        sum_rows = CATEGORIES[category]["sum_rows"]
        seen_pkg = False
        for day, pkg, values in parse_csv(raw):
            if not (start <= day <= end):
                continue
            if not pkg:
                pkg = next((p for p in packages if f"_{p}_" in os.path.basename(name)), None)
            if not pkg:
                continue
            seen_pkg = True
            merge_daily(data[pkg], day, values, sum_rows)
            if name not in files_by_pkg[pkg]:
                files_by_pkg[pkg].append(name)
        if not seen_pkg:
            print(f"    (no rows in window: {os.path.basename(name)})")
    # Recompute the rates we deliberately skipped while summing.
    for pkg, days in data.items():
        for day, values in days.items():
            visitors = values.get("store_listing_visitors")
            acquirers = values.get("store_listing_acquirers")
            if visitors:
                values["store_listing_conversion_rate"] = round((acquirers or 0) / visitors, 4)
    return data, files_by_pkg


def collect_from_local_dir(path, start, end, packages, months):
    files = []
    for root, _dirs, names in os.walk(os.path.expanduser(path)):
        for fname in names:
            full = os.path.join(root, fname)
            for category in CATEGORIES:
                if blob_matches(full, category, packages, months):
                    files.append((full, category))
                    break
    by_category = defaultdict(list)
    for name, category in files:
        by_category[category].append(name)
    chosen = []
    for category, names in by_category.items():
        chosen.extend((n, category) for n in pick_best_blobs(names, category, packages, months))
    return collect(None, None, chosen, start, end, packages)


def main():
    parser = argparse.ArgumentParser(
        description="Fetch Play Console engagement data (installs, installed base, ratings, store)."
    )
    parser.add_argument("--packages", type=str, help="Comma separated package names (default: PACKAGE_NAMES)")
    parser.add_argument("--days", type=int, default=42, help="Days to keep (default 42)")
    parser.add_argument("--bucket", type=str, default=os.getenv("PLAY_CONSOLE_BUCKET"),
                        help="Play Console bucket, e.g. pubsite_prod_rev_1234567890123456789 "
                             "(default: PLAY_CONSOLE_BUCKET env)")
    parser.add_argument("--local-dir", type=str, default=None,
                        help="Read already-downloaded CSV exports from this folder instead of Cloud Storage")
    parser.add_argument("--output", type=str, default=None, help="Output JSON path")
    args = parser.parse_args()

    packages = []
    if args.packages:
        packages = [p.strip() for p in args.packages.split(",") if p.strip()]
    elif os.getenv("PACKAGE_NAMES"):
        packages = [p.strip() for p in os.getenv("PACKAGE_NAMES").split(",") if p.strip()]
    if not packages:
        raise ValueError("No package names. Use --packages or set PACKAGE_NAMES in .env")

    end = datetime.utcnow().date() - timedelta(days=1)
    start = end - timedelta(days=args.days - 1)
    months = months_between(start, end)

    if args.local_dir:
        print(f"Reading local Play Console exports from {args.local_dir}...")
        data, files_by_pkg = collect_from_local_dir(args.local_dir, start, end, packages, months)
    else:
        bucket_name = args.bucket
        if not bucket_name:
            print(
                "No Play Console bucket configured.\n"
                "  Play Console -> Download reports -> Statistics -> 'Copy Cloud Storage URI', then\n"
                "  put PLAY_CONSOLE_BUCKET=pubsite_prod_rev_<id> in .env (the id is the developer\n"
                "  bucket id, usually different from PLAY_DEVELOPER_ACCOUNT_ID), or\n"
                "  download the CSVs and run: python3 fetch_play_console.py --local-dir /path/to/csvs\n"
                "Without this, reports cannot show install/uninstall/rating/store trends."
            )
            return
        print(f"Reading gs://{bucket_name}/stats/ for {len(packages)} app(s), months {sorted(months)}...")
        _client, bucket, files = list_bucket_files(bucket_name, packages, months)
        if not files:
            print(
                "No matching CSV exports found. Check that\n"
                "  * the bucket name is the one from the Play Console (pubsite_prod_rev_...),\n"
                "  * the service account has 'Storage Legacy Bucket Reader' on it,\n"
                f"  * exports exist for months {sorted(months)}."
            )
            return
        print(f"Found {len(files)} CSV file(s).")
        data, files_by_pkg = collect(None, bucket, files, start, end, packages)

    if not data:
        print("No rows in the requested window; exports lag a few days after month end.")
        return

    out = {
        "source": "play_console",
        "period": {"start": start.isoformat(), "end": end.isoformat()},
        "apps": {},
    }
    for pkg in packages:
        daily = data.get(pkg) or {}
        if not daily:
            print(f"  {pkg}: no rows (no exports for this package?)")
            continue
        days = sorted(daily)
        fields = sorted({k for values in daily.values() for k in values})
        out["apps"][pkg] = {
            "daily": daily,
            "fields": fields,
            "files": [os.path.basename(f) for f in files_by_pkg.get(pkg, [])],
            "days_found": len(days),
            "first_day": days[0],
            "last_day": days[-1],
        }
        installs = sum(daily[d].get("installs") or 0 for d in days)
        base = daily[days[-1]].get("installed_base")
        print(f"  {pkg}: {len(days)} day(s) {days[0]}..{days[-1]}; "
              f"installs={installs:,.0f}; installed base={base if base else 'n/a'}")
    if not out["apps"]:
        print("Nothing to save.")
        return

    os.makedirs("data", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = args.output or os.path.join("data", f"engagement_{timestamp}.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"Data saved to {path}")
    print("Next: python3 generate_report.py --file data/vitals_<latest>.json "
          "(engagement data is auto-detected by package + period)")


if __name__ == "__main__":
    main()

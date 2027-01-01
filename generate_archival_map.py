#!/usr/bin/env python3
"""
Generate the static archival visitor-map HTML.

    python generate_archival_map.py                     # local JSON dump
    python generate_archival_map.py --live               # query live DB first

Reads a local JSON dump of visitor records (exported from the Neon Postgres DB)
and produces a self-contained HTML file at assets/cached-visitor-map.html.

Expected JSON format:
    [{ "latitude": 41.88, "longitude": -87.63,
       "city": "Chicago", "country": "United States",
       "timestamp": "2024-01-15T10:30:00Z" }, …]

The output file is committed to the repo and served by GitHub Pages as a static asset.
"""

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

# Ensure numpy / scipy / global-land-mask are available before importing
try:
    from map_render import generate_globe_map, _get_land_skeleton
except ImportError as e:
    print(f"Error: {e}")
    print("Make sure the required dependencies are installed:")
    print("  pip install numpy scipy global-land-mask")
    sys.exit(1)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ASSETS_DIR = os.path.join(REPO_ROOT, "assets")
DEFAULT_INPUT = os.path.join(os.path.dirname(__file__), "visitors_export.json")
ARCHIVAL_OUT = os.path.join(ASSETS_DIR, "cached-visitor-map.html")


def load_records(path):
    """Load visitor records from a local JSON dump file."""
    if not os.path.exists(path):
        print(f"Error: input file not found: {path}")
        sys.exit(1)

    with open(path) as f:
        raw = json.load(f)

    if not isinstance(raw, list):
        print("Error: expected a JSON array at the top level")
        sys.exit(1)

    records = []
    for item in raw:
        lat = item.get("latitude")
        lon = item.get("longitude")
        city = item.get("city", "Unknown City")
        country = item.get("country", "")
        ts = item.get("timestamp", "")
        if lat is not None and lon is not None:
            records.append((lat, lon, city, country, ts))

    print(f"Loaded {len(records)} visitor records from {path}")
    return records


def fetch_quarantine_counts(cursor):
    """Return per-reason quarantine totals: (reason, log rows, hit count)."""
    cursor.execute(
        """
        SELECT reason, COUNT(*), COALESCE(SUM(hit_count), 0)
        FROM quarantined_visits
        GROUP BY reason
        ORDER BY COALESCE(SUM(hit_count), 0) DESC, reason
        """
    )
    return cursor.fetchall()


def print_quarantine_counts(counts):
    """Print how many blocked visits were excluded from the archival map."""
    if not counts:
        print("Quarantined visits excluded from this map: 0")
        return

    total_hits = sum(hit_count for _, _, hit_count in counts)
    total_log_rows = sum(log_rows for _, log_rows, _ in counts)
    print(
        f"Quarantined visits excluded from this map: {total_hits} blocked visits "
        f"across {total_log_rows} aggregated rows"
    )
    for reason, log_rows, hit_count in counts:
        print(f"  {reason}: {hit_count} blocked visits ({log_rows} aggregated rows)")


def print_country_visits(records, now=None):
    """Print visits by country for the last and current UTC month.

    Bars use the same `#` (last month) / `*` (this month) layout as the
    citation histogram in citation_map/query.py.
    """
    now = now or datetime.now(timezone.utc)
    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month = (this_month - timedelta(days=1)).replace(day=1)

    this_label = this_month.strftime("%Y-%m")
    last_label = last_month.strftime("%Y-%m")

    counts = {}
    for _lat, _lon, _city, country, ts in records:
        month = ts.strftime("%Y-%m") if isinstance(ts, datetime) else str(ts)[:7]
        if month not in (last_label, this_label):
            continue
        name = (country or "Unknown").strip()
        last, this = counts.get(name, (0, 0))
        if month == this_label:
            this += 1
        else:
            last += 1
        counts[name] = (last, this)

    rows = sorted(
        ((name, last + this, this) for name, (last, this) in counts.items()),
        key=lambda row: (-row[1], -row[2], row[0]),
    )

    print(f"\nVisits by country, last two months "
          f"(# = {last_label}, * = {this_label}):")
    if not rows:
        print("  (none)")
        return

    term_width = shutil.get_terminal_size((100, 24)).columns
    prefix_len = len("  ") + 4 + len(" | ")
    total = sum(row[1] for row in rows)
    this_total = sum(row[2] for row in rows)
    last_total = total - this_total
    max_total = max(row[1] for row in rows)
    bar_width = max(10, min(40, term_width // 4))
    # An integer number of marks per visit keeps markers / count an integer.
    marks_per_visit = max(1, bar_width // max_total)
    bar_width = max(bar_width, max_total * marks_per_visit)
    label_max = max(20, term_width - prefix_len - bar_width - 1)
    for country, count, this_count in rows:
        last_count = count - this_count
        bar = ('#' * (last_count * marks_per_visit)
               + '*' * (this_count * marks_per_visit)).ljust(bar_width)
        label = country
        if len(label) > label_max:
            label = label[:label_max - 3] + '...'
        print(f"  {count:4d} | {bar} {label}")

    print(f"  Total: {total} visit(s) across {len(rows)} countries "
          f"({last_total} in {last_label}, {this_total} in {this_label}).")


def fetch_live_records(show_quarantine=False):
    """Query the Neon Postgres DB directly and return (records, path_to_dump)."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        print("Error: python-dotenv is required for --live mode.")
        print("  pip install python-dotenv")
        sys.exit(1)

    try:
        from database import get_db_connection
    except ImportError:
        print("Error: database.py not found in the same directory.")
        sys.exit(1)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT latitude, longitude, city, country, timestamp "
            "FROM visitors ORDER BY timestamp DESC, id DESC"
        )
        rows = cursor.fetchall()
        quarantine_counts = (
            fetch_quarantine_counts(cursor) if show_quarantine else None
        )
    finally:
        conn.close()

    print(f"Fetched {len(rows)} records from the database.")
    if show_quarantine:
        print_quarantine_counts(quarantine_counts)

    # Also dump to JSON for offline use
    dump = []
    for lat, lon, city, country, ts in rows:
        dump.append({
            "latitude": lat,
            "longitude": lon,
            "city": city,
            "country": country,
            "timestamp": str(ts) if ts is not None else "",
        })

    dump_path = DEFAULT_INPUT
    with open(dump_path, "w") as f:
        json.dump(dump, f, indent=2)
    print(f"Dumped {len(dump)} records to {dump_path}")

    return rows, dump_path


def main():
    parser = argparse.ArgumentParser(description="Generate static archival visitor-map HTML")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Query the live Neon Postgres DB instead of a local JSON file",
    )
    parser.add_argument(
        "--show-quarantine",
        action="store_true",
        help="With --live, print quarantined-visit counts by reason",
    )
    parser.add_argument(
        "--input",
        default=DEFAULT_INPUT,
        help=f"Path to the JSON dump (default: {DEFAULT_INPUT})",
    )
    parser.add_argument(
        "--output",
        default=ARCHIVAL_OUT,
        help=f"Output path (default: {ARCHIVAL_OUT})",
    )
    args = parser.parse_args()

    # Pre-warm the land-skeleton cache so the first render is fast
    print("Pre-loading land skeleton …")
    _get_land_skeleton()

    if args.live:
        records, _ = fetch_live_records(show_quarantine=args.show_quarantine)
        label = "archival (live)"
    else:
        records = load_records(args.input)
        label = "archival"

    print_country_visits(records)

    html = generate_globe_map(records, show_current=False)

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        f.write(html)

    print(f"Saved {label} map to {args.output}")


if __name__ == "__main__":
    main()

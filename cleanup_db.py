import os
import time
import json
import httpx
import argparse
import ipaddress
from collections import Counter
from dotenv import load_dotenv

import database
from database import (
    execute as db_execute,
    executemany as db_executemany,
    get_db_connection,
    record_quarantined_visit,
)
from services import get_network_block_reason

# Load environment variables from .env if present
load_dotenv()


def truncate_database():
    print("🚨 WARNING: Completely clearing the visitors database...")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('TRUNCATE TABLE visitors RESTART IDENTITY;')
        conn.commit()
        print("✅ Database cleared successfully!")
    except Exception as e:
        print(f"❌ Error clearing database: {e}")
    finally:
        conn.close()


def _lookup_networks_batch(client, ip_addresses):
    """Look up several addresses in one ip-api batch request."""
    fields = "query,status,country,isp,org,as,hosting,proxy,mobile"
    response = client.post(
        "http://ip-api.com/batch",
        params={"fields": fields},
        json=[{"query": ip_address} for ip_address in ip_addresses],
        timeout=240,
    )
    response.raise_for_status()
    results = response.json()
    if not isinstance(results, list) or len(results) != len(ip_addresses):
        raise ValueError("ip-api batch returned an unexpected response")

    reasons = {}
    for ip_address, geo_data in zip(ip_addresses, results):
        if geo_data.get("status") != "success":
            reasons[ip_address] = None
            continue
        reasons[ip_address] = get_network_block_reason(geo_data)
    return reasons


def clean_bots(apply=False, backup_path=None):
    """Move legacy visits with explicit hosting/proxy evidence to quarantine.

    Fingerprint clusters are a review signal, not proof: inspect the
    ``visitor_review_queue`` table instead of deleting automatically.
    """
    print("Starting database bot audit...")
    database.init_db()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, ip_address, latitude, longitude, city, country, timestamp,
                   user_agent, referrer, webdriver, screen_width, screen_height,
                   language, page_url, fingerprint_hash
            FROM visitors
        """)
        records = cursor.fetchall()
        if not records:
            print("No records found in the database.")
            return

        reasons_by_ip = {}
        lookup_failures = 0
        candidate_ips = list(dict.fromkeys(row[1] for row in records))
        with httpx.Client(timeout=20) as client:
            for start in range(0, len(candidate_ips), 10):
                chunk = candidate_ips[start:start + 10]
                try:
                    reasons_by_ip.update(_lookup_networks_batch(client, chunk))
                except Exception as exc:
                    lookup_failures += len(chunk)
                    print(f"Batch lookup failed for {len(chunk)} IPs (left untouched): {exc}")
                time.sleep(4)

        network_ids = {
            row[0] for row in records
            if reasons_by_ip.get(row[1]) is not None
        }
        ids_to_delete = network_ids
        reason_counts = Counter(
            reasons_by_ip[row[1]] for row in records if row[0] in network_ids
        )
        print(f"Rows selected by network rules: {len(network_ids)} {dict(reason_counts)}")
        print(f"Network lookup failures (left untouched): {lookup_failures}")
        print(f"Total rows that would be removed: {len(ids_to_delete)} / {len(records)}")

        if not apply:
            print("Dry run only. Re-run with --apply to remove these rows.")
            return
        if not ids_to_delete:
            print("Nothing to remove.")
            return

        if backup_path:
            cursor.execute("SELECT * FROM visitors")
            columns = [description[0] for description in cursor.description]
            rows = cursor.fetchall()
            with open(backup_path, "w", encoding="utf-8") as handle:
                json.dump(
                    [dict(zip(columns, [str(value) for value in row])) for row in rows],
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
            print(f"Wrote full pre-cleanup backup to {backup_path}")

        for row in records:
            if row[0] not in network_ids:
                continue
            record_quarantined_visit(
                cursor,
                ip_address=row[1],
                reason=reasons_by_ip[row[1]],
                seen_at=row[6],
                city=row[4],
                country=row[5],
                latitude=row[2],
                longitude=row[3],
                user_agent=row[7],
                referrer=row[8],
                webdriver=row[9],
                screen_width=row[10],
                screen_height=row[11],
                language=row[12],
                page_url=row[13],
                fingerprint_hash=row[14],
                evidence=json.dumps({"rule": reasons_by_ip[row[1]]}),
            )
        db_executemany(cursor, "DELETE FROM visitors WHERE id = %s", [(i,) for i in ids_to_delete])
        conn.commit()
        print(f"Moved {len(ids_to_delete)} rows from visitors to quarantined_visits.")

    except Exception as e:
        print(f"Error during cleanup: {e}")
        conn.rollback()
        raise
    finally:
        conn.close()


def purge_ip_network(cidr):
    network = ipaddress.ip_network(cidr, strict=False)
    print(f"Purging visitor records in {network}...")

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, ip_address FROM visitors")
        records = cursor.fetchall()

        ids_to_delete = []
        for row_id, ip_address in records:
            try:
                parsed_ip = ipaddress.ip_address(ip_address)
            except ValueError:
                continue

            if parsed_ip in network:
                ids_to_delete.append(row_id)

        if not ids_to_delete:
            print(f"No records found in {network}.")
            return 0

        db_executemany(cursor, "DELETE FROM visitors WHERE id = %s", [(i,) for i in ids_to_delete])
        conn.commit()
        print(f"Deleted {len(ids_to_delete)} records from {network}.")
        return len(ids_to_delete)
    except Exception as e:
        conn.rollback()
        print(f"Error purging {network}: {e}")
        raise
    finally:
        conn.close()


def purge_ip_address(ip_address):
    print(f"Purging visitor records for {ip_address}...")

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        db_execute(cursor, "DELETE FROM visitors WHERE ip_address = %s", (ip_address,))
        deleted_count = cursor.rowcount
        conn.commit()
        print(f"Deleted {deleted_count} records for {ip_address}.")
        return deleted_count
    except Exception as e:
        conn.rollback()
        print(f"Error purging {ip_address}: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Visitor Map Database Cleanup Utility")
    parser.add_argument("--apply", action="store_true", help="Actually delete the rows identified by the audit")
    parser.add_argument("--backup", help="Write a full pre-cleanup JSON backup to this path with --apply")
    parser.add_argument("--all", action="store_true", help="Completely wipe the database (TRUNCATE TABLE)")
    parser.add_argument("--ip", help="Delete visitor records for one exact IP address")
    parser.add_argument("--cidr", help="Delete visitor records in an IP network, e.g. 205.169.39.0/24")
    args = parser.parse_args()

    if args.cidr:
        purge_ip_network(args.cidr)
    elif args.ip:
        purge_ip_address(args.ip)
    elif args.all:
        # Require confirmation before wiping the production database
        confirm = input("Are you sure you want to completely wipe all visitor data? (y/N): ")
        if confirm.lower() == 'y':
            truncate_database()
        else:
            print("Aborted.")
    else:
        clean_bots(apply=args.apply, backup_path=args.backup)

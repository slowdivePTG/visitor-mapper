import datetime
import json
import psycopg2
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from database import (
    execute as db_execute,
    get_db_connection,
    latest_quarantine_metadata,
    record_quarantined_visit,
)
from services import (
    FINGERPRINT_BLOCK_DAYS,
    FINGERPRINT_WINDOW_DAYS,
    fetch_geolocation,
    fingerprint_is_rotating,
    fingerprint_rotation_counts,
    get_client_ip,
    get_network_block_reason,
    is_bot_ua,
    is_bot_webdriver,
    is_filtered_ip,
    is_local_origin,
    is_visitor_allowlisted,
    make_visit_fingerprint,
)
from map_render import generate_globe_map

router = APIRouter()

BLOCKED_MESSAGE = "Bot or data center IP ignored"


def _as_utc(value):
    """Normalize timestamps returned as datetimes or SQLite text to UTC."""
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _blocked_response():
    return JSONResponse({"status": "ignored", "message": BLOCKED_MESSAGE})


def _block_is_active(expires_at, now):
    expires_at = _as_utc(expires_at)
    return expires_at is not None and expires_at > now


# 3. The Tracking Endpoint
@router.get("/api/track")
async def track_visitor(request: Request):
    # A local preview is never a visitor: the browser calls us over the public
    # internet, so the client address is the developer's public IP.
    if is_local_origin(request):
        return JSONResponse({"status": "ignored", "message": "Local preview origin ignored"})

    ip_address = get_client_ip(request)
    
    # Avoid tracking local dev IPs
    if ip_address in ("127.0.0.1", "::1", "localhost", "testclient"):
        return JSONResponse({"status": "ignored", "message": "Local IP ignored"})

    if is_filtered_ip(ip_address):
        return JSONResponse({"status": "ignored", "message": "Filtered IP range"})

    # Check client-side webdriver signal (cheap, no network call)
    webdriver_val = request.query_params.get("wd")
    if is_bot_webdriver(webdriver_val):
        return JSONResponse({"status": "ignored", "message": "Bot webdriver signal detected"})

    try:
        # Check User-Agent first (cheap, no network call)
        user_agent = request.headers.get("user-agent", "")
        if is_bot_ua(user_agent):
            return JSONResponse({"status": "ignored", "message": "Bot User-Agent ignored"})

        page_url = request.query_params.get("path", "")
        language = request.query_params.get("lang", "")
        referrer = request.headers.get("referer", "") or request.query_params.get("ref", "")
        webdriver_flag = (
            True if webdriver_val == "1" else (False if webdriver_val == "0" else None)
        )
        try:
            screen_width = int(request.query_params.get("sw"))
        except (TypeError, ValueError):
            screen_width = None
        try:
            screen_height = int(request.query_params.get("sh"))
        except (TypeError, ValueError):
            screen_height = None

        fingerprint_hash = make_visit_fingerprint(
            user_agent, screen_width, screen_height, language, page_url
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        block_expires = now + datetime.timedelta(days=FINGERPRINT_BLOCK_DAYS)

        # A quarantined browser identity is rejected before spending an
        # ip-api request on yet another proxy exit.
        if fingerprint_hash:
            conn = get_db_connection()
            try:
                cursor = conn.cursor()
                db_execute(
                    cursor,
                    "SELECT expires_at FROM blocked_fingerprints WHERE fingerprint_hash = %s",
                    (fingerprint_hash,),
                )
                row = cursor.fetchone()
                if row and _block_is_active(row[0], now):
                    metadata = latest_quarantine_metadata(cursor, fingerprint_hash)
                    record_quarantined_visit(
                        cursor,
                        ip_address=ip_address,
                        reason="fingerprint_rotation",
                        seen_at=now,
                        city=metadata.get("city"),
                        country=metadata.get("country"),
                        latitude=metadata.get("latitude"),
                        longitude=metadata.get("longitude"),
                        isp=metadata.get("isp"),
                        org=metadata.get("org"),
                        asn=metadata.get("asn"),
                        hosting=metadata.get("hosting"),
                        proxy=metadata.get("proxy"),
                        user_agent=user_agent,
                        referrer=referrer or None,
                        webdriver=webdriver_flag,
                        screen_width=screen_width,
                        screen_height=screen_height,
                        language=language or None,
                        page_url=page_url or None,
                        fingerprint_hash=fingerprint_hash,
                        evidence=json.dumps({"rule": "blocked_fingerprints"}),
                    )
                    db_execute(
                        cursor,
                        """
                        UPDATE blocked_fingerprints
                        SET last_seen_at = %s, expires_at = %s
                        WHERE fingerprint_hash = %s
                        """,
                        (now, block_expires, fingerprint_hash),
                    )
                    conn.commit()
                    return _blocked_response()
            finally:
                conn.close()

        # Fetch geolocation data using the service function
        geo_data = await fetch_geolocation(ip_address)

        # Only store if the API successfully found the location
        if geo_data.get("status") == "success":
            network_reason = get_network_block_reason(geo_data)
            # An explicit visitor allowlist may opt out of only this network
            # check (for example, the owner's own VPN).
            if network_reason is not None and not is_visitor_allowlisted(ip_address):
                conn = get_db_connection()
                try:
                    cursor = conn.cursor()
                    record_quarantined_visit(
                        cursor,
                        ip_address=ip_address,
                        reason=network_reason,
                        seen_at=now,
                        city=geo_data.get("city"),
                        country=geo_data.get("country"),
                        latitude=geo_data.get("lat"),
                        longitude=geo_data.get("lon"),
                        isp=geo_data.get("isp"),
                        org=geo_data.get("org"),
                        asn=geo_data.get("as"),
                        hosting=geo_data.get("hosting"),
                        proxy=geo_data.get("proxy"),
                        user_agent=user_agent,
                        referrer=referrer or None,
                        webdriver=webdriver_flag,
                        screen_width=screen_width,
                        screen_height=screen_height,
                        language=language or None,
                        page_url=page_url or None,
                        fingerprint_hash=fingerprint_hash,
                        evidence=json.dumps(
                            {
                                "hosting": geo_data.get("hosting"),
                                "proxy": geo_data.get("proxy"),
                                "mobile": geo_data.get("mobile"),
                            }
                        ),
                    )
                    conn.commit()
                finally:
                    conn.close()
                return _blocked_response()

            conn = get_db_connection()
            try:
                cursor = conn.cursor()

                # High-confidence rotating fingerprint quarantine. The window
                # and minimum distinct-network counts are intentionally raised
                # above the common-config false-positive regime.
                if fingerprint_hash:
                    cutoff = now - datetime.timedelta(days=FINGERPRINT_WINDOW_DAYS)
                    db_execute(
                        cursor,
                        """
                        SELECT ip_address, country, timestamp
                        FROM visitors
                        WHERE fingerprint_hash = %s
                        """,
                        (fingerprint_hash,),
                    )
                    observations = []
                    for observed_ip, observed_country, observed_at in cursor.fetchall():
                        observed_at = _as_utc(observed_at)
                        if observed_at and cutoff <= observed_at <= now:
                            observations.append((observed_ip, observed_country))
                    observations.append((ip_address, geo_data.get("country")))

                    if fingerprint_is_rotating(observations):
                        stats = fingerprint_rotation_counts(observations)
                        fingerprint_evidence = json.dumps(
                            {
                                "window_days": FINGERPRINT_WINDOW_DAYS,
                                "distinct_ips": stats[0],
                                "countries": stats[1],
                                "prefixes": stats[2],
                            }
                        )
                        record_quarantined_visit(
                            cursor,
                            ip_address=ip_address,
                            reason="fingerprint_rotation",
                            seen_at=now,
                            city=geo_data.get("city"),
                            country=geo_data.get("country"),
                            latitude=geo_data.get("lat"),
                            longitude=geo_data.get("lon"),
                            isp=geo_data.get("isp"),
                            org=geo_data.get("org"),
                            asn=geo_data.get("as"),
                            hosting=geo_data.get("hosting"),
                            proxy=geo_data.get("proxy"),
                            user_agent=user_agent,
                            referrer=referrer or None,
                            webdriver=webdriver_flag,
                            screen_width=screen_width,
                            screen_height=screen_height,
                            language=language or None,
                            page_url=page_url or None,
                            fingerprint_hash=fingerprint_hash,
                            evidence=fingerprint_evidence,
                        )
                        db_execute(
                            cursor,
                            """
                            SELECT ip_address, latitude, longitude, city, country,
                                   timestamp, user_agent, referrer, webdriver,
                                   screen_width, screen_height, language,
                                   page_url, fingerprint_hash
                            FROM visitors
                            WHERE fingerprint_hash = %s
                            """,
                            (fingerprint_hash,),
                        )
                        for old_row in cursor.fetchall():
                            record_quarantined_visit(
                                cursor,
                                ip_address=old_row[0],
                                reason="fingerprint_rotation",
                                seen_at=old_row[5],
                                city=old_row[3],
                                country=old_row[4],
                                latitude=old_row[1],
                                longitude=old_row[2],
                                user_agent=old_row[6],
                                referrer=old_row[7],
                                webdriver=old_row[8],
                                screen_width=old_row[9],
                                screen_height=old_row[10],
                                language=old_row[11],
                                page_url=old_row[12],
                                fingerprint_hash=old_row[13],
                                evidence=fingerprint_evidence,
                            )
                        db_execute(
                            cursor,
                            """
                            INSERT INTO blocked_fingerprints
                                (fingerprint_hash, reason, first_blocked_at,
                                 last_seen_at, expires_at)
                            VALUES (%s, %s, %s, %s, %s)
                            ON CONFLICT (fingerprint_hash) DO UPDATE SET
                                reason = EXCLUDED.reason,
                                last_seen_at = EXCLUDED.last_seen_at,
                                expires_at = EXCLUDED.expires_at
                            """,
                            (
                                fingerprint_hash,
                                "fingerprint_rotation",
                                now,
                                now,
                                block_expires,
                            ),
                        )
                        db_execute(
                            cursor,
                            "DELETE FROM visitors WHERE fingerprint_hash = %s",
                            (fingerprint_hash,),
                        )
                        conn.commit()
                        return _blocked_response()

                # Check if this IP was already tracked in the last 6 hours
                db_execute(cursor, """
                    SELECT id FROM visitors 
                    WHERE ip_address = %s 
                    AND timestamp > NOW() - INTERVAL '6 hours'
                    LIMIT 1
                """, (ip_address,))
                
                if cursor.fetchone():
                    return JSONResponse({"status": "ignored", "message": "IP recently tracked"})

                # If not tracked recently, insert them!
                db_execute(cursor, """
                    INSERT INTO visitors
                        (ip_address, latitude, longitude, city, country, timestamp,
                         user_agent, referrer, webdriver, screen_width, screen_height,
                         language, page_url, fingerprint_hash)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    ip_address,
                    geo_data.get("lat"),
                    geo_data.get("lon"),
                    geo_data.get("city"),
                    geo_data.get("country"),
                    datetime.datetime.now(datetime.timezone.utc),
                    user_agent or None,
                    referrer or None,
                    webdriver_flag,
                    screen_width,
                    screen_height,
                    language or None,
                    page_url or None,
                    fingerprint_hash,
                ))
                conn.commit()
            finally:
                conn.close()
            return JSONResponse({"status": "success"})
        else:
            return JSONResponse({"status": "failed", "message": "IP lookup failed"})

    except Exception as e:
        # Catch all exceptions so the endpoint never crashes the frontend
        print(f"Tracking error: {e}")
        return JSONResponse({"status": "error", "message": "An internal error occurred"})

# 4. The Map Endpoint
@router.get("/map", response_class=HTMLResponse)
async def get_map():
    # Query database for all visitors, ordered by newest first
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT latitude, longitude, city, country, timestamp FROM visitors ORDER BY timestamp DESC, id DESC")
        records = cursor.fetchall()
    finally:
        conn.close()

    # Generate Globe map HTML
    map_html = generate_globe_map(records)

    # Return the map's HTML representation directly
    return HTMLResponse(content=map_html)

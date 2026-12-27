import sqlite3
import datetime
import psycopg2
import os

from services import make_visit_fingerprint

# Register adapter for Python 3.12+ SQLite datetime handling
sqlite3.register_adapter(datetime.datetime, lambda dt: dt.isoformat())

DB_FILE = "visitors.db"

def get_db_connection():
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        return psycopg2.connect(db_url)
    return sqlite3.connect(DB_FILE)

def _is_sqlite(conn):
    return isinstance(conn, sqlite3.Connection)

def _adapt_query(query, is_sqlite):
    if not is_sqlite:
        return query
    query = query.replace("%s", "?")
    query = query.replace("NOW() - INTERVAL '6 hours'", "datetime('now', '-6 hours')")
    return query

def execute(cursor, query, params=None):
    is_sqlite = _is_sqlite(cursor.connection)
    query = _adapt_query(query, is_sqlite)
    if params is not None:
        cursor.execute(query, params)
    else:
        cursor.execute(query)

def executemany(cursor, query, params_list):
    is_sqlite = _is_sqlite(cursor.connection)
    query = _adapt_query(query, is_sqlite)
    cursor.executemany(query, params_list)

def init_db():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        is_sqlite = _is_sqlite(conn)

        if is_sqlite:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS visitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ip_address TEXT,
                    latitude REAL,
                    longitude REAL,
                    city TEXT,
                    country TEXT,
                    timestamp TIMESTAMP
                )
            """)
            cursor.execute("PRAGMA table_info(visitors)")
            existing_cols = {row[1] for row in cursor.fetchall()}
            for col_name, col_type in [
                ("user_agent", "TEXT"),
                ("referrer", "TEXT"),
                ("webdriver", "INTEGER"),
                ("screen_width", "INTEGER"),
                ("screen_height", "INTEGER"),
                ("language", "TEXT"),
                ("page_url", "TEXT"),
                ("fingerprint_hash", "TEXT"),
            ]:
                if col_name not in existing_cols:
                    cursor.execute(f"ALTER TABLE visitors ADD COLUMN {col_name} {col_type}")
        else:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS visitors (
                    id SERIAL PRIMARY KEY,
                    ip_address TEXT,
                    latitude REAL,
                    longitude REAL,
                    city TEXT,
                    country TEXT,
                    timestamp TIMESTAMP
                )
            """)
            cursor.execute("""
                ALTER TABLE visitors
                    ADD COLUMN IF NOT EXISTS user_agent TEXT,
                    ADD COLUMN IF NOT EXISTS referrer TEXT,
                    ADD COLUMN IF NOT EXISTS webdriver BOOLEAN,
                    ADD COLUMN IF NOT EXISTS screen_width INTEGER,
                    ADD COLUMN IF NOT EXISTS screen_height INTEGER,
                    ADD COLUMN IF NOT EXISTS language TEXT,
                    ADD COLUMN IF NOT EXISTS page_url TEXT,
                    ADD COLUMN IF NOT EXISTS fingerprint_hash TEXT
            """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS blocked_fingerprints (
                fingerprint_hash TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                first_blocked_at TIMESTAMP NOT NULL,
                last_seen_at TIMESTAMP NOT NULL,
                expires_at TIMESTAMP NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS visitor_review_queue (
                id INTEGER PRIMARY KEY,
                ip_address TEXT,
                latitude REAL,
                longitude REAL,
                city TEXT,
                country TEXT,
                timestamp TIMESTAMP,
                user_agent TEXT,
                referrer TEXT,
                webdriver BOOLEAN,
                screen_width INTEGER,
                screen_height INTEGER,
                language TEXT,
                page_url TEXT,
                fingerprint_hash TEXT,
                review_reason TEXT NOT NULL,
                evidence TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                queued_at TIMESTAMP NOT NULL,
                decided_at TIMESTAMP,
                decision_note TEXT
            )
        """)
        quarantine_id = "INTEGER PRIMARY KEY AUTOINCREMENT" if is_sqlite else "SERIAL PRIMARY KEY"
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS quarantined_visits (
                id {quarantine_id},
                day DATE NOT NULL,
                ip_address TEXT NOT NULL,
                reason TEXT NOT NULL,
                city TEXT,
                country TEXT,
                latitude REAL,
                longitude REAL,
                isp TEXT,
                org TEXT,
                asn TEXT,
                hosting BOOLEAN,
                proxy BOOLEAN,
                user_agent TEXT,
                referrer TEXT,
                webdriver BOOLEAN,
                screen_width INTEGER,
                screen_height INTEGER,
                language TEXT,
                page_url TEXT,
                fingerprint_hash TEXT,
                evidence TEXT,
                first_seen_at TIMESTAMP NOT NULL,
                last_seen_at TIMESTAMP NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 1,
                UNIQUE (day, ip_address, reason)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_quarantined_fingerprint
            ON quarantined_visits (fingerprint_hash)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_quarantined_day_reason
            ON quarantined_visits (day, reason)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_visitors_fingerprint_timestamp
            ON visitors (fingerprint_hash, timestamp)
        """)
        cursor.execute("""
            SELECT id, user_agent, screen_width, screen_height, language, page_url
            FROM visitors
            WHERE fingerprint_hash IS NULL
              AND user_agent IS NOT NULL
              AND screen_width IS NOT NULL
              AND screen_height IS NOT NULL
              AND language IS NOT NULL
              AND page_url IS NOT NULL
        """)
        for row_id, user_agent, width, height, language, page_url in cursor.fetchall():
            fingerprint_hash = make_visit_fingerprint(
                user_agent, width, height, language, page_url
            )
            if fingerprint_hash:
                execute(
                    cursor,
                    "UPDATE visitors SET fingerprint_hash = %s WHERE id = %s",
                    (fingerprint_hash, row_id),
                )
        conn.commit()
    finally:
        conn.close()


def _naive_utc(value):
    """Convert DB timestamps to naive UTC for portable comparisons."""
    if isinstance(value, str):
        value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is not None:
        value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return value


def record_quarantined_visit(
    cursor,
    *,
    ip_address,
    reason,
    seen_at,
    city=None,
    country=None,
    latitude=None,
    longitude=None,
    isp=None,
    org=None,
    asn=None,
    hosting=None,
    proxy=None,
    user_agent=None,
    referrer=None,
    webdriver=None,
    screen_width=None,
    screen_height=None,
    language=None,
    page_url=None,
    fingerprint_hash=None,
    evidence=None,
    hit_count=1,
):
    """Add a blocked visit to the quarantine log, aggregated per IP/day/reason.

    Repeated blocked requests from the same IP on the same UTC day are a
    single row with a larger ``hit_count``. Missing metadata is never allowed
    to erase values we already learned from an earlier request.
    """
    seen_at = _naive_utc(seen_at)
    day = seen_at.date().isoformat()
    execute(
        cursor,
        """
        SELECT id, first_seen_at, last_seen_at, hit_count,
               city, country, latitude, longitude, isp, org, asn,
               hosting, proxy, user_agent, referrer, webdriver,
               screen_width, screen_height, language, page_url,
               fingerprint_hash, evidence
        FROM quarantined_visits
        WHERE day = %s AND ip_address = %s AND reason = %s
        """,
        (day, ip_address, reason),
    )
    existing = cursor.fetchone()
    if existing is None:
        execute(
            cursor,
            """
            INSERT INTO quarantined_visits
                (day, ip_address, reason, city, country, latitude, longitude,
                 isp, org, asn, hosting, proxy, user_agent, referrer, webdriver,
                 screen_width, screen_height, language, page_url,
                 fingerprint_hash, evidence, first_seen_at, last_seen_at,
                 hit_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                day, ip_address, reason, city, country, latitude, longitude,
                isp, org, asn, hosting, proxy, user_agent, referrer, webdriver,
                screen_width, screen_height, language, page_url,
                fingerprint_hash, evidence, seen_at, seen_at, hit_count,
            ),
        )
        return

    values = (
        city, country, latitude, longitude, isp, org, asn,
        hosting, proxy, user_agent, referrer, webdriver,
        screen_width, screen_height, language, page_url,
        fingerprint_hash, evidence,
    )
    merged = [
        value if value is not None else old
        for value, old in zip(values, existing[4:])
    ]
    first_seen_at = min(_naive_utc(existing[1]), seen_at)
    last_seen_at = max(_naive_utc(existing[2]), seen_at)
    execute(
        cursor,
        """
        UPDATE quarantined_visits
        SET city=%s, country=%s, latitude=%s, longitude=%s, isp=%s, org=%s,
            asn=%s, hosting=%s, proxy=%s, user_agent=%s, referrer=%s,
            webdriver=%s, screen_width=%s, screen_height=%s, language=%s,
            page_url=%s, fingerprint_hash=%s, evidence=%s,
            first_seen_at=%s, last_seen_at=%s, hit_count=hit_count + %s
        WHERE id = %s
        """,
        (*merged, first_seen_at, last_seen_at, hit_count, existing[0]),
    )


def latest_quarantine_metadata(cursor, fingerprint_hash):
    """Return the last known geolocation for a quarantined fingerprint."""
    execute(
        cursor,
        """
        SELECT city, country, latitude, longitude, isp, org, asn, hosting, proxy
        FROM quarantined_visits
        WHERE fingerprint_hash = %s
        ORDER BY last_seen_at DESC
        LIMIT 1
        """,
        (fingerprint_hash,),
    )
    row = cursor.fetchone()
    if not row:
        return {}
    return dict(zip(
        ("city", "country", "latitude", "longitude", "isp", "org", "asn",
         "hosting", "proxy"),
        row,
    ))

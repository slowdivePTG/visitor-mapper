import os
import sqlite3
import datetime
import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, AsyncMock

os.environ["DATABASE_URL"] = ""

import database
database.DB_FILE = "test_visitors.db"
database.init_db()

import services
from main import app

client = TestClient(app)

@pytest.fixture(autouse=True)
def setup_teardown_db():
    with sqlite3.connect(database.DB_FILE) as conn:
        conn.execute("DELETE FROM visitors")
        conn.execute("DELETE FROM blocked_fingerprints")
        conn.execute("DELETE FROM quarantined_visits")
        conn.commit()
    yield

def test_cors_headers():
    headers = {
        "Origin": "https://my-github-pages.github.io",
        "Access-Control-Request-Method": "GET"
    }
    response = client.options("/api/track", headers=headers)
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") in ["*", "https://my-github-pages.github.io"]

def test_local_ip_ignored():
    response = client.get("/api/track")
    assert response.status_code == 200
    assert response.json() in [
        {"status": "ignored", "message": "Local IP ignored"},
        {"status": "failed", "message": "IP lookup failed"}
    ]

def test_webdriver_bot_rejected():
    response = client.get("/api/track?wd=1", headers={"X-Forwarded-For": "8.8.8.8"})
    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Bot webdriver signal detected"}

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 0

@patch("httpx.AsyncClient.get")
def test_blocked_ip_subnet_ignored(mock_get):
    response = client.get("/api/track", headers={"X-Forwarded-For": "205.169.39.18"})
    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Filtered IP range"}
    mock_get.assert_not_called()

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 0

@patch("httpx.AsyncClient.get")
def test_blocked_ip_subnet_similar_ip_ignored(mock_get):
    response = client.get("/api/track", headers={"X-Forwarded-For": "205.169.39.99"})
    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Filtered IP range"}
    mock_get.assert_not_called()

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 0

@patch("httpx.AsyncClient.get")
def test_configured_filtered_ip_network_ignored(mock_get, monkeypatch):
    monkeypatch.setenv("FILTERED_IP_NETWORKS", "198.51.100.0/24")

    response = client.get("/api/track", headers={"X-Forwarded-For": "198.51.100.23"})

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Filtered IP range"}
    mock_get.assert_not_called()

@patch("httpx.AsyncClient.get")
def test_adjacent_ip_not_filtered_by_configured_network(mock_get, monkeypatch):
    monkeypatch.setenv("FILTERED_IP_NETWORKS", "198.51.100.0/24")
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 37.7749,
        "lon": -122.4194,
        "city": "San Francisco",
        "country": "United States",
        "isp": "Comcast Cable Communications",
        "org": "Comcast Cable Communications",
        "as": "AS7922 Comcast Cable Communications, LLC"
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get("/api/track", headers={"X-Forwarded-For": "198.51.101.23"})

    assert response.status_code == 200
    assert response.json() == {"status": "success"}

@patch("httpx.AsyncClient.get")
def test_invalid_client_ip_ignored(mock_get):
    response = client.get("/api/track", headers={"X-Forwarded-For": "not-an-ip"})

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Filtered IP range"}
    mock_get.assert_not_called()

def test_invalid_filtered_ip_network_config_fails_clearly(monkeypatch):
    monkeypatch.setenv("FILTERED_IP_NETWORKS", "not-a-network")

    with pytest.raises(ValueError, match="FILTERED_IP_NETWORKS contains an invalid IP network"):
        services.get_filtered_ip_networks()

@patch("httpx.AsyncClient.get")
def test_simulated_public_ip(mock_get):
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 37.7749,
        "lon": -122.4194,
        "city": "San Francisco",
        "country": "United States",
        "isp": "Comcast Cable Communications",
        "org": "Comcast Cable Communications",
        "as": "AS7922 Comcast Cable Communications, LLC"
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get(
        "/api/track?wd=0&sw=1920&sh=1080&lang=en-US&path=/research/&ref=https://google.com",
        headers={
            "X-Forwarded-For": "8.8.8.8",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Referer": "https://google.com",
        }
    )

    assert response.status_code == 200
    assert response.json() == {"status": "success"}

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT ip_address, city, country, user_agent, referrer, webdriver, screen_width, screen_height, language, page_url FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 1
        row = records[0]
        assert row[0] == "8.8.8.8"
        assert row[1] == "San Francisco"
        assert row[2] == "United States"
        assert "Mozilla/5.0" in row[3]
        assert row[4] == "https://google.com"
        assert row[5] == 0
        assert row[6] == 1920
        assert row[7] == 1080
        assert row[8] == "en-US"
        assert row[9] == "/research/"

@patch("httpx.AsyncClient.get")
def test_simulated_public_ip_no_params(mock_get):
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 37.7749,
        "lon": -122.4194,
        "city": "San Francisco",
        "country": "United States",
        "isp": "Comcast Cable Communications",
        "org": "Comcast Cable Communications",
        "as": "AS7922 Comcast Cable Communications, LLC"
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get("/api/track", headers={"X-Forwarded-For": "8.8.8.8"})

    assert response.status_code == 200
    assert response.json() == {"status": "success"}

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT ip_address, user_agent, referrer, webdriver, screen_width, screen_height, language, page_url FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 1
        row = records[0]
        assert row[0] == "8.8.8.8"
        assert row[2] is None or row[2] == ""
        assert row[3] is None or row[3] == 0
        assert row[4] is None
        assert row[5] is None
        assert row[6] is None or row[6] == ""
        assert row[7] is None or row[7] == ""

@patch("httpx.AsyncClient.get")
def test_api_error_handling(mock_get):
    mock_get.side_effect = Exception("Simulated Network Timeout")

    response = client.get("/api/track", headers={"X-Forwarded-For": "8.8.8.8"})

    assert response.status_code == 200
    assert response.json() == {"status": "error", "message": "An internal error occurred"}

@patch("httpx.AsyncClient.get")
def test_bot_ip_ignored(mock_get):
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 41.2619,
        "lon": -95.8608,
        "city": "Council Bluffs",
        "country": "United States",
        "isp": "Google LLC",
        "org": "Google Cloud",
        "as": "AS15169 Google LLC"
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get("/api/track", headers={"X-Forwarded-For": "8.8.8.8"})

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 0

@patch("httpx.AsyncClient.get")
def test_meta_bot_ignored(mock_get):
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 33.6500,
        "lon": -83.6800,
        "city": "Social Circle",
        "country": "United States",
        "isp": "Facebook, Inc.",
        "org": "Meta Platforms",
        "as": "AS32934 Facebook, Inc."
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get("/api/track", headers={"X-Forwarded-For": "10.0.0.1"})

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}

    with sqlite3.connect(database.DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM visitors")
        records = cursor.fetchall()
        assert len(records) == 0

def test_map_generation():
    with sqlite3.connect(database.DB_FILE) as conn:
        conn.execute("""
            INSERT INTO visitors (ip_address, latitude, longitude, city, country)
            VALUES ('8.8.8.8', 37.77, -122.41, 'San Francisco', 'United States')
        """)
        conn.commit()

    response = client.get("/map")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "San Francisco" in response.text

@patch("httpx.AsyncClient.get")
def test_local_preview_origin_ignored(mock_get):
    for origin in ("http://127.0.0.1:4000", "http://localhost:4000", "http://[::1]:4000"):
        response = client.get(
            "/api/track",
            headers={
                "Origin": origin,
                "X-Forwarded-For": "8.8.8.8",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            },
        )

        assert response.status_code == 200
        assert response.json() == {"status": "ignored", "message": "Local preview origin ignored"}

    mock_get.assert_not_called()

    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT * FROM visitors").fetchall() == []

@patch("httpx.AsyncClient.get")
def test_local_preview_referer_ignored(mock_get):
    response = client.get(
        "/api/track",
        headers={
            "Referer": "http://127.0.0.1:4000/research/",
            "X-Forwarded-For": "8.8.8.8",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "message": "Local preview origin ignored"}
    mock_get.assert_not_called()

@patch("httpx.AsyncClient.get")
def test_public_origin_still_tracked(mock_get):
    mock_response = AsyncMock()
    mock_response.json = lambda: {
        "status": "success",
        "lat": 37.7749,
        "lon": -122.4194,
        "city": "San Francisco",
        "country": "United States",
        "isp": "Comcast Cable Communications",
        "org": "Comcast Cable Communications",
        "as": "AS7922 Comcast Cable Communications, LLC"
    }
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response

    response = client.get(
        "/api/track",
        headers={
            "Origin": "https://slowdiveptg.github.io",
            "X-Forwarded-For": "8.8.8.8",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"status": "success"}

    with sqlite3.connect(database.DB_FILE) as conn:
        assert len(conn.execute("SELECT * FROM visitors").fetchall()) == 1


CHROME_146_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


def _mock_geo(mock_get, **overrides):
    data = {
        "status": "success",
        "lat": 37.7749,
        "lon": -122.4194,
        "city": "San Francisco",
        "country": "United States",
        "isp": "Comcast Cable Communications",
        "org": "Comcast Cable Communications",
        "as": "AS7922 Comcast Cable Communications, LLC",
        "hosting": False,
        "proxy": False,
        "mobile": False,
    }
    data.update(overrides)
    mock_response = AsyncMock()
    mock_response.json = lambda: data
    mock_response.raise_for_status = lambda: None
    mock_get.return_value = mock_response


def _fingerprint_request(**query):
    params = {"sw": 1920, "sh": 1080, "lang": "en-US", "path": "/"}
    params.update(query)
    return client.get(
        "/api/track?" + "&".join(f"{key}={value}" for key, value in params.items()),
        headers={
            "X-Forwarded-For": "45.77.99.1",
            "User-Agent": CHROME_146_UA,
        },
    )


def _seed_fingerprint_rows(count=19, days_ago=1):
    now = datetime.datetime.now(datetime.timezone.utc)
    countries = [
        "France", "Germany", "Japan", "Canada", "Brazil",
        "India", "Italy", "Spain", "Poland", "Mexico",
    ]
    rows = []
    for i in range(count):
        rows.append((
            f"45.77.{i}.1",
            countries[i % len(countries)],
            now - datetime.timedelta(days=days_ago),
        ))
    fingerprint_hash = services.make_visit_fingerprint(
        CHROME_146_UA, 1920, 1080, "en-US", "/"
    )
    with sqlite3.connect(database.DB_FILE) as conn:
        conn.executemany(
            """
            INSERT INTO visitors
                (ip_address, latitude, longitude, city, country, timestamp,
                 user_agent, screen_width, screen_height, language, page_url,
                 fingerprint_hash)
            VALUES (?, 0, 0, 'Test City', ?, ?, ?, 1920, 1080, 'en-US', '/', ?)
            """,
            [
                (ip, country, timestamp, CHROME_146_UA, fingerprint_hash)
                for ip, country, timestamp in rows
            ],
        )
        conn.commit()
    return fingerprint_hash


@patch("httpx.AsyncClient.get")
def test_hosting_flag_blocks_ace_data_centers(mock_get):
    _mock_geo(
        mock_get,
        city="Puteaux",
        country="France",
        isp="Ace Data Centers II",
        org="Metronet",
        **{"as": "AS3257 GTT Communications Inc.", "hosting": True},
    )

    response = _fingerprint_request()

    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT * FROM visitors").fetchall() == []
        quarantined = conn.execute(
            """
            SELECT reason, city, country, isp, hosting, proxy, hit_count
            FROM quarantined_visits
            """
        ).fetchall()
        assert quarantined == [
            ("hosting", "Puteaux", "France", "Ace Data Centers II", 1, 0, 1)
        ]


@patch("httpx.AsyncClient.get")
def test_proxy_flag_blocks_visit(mock_get):
    _mock_geo(mock_get, isp="Example Residential ISP", proxy=True)
    response = _fingerprint_request()
    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT * FROM visitors").fetchall() == []
        quarantined = conn.execute(
            "SELECT reason, isp, proxy, hosting FROM quarantined_visits"
        ).fetchall()
        assert quarantined == [("proxy", "Example Residential ISP", 1, 0)]


@patch("httpx.AsyncClient.get")
def test_network_block_hits_aggregate_by_day_ip_and_reason(mock_get):
    _mock_geo(mock_get, hosting=True, isp="Example Hosting")

    assert _fingerprint_request().json()["status"] == "ignored"
    assert _fingerprint_request().json()["status"] == "ignored"

    with sqlite3.connect(database.DB_FILE) as conn:
        rows = conn.execute(
            "SELECT reason, ip_address, hit_count FROM quarantined_visits"
        ).fetchall()
        assert rows == [("hosting", "45.77.99.1", 2)]


@patch("httpx.AsyncClient.get")
def test_geolocation_requests_hosting_and_proxy_fields(mock_get):
    _mock_geo(mock_get)
    response = _fingerprint_request()
    assert response.json() == {"status": "success"}
    fields = mock_get.call_args.kwargs["params"]["fields"].split(",")
    assert "hosting" in fields
    assert "proxy" in fields


@patch("httpx.AsyncClient.get")
def test_mobile_alone_is_not_a_proxy_signal(mock_get):
    _mock_geo(mock_get, isp="Mobile Carrier", mobile=True)
    response = _fingerprint_request()
    assert response.json() == {"status": "success"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert len(conn.execute("SELECT * FROM visitors").fetchall()) == 1


def test_data_center_keyword_fallback_catches_ace():
    geo_data = {
        "city": "Puteaux",
        "isp": "Ace Data Centers II",
        "org": "Metronet",
        "as": "AS3257 GTT Communications Inc.",
    }
    assert services.get_network_block_reason(geo_data) == "hosting_provider"
    assert services.get_network_block_reason(
        {"city": "Paris", "isp": "Free SAS", "org": "Free SAS", "as": "AS12322"}
    ) is None


def test_fingerprint_requires_ips_countries_and_prefixes():
    countries = [f"Country {i}" for i in range(10)]
    enough = [("45.77.1.1", "Country 1")] * 35
    assert not services.fingerprint_is_rotating(enough)
    distinct_ips_same_prefix = [
        (f"45.77.1.{i + 1}", countries[i % 10]) for i in range(35)
    ]
    assert not services.fingerprint_is_rotating(distinct_ips_same_prefix)
    distributed = [
        (f"45.{i + 1}.1.1", countries[i % 10]) for i in range(34)
    ]
    assert not services.fingerprint_is_rotating(distributed)
    distributed.append(("45.35.1.1", "Country 9"))
    assert services.fingerprint_is_rotating(distributed)
    too_few_countries = [
        (f"45.{i + 1}.1.1", "One Country") for i in range(35)
    ]
    assert not services.fingerprint_is_rotating(too_few_countries)
    assert services.network_prefix("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert services.make_visit_fingerprint(None, 1920, 1080, "en-US", "/") is None


@patch("httpx.AsyncClient.get")
def test_fingerprint_cluster_below_new_threshold_is_not_blocked(mock_get):
    _seed_fingerprint_rows(count=19)
    _mock_geo(mock_get)

    response = _fingerprint_request()

    assert response.json() == {"status": "success"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT count(*) FROM visitors").fetchone()[0] == 20
        assert conn.execute("SELECT count(*) FROM blocked_fingerprints").fetchone()[0] == 0


@patch("httpx.AsyncClient.get")
def test_fingerprint_cluster_at_new_threshold_is_quarantined(mock_get):
    fingerprint_hash = _seed_fingerprint_rows(count=34)
    _mock_geo(mock_get)

    response = _fingerprint_request()

    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT * FROM visitors").fetchall() == []
        blocked = conn.execute(
            "SELECT fingerprint_hash, reason FROM blocked_fingerprints"
        ).fetchall()
        assert blocked == [(fingerprint_hash, "fingerprint_rotation")]
        quarantined = conn.execute(
            """
            SELECT count(*), sum(hit_count), min(reason), max(reason)
            FROM quarantined_visits WHERE fingerprint_hash = ?
            """,
            (fingerprint_hash,),
        ).fetchone()
        assert quarantined == (35, 35, "fingerprint_rotation", "fingerprint_rotation")

    calls = mock_get.call_count
    response = _fingerprint_request()
    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}
    assert mock_get.call_count == calls
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute(
            "SELECT sum(hit_count) FROM quarantined_visits"
        ).fetchone()[0] == 36


@patch("httpx.AsyncClient.get")
def test_fingerprint_evidence_older_than_window_is_not_counted(mock_get):
    _seed_fingerprint_rows(count=34, days_ago=31)
    _mock_geo(mock_get)

    response = _fingerprint_request()

    assert response.json() == {"status": "success"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert conn.execute("SELECT count(*) FROM visitors").fetchone()[0] == 35
        assert conn.execute("SELECT count(*) FROM blocked_fingerprints").fetchone()[0] == 0


@patch("httpx.AsyncClient.get")
def test_active_fingerprint_blocklist_blocks_before_geolocation(mock_get):
    fingerprint_hash = services.make_visit_fingerprint(
        CHROME_146_UA, 1920, 1080, "en-US", "/"
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    with sqlite3.connect(database.DB_FILE) as conn:
        conn.execute(
            """
            INSERT INTO blocked_fingerprints
                (fingerprint_hash, reason, first_blocked_at, last_seen_at, expires_at)
            VALUES (?, 'fingerprint_rotation', ?, ?, ?)
            """,
            (
                fingerprint_hash,
                now,
                now,
                now + datetime.timedelta(days=30),
            ),
        )
        conn.commit()
    _mock_geo(mock_get)

    response = _fingerprint_request()

    assert response.json() == {"status": "ignored", "message": "Bot or data center IP ignored"}
    assert mock_get.call_count == 0
    with sqlite3.connect(database.DB_FILE) as conn:
        quarantined = conn.execute(
            "SELECT reason, fingerprint_hash, hit_count FROM quarantined_visits"
        ).fetchall()
        assert quarantined == [("fingerprint_rotation", fingerprint_hash, 1)]


@patch("httpx.AsyncClient.get")
def test_allowlist_bypasses_only_network_flag(mock_get, monkeypatch):
    monkeypatch.setenv("VISITOR_ALLOWLIST_NETWORKS", "45.77.99.0/24")
    _mock_geo(mock_get, hosting=True, isp="Ace Data Centers II")

    response = _fingerprint_request()

    assert response.json() == {"status": "success"}
    with sqlite3.connect(database.DB_FILE) as conn:
        assert len(conn.execute("SELECT * FROM visitors").fetchall()) == 1


@patch("httpx.AsyncClient.get")
def test_client_ip_prefers_cloudflare_connecting_ip(mock_get):
    _mock_geo(mock_get)
    response = client.get(
        "/api/track",
        headers={
            "X-Forwarded-For": "205.169.39.18",
            "CF-Connecting-IP": "8.8.8.8",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        },
    )
    assert response.json() == {"status": "success"}
    assert mock_get.call_count == 1


@patch("httpx.AsyncClient.get")
def test_client_ip_uses_leftmost_xff_without_cloudflare_header(mock_get):
    _mock_geo(mock_get)
    response = client.get(
        "/api/track",
        headers={
            "X-Forwarded-For": "8.8.8.8, 205.169.39.18",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        },
    )
    assert response.json() == {"status": "success"}
    assert mock_get.call_count == 1

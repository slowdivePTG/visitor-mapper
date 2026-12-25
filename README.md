# Visitor Map Backend

A lightweight FastAPI backend designed to track website visitors' geolocation and display them on an interactive map. Originally built to provide a dynamic visitor tracking feature for static sites (like GitHub Pages).

## Architecture: Why PostgreSQL over SQLite?

Before pushing this to the cloud, there is one crucial architectural reality of modern free hosting to address: **ephemeral file systems**.

Platforms like Render, Railway, and Heroku spin your application down when it isn't receiving traffic to save resources. When it spins back up, it boots from a fresh slate. If deployed using a local `sqlite3` database file to one of these free tiers, your `visitors.db` file would be completely wiped out every time the server goes to sleep, effectively resetting your map multiple times a day.

To make the map permanent without paying for a persistent cloud disk, the database has been decoupled from the application file system. We use a serverless PostgreSQL database hosted on [Neon.tech](https://neon.tech/) to take advantage of its permanent free tier. This ensures the data lives safely on a separate, permanent server while keeping the entire infrastructure completely free.

## Features

- **FastAPI-powered**: Fast, async-ready API endpoints.
- **Geolocation**: Resolves client IP addresses to geographic coordinates, city, and country.
- **Smart Filtering**: Rejects declared hosting/proxy IPs and browser fingerprints that rotate through many independent networks.
- **PostgreSQL Database**: Securely stores visitor data with timestamped entries on a permanent remote server.
- **Interactive Map**: Generates an HTML map of all visitor locations using [Folium](https://python-visualization.github.io/folium/).
- **Modern Tooling**: Managed with `uv` and `pyproject.toml`.

## Endpoints

- `GET /api/track`: Captures the user's IP, fetches their geolocation, and stores it in the database. Returns a JSON status.
- `GET /map`: Queries the database and returns an interactive HTML map visualizing all tracked visitors.

## Traffic filtering

`/api/track` applies the following rules before inserting a visitor:

1. The client IP must come from a trusted proxy hop (`TRUSTED_PROXY_HOPS`, default `1`; set `0` for a direct connection). Only the address appended by the trusted proxy is used, not a caller-supplied leftmost `X-Forwarded-For` value.
2. Existing local-preview, filtered-CIDR, webdriver and bot-User-Agent rules apply first.
3. ip-api's `hosting` or `proxy` flags reject datacenter/VPN/proxy exits. The provider-keyword fallback is kept for responses without flags; `mobile` alone is not a block signal.
4. A SHA-256 fingerprint of `(User-Agent, screen size, language, path)` is recorded for analysis, but **not used to block automatically**: the values are common enough to produce false positives. A fingerprint seen from at least 20 distinct IPs, 10 countries and 15 distinct IPv4 /24 (IPv6 /64) prefixes in a rolling 14-day window is review evidence only. Incomplete fingerprints are ignored.

`VISITOR_ALLOWLIST_NETWORKS` accepts comma-separated CIDRs that bypass only step 3 (for example, your own VPN); the other early rules still apply. `FILTERED_IP_NETWORKS` remains an unconditional early filter.

Suspicious fingerprint clusters are evidence for manual review, not an automatic block. While pending they are held in `visitor_review_queue` with status `pending`, outside `visitors` and `/map`; they are not deleted until explicitly decided. See `review/pending_fingerprint_summary.md` for the current review batch.

Run an audit of historical rows (no changes are made without `--apply`):

```bash
python cleanup_db.py
python cleanup_db.py --apply --backup /tmp/visitors-before-cleanup.json
python generate_archival_map.py --live
```

`cleanup_db.py --apply` now deletes only rows with explicit hosting/proxy network evidence; a fingerprint match alone is left for review.

## Prerequisites

- Python 3.8+
- [uv](https://github.com/astral-sh/uv) (recommended for dependency management)

## Database Setup (Neon.tech)

Instead of a local SQLite file, we use a serverless PostgreSQL database to keep the data permanent and the hosting free.

1. Go to [Neon.tech](https://neon.tech/) and create a new project.
2. Find your **Connection String** (it will look something like `postgresql://user:password@hostname/dbname?sslmode=require`).
3. Save this string; you will need it as your `DATABASE_URL` environment variable.

## Local Development Setup

1. **Install dependencies:**
   ```bash
   uv sync
   # or
   pip install -e .
   ```

2. **Database Configuration:**
   The application requires a PostgreSQL connection string. Set the `DATABASE_URL` environment variable.
   Private IP filters should also be configured through environment variables, not committed files.

   If using `.env` (requires `uv add python-dotenv`):
   ```env
   DATABASE_URL="postgresql://user:password@hostname/dbname?sslmode=require"
   FILTERED_IP_NETWORKS="198.51.100.0/24"
   ```

   `FILTERED_IP_NETWORKS` accepts a comma-separated list of CIDR networks to ignore before geolocation lookup.
   Use private deployment settings for real personal networks; the example above uses a reserved documentation range.

3. **Run the server:**
   ```bash
   # If you aren't using python-dotenv, pass the variable inline:
   DATABASE_URL="your_neon_db_url" uvicorn main:app --reload --host 0.0.0.0 --port 8000
   ```

4. **View the API:**
   - Tracking endpoint: `http://localhost:8000/api/track`
   - Interactive Map: `http://localhost:8000/map`

## Deployment (Render)

This application is ready to be deployed to Render's free tier.

1. Connect your repository to Render.
2. Create a **Web Service** (You do *not* need to create a Render PostgreSQL database, since we are using Neon).
3. **Build Command**: `pip install .`
4. **Start Command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
5. **Environment Variables**:
   - Add `DATABASE_URL` and set its value to your **Neon.tech connection string**. *(Note: Ensure you do NOT wrap the string in quotation marks `"` inside the Render dashboard).*
   - Add `FILTERED_IP_NETWORKS` if you need to ignore personal networks. Use comma-separated CIDR ranges and keep real values out of git history.

## 🤖 Vibe Coding

This project is an exercise in **vibe coding**. 
The implementation, debugging, Git operations, and deployment configurations were autonomously generated and refined by **opencode**, an interactive CLI AI agent, and Gemini 3.1 pro.

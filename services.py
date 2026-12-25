import hashlib
import ipaddress
import os
from urllib.parse import urlsplit

import httpx
from fastapi import Request

FILTERED_IP_NETWORKS_ENV = "FILTERED_IP_NETWORKS"
VISITOR_ALLOWLIST_NETWORKS_ENV = "VISITOR_ALLOWLIST_NETWORKS"
TRUSTED_PROXY_HOPS_ENV = "TRUSTED_PROXY_HOPS"

BUILT_IN_FILTERED_IP_NETWORKS = [
    ipaddress.ip_network("205.169.39.0/24"),
]

# Known data center and bot cities (where ambiguous corporate IPs are treated as bots)
BOT_CITIES = {
    "council bluffs", # Google Cloud
    "four oaks",      # AWS / Infrastructure Hub
    "ashburn",        # AWS us-east-1 / Meta
    "reston",         # Northern VA data center hub
    "sterling",       # Northern VA data center hub
    "boardman",       # AWS
    "prineville",     # AWS
    "boydton",        # Microsoft / Meta
    "coffeyville",    # Microsoft
    "des moines",     # Microsoft
    "social circle",  # Meta (Facebook/Instagram data center)
    "santa clara",    # DigitalOcean / AWS
    "mountain view",  # Google HQ / Bots
}

# Obvious data center ISPs (blocked everywhere globally)
BOT_ISPS = [
    "amazon", "aws", "microsoft", "azure", "digitalocean", 
    "hetzner", "linode", "ovh", "cloudflare", "fastly", "akamai", 
    "alibaba", "tencent", "oracle", "hostinger", "datacamp", "choopa",
    "google cloud", "datacenter", "data center", "hosting", "server",
    "facebook", "instagram", "meta"
]

# Ambiguous ISPs (like Google, which could be Google Cloud bots OR real people using Google Fiber)
AMBIGUOUS_ISPS = ["google", "google llc"]

# Known tool/library User-Agents — never a real browser
BOT_TOOL_UAS = [
    "curl", "wget", "python-requests", "python-urllib",
    "go-http-client", "java/", "libwww-perl",
    "axios", "node-fetch", "okhttp",
    "http.rb", "httpx", "httparty", "faraday",
]

# Known crawler User-Agents — should not be tracked as human visitors
BOT_CRAWLER_UAS = [
    "googlebot", "bingbot", "slurp", "duckduckbot",
    "baiduspider", "yandexbot", "claudebot", "gptbot",
    "chatgpt-user", "anthropic-ai", "bytespider",
    "petalbot", "semrushbot", "ahrefsbot", "mj12bot",
    "dotbot", "rogerbot", "facebookexternalhit",
]

# Substrings found in many automated user-agents
BOT_UA_SUBSTRINGS = [
    " bot", "crawler", "spider", "scraper", "scan",
    "masscan", "nmap", "zgrab", "headlesschrome",
]

# A browser identity is quarantined only after it is seen rotating through a
# large number of independent networks. A single visit (or several visits from
# an office/campus network) must never be enough.
FINGERPRINT_WINDOW_DAYS = 14
FINGERPRINT_BLOCK_DAYS = 30
FINGERPRINT_MIN_IPS = 20
FINGERPRINT_MIN_COUNTRIES = 10
FINGERPRINT_MIN_PREFIXES = 15


def is_bot_ua(user_agent: str) -> bool:
    """Check if the User-Agent indicates a bot or automated tool."""
    if not user_agent:
        return True

    ua = user_agent.lower()

    for pattern in BOT_TOOL_UAS:
        if ua.startswith(pattern):
            return True

    for pattern in BOT_CRAWLER_UAS:
        if pattern in ua:
            return True

    for substr in BOT_UA_SUBSTRINGS:
        if substr in ua:
            return True

    return False

def is_bot_ip(geo_data: dict) -> bool:
    """Check if the geolocation data indicates a known bot or data center."""
    city = geo_data.get("city", "").lower()
    isp = geo_data.get("isp", "").lower()
    org = geo_data.get("org", "").lower()
    as_name = geo_data.get("as", "").lower()

    combined_isp_str = f"{isp} {org} {as_name}"

    # 1. Block obvious cloud/server providers globally (e.g., AWS, DigitalOcean)
    # This prevents an AWS bot in London from getting through
    for bot_isp in BOT_ISPS:
        if bot_isp in combined_isp_str:
            return True

    # 2. Hybrid Filter: Block ambiguous ISPs ONLY if they are in known data center cities
    # This ensures a real human using Google Fiber in Kansas City gets tracked, 
    # but a Google Cloud bot in Council Bluffs gets blocked!
    for amb_isp in AMBIGUOUS_ISPS:
        if amb_isp in combined_isp_str and city in BOT_CITIES:
            return True

    return False


def get_network_block_reason(geo_data: dict) -> str | None:
    """Return the first network-level reason to ignore a visit, if any.

    ip-api's ``hosting`` and ``proxy`` flags are authoritative when present.
    The keyword check remains as a fallback for responses which do not carry
    those flags (and for older callbacks/tests).
    """
    if geo_data.get("hosting") is True:
        return "hosting"
    if geo_data.get("proxy") is True:
        return "proxy"
    if is_bot_ip(geo_data):
        return "hosting_provider"
    return None


def make_visit_fingerprint(
    user_agent: str | None,
    screen_width: int | None,
    screen_height: int | None,
    language: str | None,
    page_url: str | None,
) -> str | None:
    """Hash the browser identity used for the rotating-fingerprint rule.

    All five fields are server-observed request data. Missing values make the
    fingerprint ineligible: importantly, the many legacy rows without a
    user agent must not all collapse into one giant "unknown" cluster.
    """
    if not user_agent or not language or not page_url:
        return None
    if not isinstance(screen_width, int) or not isinstance(screen_height, int):
        return None
    if screen_width <= 0 or screen_height <= 0:
        return None

    normalized = "\x1f".join(
        (
            "v1",
            user_agent.strip(),
            str(screen_width),
            str(screen_height),
            language.strip().lower(),
            page_url.strip(),
        )
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def network_prefix(ip_address: str) -> str | None:
    """Return a coarse network key: /24 for IPv4 and /64 for IPv6."""
    try:
        parsed = ipaddress.ip_address(ip_address)
    except ValueError:
        return None

    prefix_length = 24 if parsed.version == 4 else 64
    return str(ipaddress.ip_network(f"{parsed}/{prefix_length}", strict=False))


def fingerprint_rotation_counts(observations) -> tuple[int, int, int]:
    """Count distinct IPs, countries and prefixes for one fingerprint."""
    ips = set()
    countries = set()
    prefixes = set()
    for observation in observations:
        ip_address, country = observation
        if ip_address:
            ips.add(ip_address)
            prefix = network_prefix(ip_address)
            if prefix:
                prefixes.add(prefix)
        if country and country.strip():
            countries.add(country.strip().lower())
    return len(ips), len(countries), len(prefixes)


def fingerprint_is_rotating(observations) -> bool:
    """Whether one fingerprint spans enough independent networks to quarantine."""
    ips, countries, prefixes = fingerprint_rotation_counts(observations)
    return (
        ips >= FINGERPRINT_MIN_IPS
        and countries >= FINGERPRINT_MIN_COUNTRIES
        and prefixes >= FINGERPRINT_MIN_PREFIXES
    )


def _parse_ip_networks(raw_networks: str, env_name: str):
    networks = []
    for raw_network in raw_networks.split(","):
        network = raw_network.strip()
        if not network:
            continue

        try:
            networks.append(ipaddress.ip_network(network, strict=False))
        except ValueError as exc:
            raise ValueError(f"{env_name} contains an invalid IP network") from exc

    return networks


def _parse_filtered_ip_networks(raw_networks: str):
    return _parse_ip_networks(raw_networks, FILTERED_IP_NETWORKS_ENV)


def get_filtered_ip_networks():
    """Return built-in and private IP networks to ignore."""
    private_networks = _parse_filtered_ip_networks(os.getenv(FILTERED_IP_NETWORKS_ENV, ""))
    return [*BUILT_IN_FILTERED_IP_NETWORKS, *private_networks]

def is_filtered_ip(ip_address: str) -> bool:
    """Check if an IP belongs to a filtered network."""
    try:
        parsed_ip = ipaddress.ip_address(ip_address)
    except ValueError:
        return True

    return any(parsed_ip in network for network in get_filtered_ip_networks())


def is_visitor_allowlisted(ip_address: str) -> bool:
    """Return whether an IP may bypass only the hosting/proxy network rule."""
    try:
        parsed_ip = ipaddress.ip_address(ip_address)
    except ValueError:
        return False

    networks = _parse_ip_networks(
        os.getenv(VISITOR_ALLOWLIST_NETWORKS_ENV, ""),
        VISITOR_ALLOWLIST_NETWORKS_ENV,
    )
    return any(parsed_ip in network for network in networks)


def is_bot_webdriver(webdriver_val: str | None) -> bool:
    """Check if the client-side navigator.webdriver signal indicates automation."""
    return webdriver_val == "1"

LOCAL_ORIGIN_HOSTNAMES = {"localhost", "0.0.0.0"}

def is_local_origin(request: Request) -> bool:
    """Check if the page that issued the request is a local preview.

    A developer browsing the site on localhost still reaches this API over the
    public internet, so `get_client_ip` reports their public address and cannot
    identify them. The page origin can.
    """
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if not value:
            continue

        hostname = (urlsplit(value).hostname or "").lower()
        if hostname in LOCAL_ORIGIN_HOSTNAMES:
            return True

        try:
            if ipaddress.ip_address(hostname).is_loopback:
                return True
        except ValueError:
            pass

    return False

def get_client_ip(request: Request) -> str:
    """Extract the client IP without trusting caller-supplied header hops.

    Production runs behind a fixed number of reverse proxies. Read the address
    that the outermost trusted proxy appended (from the right), not the
    leftmost X-Forwarded-For value, which a caller can invent. Set
    TRUSTED_PROXY_HOPS=0 when the app is reached directly.
    """
    try:
        trusted_hops = int(os.getenv(TRUSTED_PROXY_HOPS_ENV, "1"))
    except ValueError:
        trusted_hops = 1

    if trusted_hops > 0:
        forwarded_for = request.headers.get("x-forwarded-for", "")
        forwarded = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if forwarded:
            if len(forwarded) < trusted_hops:
                return ""
            return forwarded[-trusted_hops]

    return request.client.host if request.client else "127.0.0.1"

async def fetch_geolocation(ip_address: str):
    """Fetch geolocation data for an IP address using ip-api.com."""
    # The free endpoint omits hosting/proxy unless they are requested
    # explicitly; those flags are the primary network-classification signal.
    fields = ",".join(
        (
            "status", "message", "query", "country", "regionName", "city",
            "lat", "lon", "timezone", "isp", "org", "as",
            "hosting", "proxy", "mobile",
        )
    )
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(
            f"http://ip-api.com/json/{ip_address}", params={"fields": fields}
        )
        response.raise_for_status()
        return response.json()

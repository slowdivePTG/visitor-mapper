import ipaddress
import os
from urllib.parse import urlsplit

import httpx
from fastapi import Request

FILTERED_IP_NETWORKS_ENV = "FILTERED_IP_NETWORKS"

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
    "google cloud", "datacenter", "hosting", "server",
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

def _parse_filtered_ip_networks(raw_networks: str):
    networks = []
    for raw_network in raw_networks.split(","):
        network = raw_network.strip()
        if not network:
            continue

        try:
            networks.append(ipaddress.ip_network(network, strict=False))
        except ValueError as exc:
            raise ValueError(f"{FILTERED_IP_NETWORKS_ENV} contains an invalid IP network") from exc

    return networks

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
    """Extract the real IP address, prioritizing proxy headers."""
    if "cf-connecting-ip" in request.headers:
        return request.headers["cf-connecting-ip"]
    elif "x-forwarded-for" in request.headers:
        # X-Forwarded-For can contain a list of IPs; the first one is the client
        return request.headers["x-forwarded-for"].split(",")[0].strip()
    return request.client.host if request.client else "127.0.0.1"

async def fetch_geolocation(ip_address: str):
    """Fetch geolocation data for an IP address using ip-api.com."""
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(f"http://ip-api.com/json/{ip_address}")
        response.raise_for_status()
        return response.json()

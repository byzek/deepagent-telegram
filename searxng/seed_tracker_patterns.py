"""Load SearXNG's ClearURLs tracker rules through the egress enforcer.

SearXNG fetches them once at startup, before it applies outgoing.proxies, so
with no direct route out the fetch fails and the "Tracker URL remover" plugin
strips nothing. Run before SearXNG starts (docker-compose.yml entrypoint): it
fills SearXNG's data cache, and the plugin then finds the rules already loaded.
"""
import sys

import httpx
from searx.data import TRACKER_PATTERNS, tracker_patterns

PROXY = "http://enforcer:3128"

tracker_patterns.http_get = lambda url, timeout: httpx.get(url, timeout=15, proxy=PROXY)
# The project's own hosts (allowed in egress/rules/policy.yaml), not the generic CDN mirror.
TRACKER_PATTERNS.CLEAR_LIST_URL = [u for u in TRACKER_PATTERNS.CLEAR_LIST_URL if "clearurls.xyz" in u]
TRACKER_PATTERNS.load()

n = sum(1 for _ in TRACKER_PATTERNS.cache.pairs(ctx=TRACKER_PATTERNS.ctx_name))
if n:
    TRACKER_PATTERNS.cache.properties.set("tracker_patterns loaded", "OK")
print(f"seed_tracker_patterns: {n} ClearURLs rules loaded", file=sys.stderr)

from prometheus_client import Counter, Histogram, Gauge
import time

# total requests
REQUEST_COUNT = Counter(
    "blockscope_requests_total",
    "Total API requests",
    ["method", "endpoint", "status"]
)

# response time
REQUEST_LATENCY = Histogram(
    "blockscope_request_latency_seconds",
    "Request latency",
    ["endpoint"]
)

# active requests
ACTIVE_REQUESTS = Gauge(
    "blockscope_active_requests",
    "Active requests"
)

# cache metrics
CACHE_HITS = Counter(
    "blockscope_cache_hits_total",
    "Total cache hits",
    ["cache_type"]
)

CACHE_MISSES = Counter(
    "blockscope_cache_misses_total",
    "Total cache misses",
    ["cache_type"]
)


# uptime
START_TIME = time.time()

APP_UPTIME = Gauge(
    "blockscope_uptime_seconds",
    "Application uptime in seconds"
)

# In-flight requests that carry an X-API-Key header.  The header is counted
# when the request arrives, before the key is checked, so this includes
# requests whose key turns out to be invalid.
requests_with_api_key_header = Gauge(
    "blockscope_active_requests_with_api_key_header",
    "In-flight requests that carry an X-API-Key header (the key is not validated here)",
)

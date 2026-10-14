import os

# Every test sees its own fake data source; a data-quality answer cached by
# one test must not be served to the next (src/api/ttl_cache.py).
os.environ["DATA_QUALITY_CACHE_SECONDS"] = "0"
os.environ["ATLAS_CACHE_SECONDS"] = "0"
os.environ["RECOMMENDATIONS_CACHE_SECONDS"] = "0"
# No session-level fixtures needed.

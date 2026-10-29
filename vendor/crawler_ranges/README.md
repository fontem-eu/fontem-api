# Verified crawler IP ranges

Published ranges used by the EU access gate (`GET /geo/eu-gate`) to
exempt crawlers from geo-filtering: search engines, and the crawlers and
fetchers the LLMs use to read the web for people. Verification is by
source IP against these lists, never by User-Agent (trivially spoofed).

The gate re-reads every list from its source every 12 hours
(`CRAWLER_RANGES_REFRESH_S`) and keeps these files as the fallback, so a
pod that cannot reach an operator still admits its crawler. The sources
are `CRAWLER_SOURCES` in `src/data/eu_gate.py`; every file is named after
its key there.

`anthropic.json` has no machine-readable source. It is the "Outbound IP
addresses" block of https://docs.anthropic.com/en/api/ip-addresses (Claude's
web fetch, web search and MCP calls), maintained by hand.

Common Crawl (CCBot) is verified by forward-confirmed reverse DNS instead
(`*.crawl.commoncrawl.org`): its list at index.commoncrawl.org/ccbot.json
did not answer when this was written.

Refreshed 2026-10-29. To refresh the snapshot by hand:

    .venv/bin/python3 - <<'PY'
    import json, urllib.request
    from src.data.eu_gate import CRAWLER_SOURCES
    for name, url in CRAWLER_SOURCES.items():
        if url:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = json.load(urllib.request.urlopen(req, timeout=30))
            json.dump(data, open(f"vendor/crawler_ranges/{name}.json", "w"), indent=1)
    PY

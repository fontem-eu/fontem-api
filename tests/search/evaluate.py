"""Score a running API's search on the judged queries.

    python tests/search/evaluate.py http://localhost:8000 [--show QUERY]

A query passes when one of the results it wants is within the first few. Not
part of the test suite: it needs a store with real data. Run it before and
after a change to the ranking, on the same data.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src.search.text import fold  # noqa: E402  pylint: disable=wrong-import-position

#: What the results page asks for (fontem-web SearchView, GRAPH_TYPES).
TYPES = ("company,authority,person,eu_lobbying,petition,contract,eu_cohesion,sanction,"
         "legislation,wikidata,dataset,politician,debate,procedure")


def _is(result: dict, want: dict) -> bool:
    title = fold(" ".join(filter(None, (
        result.get("title"), result.get("title_original"), result.get("matched"),
        *(result.get("other_names") or ())))))
    return ((not want.get("type") or result["type"] == want["type"])
            and (not want.get("id") or re.match(f"({want['id']})", result["id"]) is not None)
            and (not want.get("country") or result.get("country") == want["country"])
            and (not want.get("title") or re.search(fold(want["title"]), title) is not None))


def main() -> None:
    """Ask every judged query and print where its answer came."""
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("--show", help="print the results of one query")
    args = parser.parse_args()
    judged = json.loads((Path(__file__).parent / "judged_queries.json").read_text("utf-8"))
    passed, reciprocal, times = 0, 0.0, []
    for one in judged:
        if args.show and one["q"] != args.show:
            continue
        params = {"q": one["q"], "lang": one["lang"], "types": TYPES, "limit": 20,
                  **{k: one[k] for k in ("near", "nuts") if k in one}}
        started = time.perf_counter()
        reply = httpx.get(f"{args.base}/search/results", params=params, timeout=30)
        times.append(time.perf_counter() - started)
        body = reply.json() if reply.status_code == 200 else {"results": []}
        place = next((i for i, r in enumerate(body["results"], 1)
                      if any(_is(r, w) for w in one["want"])), None)
        good = place is not None and place <= one["within"]
        passed += good
        reciprocal += 1 / place if place else 0
        print(f"{'ok  ' if good else 'MISS'} {one['q'][:34]:34} at {place or '-':>3} "
              f"(within {one['within']:2}) {times[-1] * 1000:6.0f} ms"
              f" {'' if reply.status_code == 200 else reply.status_code}"
              f" {body.get('partial') or ''}")
        if args.show:
            for i, r in enumerate(body["results"], 1):
                print(f"  {i:2} {r.get('score', 0):6.3f} {r['type']:11} {r.get('country') or '':4}"
                      f"{r['title'][:80]} | {(r.get('matched') or '')[:60]}")
    times.sort()
    print(f"\n{passed}/{len(times)} passed, mean reciprocal rank {reciprocal / len(times):.2f}, "
          f"median {times[len(times) // 2] * 1000:.0f} ms, slowest {times[-1] * 1000:.0f} ms")


if __name__ == "__main__":
    main()

"""How each politician voted on whole texts, counted onto their node.

A profile shows "voted for 812, against 301". The voters are lists on 16,000
:ParliamentVote nodes, and counting one person over them took 8 seconds on
prod (2026-12-14), far too long for a page. So the counts are written here,
straight to the graph like the legal-act spine: derived from what the graph
holds, rebuilt whole every time, never an event.

It runs at the start of the loader, when the sink has long applied what the
run before emitted, so a profile's counts are one run (three hours) behind
its list of votes at most.
"""
from __future__ import annotations

import logging
import os
from collections import Counter

from neo4j import GraphDatabase, READ_ACCESS

logger = logging.getLogger(__name__)

_SIDES = ("for", "against", "abstention")
_BATCH = 500

_VOTES = """
MATCH (v:ParliamentVote) WHERE v.final
RETURN v.voters_for AS `for`, v.voters_against AS against, v.voters_abstention AS abstention
"""
_PEOPLE = "MATCH (p:Politician) RETURN p.person_id AS person_id"
_WRITE = """
UNWIND $rows AS row MATCH (p:Politician {person_id: row.person_id})
SET p.final_votes_for = row.`for`, p.final_votes_against = row.against,
    p.final_votes_abstention = row.abstention
"""


def count(votes) -> dict[str, Counter]:
    """person_id -> how many final votes on each side."""
    tallies: dict[str, Counter] = {}
    for vote in votes:
        for side in _SIDES:
            for person in vote[side] or ():
                tallies.setdefault(person, Counter())[side] += 1
    return tallies


def write(driver) -> int:
    """Count and write for every politician, those with no vote included: a
    count that no longer holds must go."""
    with driver.session(default_access_mode=READ_ACCESS) as session:
        tallies = count(session.run(_VOTES))
        people = [record["person_id"] for record in session.run(_PEOPLE)]
    rows = [{"person_id": person, **{side: tallies.get(person, Counter())[side]
                                     for side in _SIDES}} for person in people]
    with driver.session() as session:
        for start in range(0, len(rows), _BATCH):
            session.run(_WRITE, rows=rows[start:start + _BATCH]).consume()
    return len(rows)


def refresh() -> None:
    """Write the tallies of the graph this job is configured for."""
    driver = GraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ.get("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"]))
    try:
        logger.info("vote tallies of %d politicians", write(driver))
    finally:
        driver.close()

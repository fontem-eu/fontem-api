"""What the graph holds on the European Parliament's plenary: politicians,
what they said, how they voted, and the debates they took part in.

Loaded by src/etl/load_eu_parliament.py. What is said from the chair
('The next item is …', kind 'chair') is in the report and not in a person's
speeches nor in a debate's counts.
"""
from __future__ import annotations

import re
import time
from typing import Any

from .neo4j_client import Neo4jClient

#: A debate, as opposed to voting time or the approval of the minutes, which
#: the report also lists as agenda items.
DEBATE_KIND = "PLENARY_DEBATE"

#: An office, at the start of the role the report prints beside a name. Only
#: these: the plenary also hears guests ("Holocaust survivor", "Young Slovak
#: born in 2004", "player of the Spanish national football team"), and a role
#: nobody thought of is more likely one of theirs.
_OFFICE = re.compile(
    r"(?:former\s+)?(?:(?:executive\s+)?vice\W+president|president|prime minister|minister|king"
    r"|queen|chancellor|taoiseach|speaker|(?:european\s+)?ombudsman|member of the commission)\b",
    re.I)


def holds_office(person: dict[str, Any]) -> bool:
    """Whether someone who spoke in plenary is a politician: a member of the
    Parliament, now or before, or in an office the report names."""
    return bool(person.get("is_member") or _OFFICE.match(person.get("role") or ""))


#: One line per procedure of a debate or a vote, with the law it produced.
_PROCEDURES = (
    "[({node})-[:ABOUT]->(l:LegislativeProcedure) | "
    "{{process_id: l.process_id, label: l.label, title: properties(l), "
    "laws: [(l)-[:PRODUCED]->(a:LegalAct) | properties(a)]}}]")

_PERSON = """
MATCH (p:Politician {person_id: $id}) WHERE p._stub IS NULL
RETURN properties(p) AS person,
  COUNT { (p)<-[:SPOKEN_BY]-(s:Speech) WHERE s.kind <> 'chair' } AS speeches,
  COUNT { MATCH (p)<-[:SPOKEN_BY]-(s:Speech)-[:MADE_IN]->(d:Debate)
          WHERE s.kind <> 'chair' AND d.kind = $debate RETURN DISTINCT d } AS debates,
  // What a former member came back as: a commissioner, the head of a bank.
  COLLECT { MATCH (p)<-[:SPOKEN_BY]-(s:Speech)
            WHERE last(p.mandate_ends) <> '' AND s.speaker_role IS NOT NULL
              AND s.speaker_group IS NULL AND s.sitting_date > last(p.mandate_ends)
              AND s.sitting_date > coalesce(last(p.group_ends), '')
            RETURN s.speaker_role ORDER BY s.sitting_date DESC, s.position DESC LIMIT 1
          }[0] AS role_since
"""
_EVERYONE = """
MATCH (p:Politician) WHERE p._stub IS NULL AND p.name IS NOT NULL
RETURN p {.person_id, .is_member, .role} AS person ORDER BY p.person_id
"""
_PERSON_SPEECHES = """
MATCH (p:Politician {person_id: $id})<-[:SPOKEN_BY]-(s:Speech) WHERE s.kind <> 'chair'
WITH s ORDER BY s.sitting_date DESC, s.position DESC SKIP $offset LIMIT $limit
OPTIONAL MATCH (s)-[:MADE_IN]->(d:Debate)
RETURN properties(s) AS speech, properties(d) AS debate
ORDER BY s.sitting_date DESC, s.position DESC
"""
_PERSON_DEBATES = """
MATCH (p:Politician {person_id: $id})<-[:SPOKEN_BY]-(s:Speech)-[:MADE_IN]->(d:Debate)
WHERE s.kind <> 'chair' AND d.kind = $debate
WITH d, count(s) AS contributions
ORDER BY d.sitting_date DESC, coalesce(d.start_time, d.sitting_date) DESC SKIP $offset LIMIT $limit
RETURN properties(d) AS debate, contributions,
  COUNT { (d)<-[:MADE_IN]-(o:Speech) WHERE o.kind <> 'chair' } AS speeches
ORDER BY d.sitting_date DESC, coalesce(d.start_time, d.sitting_date) DESC
"""
# Newest first from the sitting_date index: a member is in nearly every roll
# call, so a page is read after a few votes. `final` first in the filter:
# nine votes in ten are on amendments and their voter lists need not be read.
_PERSON_VOTES = """
MATCH (v:ParliamentVote) WHERE v.sitting_date > '' AND (NOT $final OR v.final)
WITH v ORDER BY v.sitting_date DESC, v.voted_at DESC
WITH v, CASE WHEN $id IN v.voters_for THEN 'for' WHEN $id IN v.voters_against THEN 'against'
             WHEN $id IN v.voters_abstention THEN 'abstention' END AS position
WHERE position IS NOT NULL
WITH v, position SKIP $offset LIMIT $limit
RETURN v {.*, voters_for: null, voters_against: null, voters_abstention: null} AS vote, position,
  CASE WHEN $id IN coalesce(v.corrected_to_for, []) THEN 'for'
       WHEN $id IN coalesce(v.corrected_to_against, []) THEN 'against'
       WHEN $id IN coalesce(v.corrected_to_abstention, []) THEN 'abstention' END AS meant,
  """ + _PROCEDURES.format(node="v") + """ AS procedures
"""
_DEBATES = """
MATCH (d:Debate) WHERE d.kind = $debate
WITH d ORDER BY d.sitting_date DESC, coalesce(d.start_time, d.sitting_date) DESC SKIP $offset LIMIT $limit
RETURN properties(d) AS debate,
  COUNT { (d)<-[:MADE_IN]-(s:Speech) WHERE s.kind <> 'chair' } AS speeches,
  COUNT { MATCH (d)<-[:MADE_IN]-(s:Speech)-[:SPOKEN_BY]->(p) WHERE s.kind <> 'chair'
          RETURN DISTINCT p } AS speakers,
  """ + _PROCEDURES.format(node="d") + """ AS procedures
ORDER BY d.sitting_date DESC, coalesce(d.start_time, d.sitting_date) DESC
"""
_DEBATES_TOTAL = "MATCH (d:Debate) WHERE d.kind = $debate RETURN count(d) AS n"
_DEBATE = """
MATCH (d:Debate {debate_id: $id}) WHERE d._stub IS NULL
RETURN properties(d) AS debate,
  COUNT { (d)<-[:MADE_IN]-(s:Speech) WHERE s.kind <> 'chair' } AS speeches,
  COUNT { MATCH (d)<-[:MADE_IN]-(s:Speech)-[:SPOKEN_BY]->(p) WHERE s.kind <> 'chair'
          RETURN DISTINCT p } AS speakers,
  """ + _PROCEDURES.format(node="d") + """ AS procedures
"""
#: A person with the memberships that say what they were on a given day.
_SPEAKER = """p {.person_id, .name, .is_member, .role, .country,
     .group_codes, .group_names, .group_starts, .group_ends,
     .party_codes, .party_names, .party_starts, .party_ends}"""
_DEBATE_SPEAKERS = """
MATCH (d:Debate {debate_id: $id})<-[:MADE_IN]-(s:Speech)-[:SPOKEN_BY]->(p:Politician)
WHERE s.kind <> 'chair'
WITH p, head(collect(s.speaker_group)) AS spoke_for
RETURN """ + _SPEAKER + """ AS speaker, spoke_for
"""
_DEBATE_SPEECHES = """
MATCH (d:Debate {debate_id: $id})<-[:MADE_IN]-(s:Speech)-[:SPOKEN_BY]->(p:Politician)
WHERE s.kind <> 'chair'
WITH s, p ORDER BY s.position, s.speech_id SKIP $offset LIMIT $limit
RETURN properties(s) AS speech, """ + _SPEAKER + """ AS speaker
ORDER BY s.position, s.speech_id
"""
_DEBATES_BY_ID = """
MATCH (d:Debate) WHERE d.debate_id IN $ids AND d._stub IS NULL RETURN properties(d) AS debate
"""
_DEBATE_VOTES = """
MATCH (d:Debate {debate_id: $id})-[:ABOUT]->(l:LegislativeProcedure)<-[:ABOUT]-(v:ParliamentVote)
WHERE v.final
WITH DISTINCT v ORDER BY v.sitting_date DESC, v.voted_at DESC LIMIT 20
RETURN v {.*, voters_for: null, voters_against: null, voters_abstention: null} AS vote
"""


#: Every member, with the histories the Parliament pages are drawn from: their
#: mandates (term, start, end), groups and national parties. About 1,200 rows.
_MEMBERS = """
MATCH (p:Politician) WHERE p.is_member AND p._stub IS NULL AND p.name IS NOT NULL
RETURN p {.person_id, .name, .country, .group, .group_name, .party, .party_name,
          .group_codes, .group_names, .group_starts, .group_ends,
          .party_codes, .party_names, .party_starts, .party_ends,
          .mandate_terms, .mandate_starts, .mandate_ends, .is_member} AS person
"""
#: What the plenary did since a day: sittings, debates, speeches and roll calls.
_ACTIVITY = """
MATCH (d:Debate) WHERE d.kind = $debate AND d.sitting_date >= $since
WITH count(d) AS debates, count(DISTINCT d.sitting_date) AS sittings,
     max(d.sitting_date) AS last_sitting
CALL { MATCH (s:Speech) WHERE s.sitting_date >= $since AND s.kind <> 'chair'
       RETURN count(s) AS speeches }
CALL { MATCH (v:ParliamentVote) WHERE v.sitting_date >= $since
       RETURN count(v) AS votes, sum(CASE WHEN v.final THEN 1 ELSE 0 END) AS final_votes,
              sum(CASE WHEN v.final AND v.outcome = 'adopted' THEN 1 ELSE 0 END) AS adopted }
RETURN debates, sittings, last_sitting, speeches, votes, final_votes, adopted
"""
#: Roll calls on whole texts, newest first, with who voted how.
_FINAL_VOTES = """
MATCH (v:ParliamentVote) WHERE v.sitting_date > '' AND v.final
WITH v ORDER BY v.sitting_date DESC, v.voted_at DESC SKIP $offset LIMIT $limit
RETURN properties(v) AS vote, """ + _PROCEDURES.format(node="v") + """ AS procedures
ORDER BY v.sitting_date DESC, v.voted_at DESC
"""
_FINAL_VOTES_TOTAL = "MATCH (v:ParliamentVote) WHERE v.final RETURN count(v) AS n"


#: Answers that change only when the loader runs: (when, what), by name.
_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_SECONDS = 600


def _cached(name: str, compute):
    """`compute()`'s answer, kept for ten minutes in this process."""
    now = time.monotonic()
    hit = _CACHE.get(name)
    if hit is not None and now - hit[0] < _CACHE_SECONDS:
        return hit[1]
    value = compute()
    _CACHE[name] = (now, value)
    return value


class GraphParliamentSource:
    """Reads the plenary from Neo4j. Rows are the nodes' properties: what a
    reader is shown of them is src/api/parliament_texts.py's business."""

    def __init__(self, neo4j_client: Neo4jClient) -> None:
        self._neo4j = neo4j_client

    def _rows(self, query: str, **params: Any) -> list[dict]:
        with self._neo4j.session() as session:
            return session.run(query, debate=DEBATE_KIND, **params).data()

    def _one(self, query: str, **params: Any) -> dict | None:
        return next(iter(self._rows(query, **params)), None)

    def politician(self, person_id: str) -> dict | None:
        """A politician with how much they said and in how many debates."""
        return self._one(_PERSON, id=person_id)

    def office_holders(self) -> list[str]:
        """The ids of everyone who has been a member or held an office."""
        return [row["person"]["person_id"] for row in self._rows(_EVERYONE)
                if holds_office(row["person"])]

    def speeches_of(self, person_id: str, limit: int, offset: int) -> list[dict]:
        """Their speeches, written statements and explanations, newest first."""
        return self._rows(_PERSON_SPEECHES, id=person_id, limit=limit, offset=offset)

    def debates_of(self, person_id: str, limit: int, offset: int) -> list[dict]:
        """The debates they spoke in, newest first."""
        return self._rows(_PERSON_DEBATES, id=person_id, limit=limit, offset=offset)

    def votes_of(self, person_id: str, final: bool, limit: int, offset: int) -> list[dict]:
        """Their roll-call votes, newest first; `final` for whole texts only."""
        return self._rows(_PERSON_VOTES, id=person_id, final=final, limit=limit, offset=offset)

    def debates(self, limit: int, offset: int) -> tuple[int, list[dict]]:
        """How many debates there are, and a page of them, newest first."""
        total = self._one(_DEBATES_TOTAL) or {"n": 0}
        return total["n"], self._rows(_DEBATES, limit=limit, offset=offset)

    def debate(self, debate_id: str) -> dict | None:
        """One debate, who spoke in it, and the votes on its procedures."""
        row = self._one(_DEBATE, id=debate_id)
        if row is None:
            return None
        return {**row, "spoke": self._rows(_DEBATE_SPEAKERS, id=debate_id),
                "votes": self._rows(_DEBATE_VOTES, id=debate_id)}

    def debate_titles(self, debate_ids: list[str]) -> dict[str, dict]:
        """Those debates by id, with their titles in every language held."""
        return {row["debate"]["debate_id"]: row["debate"]
                for row in self._rows(_DEBATES_BY_ID, ids=debate_ids)}

    def speeches_in(self, debate_id: str, limit: int, offset: int) -> list[dict]:
        """What was said in a debate, in order."""
        return self._rows(_DEBATE_SPEECHES, id=debate_id, limit=limit, offset=offset)

    def members(self) -> list[dict]:
        """Every member of the Parliament there has been since 2019, with the
        histories of their mandates, groups and parties. Kept for ten minutes:
        the loader adds sittings every three hours, and every Parliament page
        starts from this list."""
        return _cached("members", lambda: [row["person"] for row in self._rows(_MEMBERS)])

    def activity(self, since: str) -> dict[str, Any]:
        """What the plenary did since a day (counting every speech since then
        is the slow part, so kept for ten minutes too)."""
        return _cached(f"activity:{since}", lambda: self._one(_ACTIVITY, since=since) or {})

    def final_votes(self, limit: int, offset: int) -> tuple[int, list[dict]]:
        """How many roll calls on whole texts there are, and a page of them,
        newest first, with their voters and procedures."""
        total = self._one(_FINAL_VOTES_TOTAL) or {"n": 0}
        return total["n"], self._rows(_FINAL_VOTES, limit=limit, offset=offset)

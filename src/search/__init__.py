"""One search over every store.

The graph and the statistics database answer with their own engines, data
stories with theirs in fontem-community-api, and every match is scored on one
scale (scoring.py), so a data set, a company and a regulation can be put in
one order. There is no copy of the graph to keep in step: what only Virtuoso
holds — an act's titles, Wikidata's names — is written onto the nodes it
names (src/etl/mirror_names.py).
"""

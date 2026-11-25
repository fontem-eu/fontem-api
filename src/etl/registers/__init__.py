"""National company registers, one ETL per country (Zucman Z2, gitops#767).

``common`` holds what every country shares: reading a FollowTheMoney export,
the download cache, the per-entity state that keeps a monthly run from
re-resolving and re-emitting what did not change. Each country's module
(``lv`` ...) holds what only that register does.
"""

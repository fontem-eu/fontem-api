# edgar-gmr-etl conventions

See also: [/config/repos/CLAUDE.md](/config/repos/CLAUDE.md) for workspace-wide rules.

## Full gate (this repo)
```
pytest          # all unit tests must pass
pylint src tests  # must be clean (or pre-existing score must not regress)
```
Both must pass. Fix failures before committing.

## Clean repo
`git status` must show `nothing to commit, working tree clean` when done.

## ETL guidelines (owner, 2026-12-16, verbatim)
> prefer bulk, prefer caching to avoid refetch, keep a small representative sample in the shared environment, add data quality assertions, prefer extracting and loading into the graph all properties that might have the slightest relevancy, add the dataset to the catalogue, add freshness checks to uptime kuma, be sure to add a cronjob that keeps the data fresh.

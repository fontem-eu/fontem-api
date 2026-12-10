# Ownership model

Who owns, controls, directs and groups a company, in the graph and on the
company page's Ownership tab. One vocabulary for every source, so that
the Netherlands' AFM, Germany's BaFin or the next national register lands
in the same shape as France's AMF and Latvia's register, and shows up on
the page without new UI.

## Edges

| Edge | From → to | Meaning |
|---|---|---|
| `OWNS` | Company, InvestmentFund or Person → Company | holds shares (a stake) |
| `DIRECTS` | Person → Company | sits on the board or in management |
| `DIRECTOR_OF` | Company → Company | a legal entity holds a board seat |
| `CONTROLS` | Company → Company | control not stated as shares (agreements, appointment rights) |
| `SUBSIDIARY_OF` | Company → Company | accounting consolidation (GLEIF Level 2) |

One edge per (holder, type, company): the sink `MERGE`s, so a new reading of
the same pair updates it.

## Properties a new source writes

`OWNS`:

| Property | Type | Meaning |
|---|---|---|
| `source_dataset` | string, required | who states it (`amf-bdif`, `lv_business_register`, …) |
| `pct_capital` | number 0–100 | share of the capital |
| `pct_votes` | number 0–100 | share of the voting rights |
| `shares` | number | shares held |
| `votes` | number | voting rights held |
| `shares_value`, `shares_currency` | string | nominal value of the holding, where a register gives no count |
| `role` | string | the source's own word (`OWNER`, `MEMBER`, …) |
| `valid_from`, `valid_to` | date | when the holding began / ended, if known |
| `as_of` | date | when the figures were stated (a declaration's date) |
| `current` | boolean | the source still states it |
| `notice` | string | the source's reference for the statement (AMF: the notice number) |

`DIRECTS` / `DIRECTOR_OF`: `source_dataset`, `role`, `valid_from`, `valid_to`,
`current`.

`SUBSIDIARY_OF`: `consolidation_type` (`direct` / `ultimate`).

Nodes a source mints for a holder it cannot resolve: a `:Company` (name,
country) or a `:Person` (`gmr_id`, `name`, `source_dataset`; first and last
names, nationality and country where given).

## What each source writes today

| | AMF (`src/amf/graph.py`) | Registers via FtM (`registers.lv`, `load_ftm`) | GLEIF |
|---|---|---|---|
| Edge | `OWNS` | `OWNS`, `DIRECTS`, `DIRECTOR_OF`, `CONTROLS` | `SUBSIDIARY_OF` |
| Stake | `pct_capital`, `pct_votes` | `percentage` (rare) | – |
| Counts | `shares`, `votes` | `shares_count`, `shares_value`, `shares_currency` | – |
| Dates | `as_of`; `valid_to` when a stake falls to zero | `valid_from`, `valid_to` | – |
| `current` | yes | on `DIRECTS`; derive `valid_to IS NULL` | – |
| `source_dataset` | `amf-bdif` | the register's dataset | none (it is GLEIF) |

The registers predate this vocabulary. Readers take both spellings, as
`src/data/graph/company_ownership.py` does:

    pct_capital = coalesce(r.pct_capital, r.percentage)
    shares      = coalesce(r.shares, r.shares_count)
    current     = coalesce(r.current, r.valid_to IS NULL)

A loader renaming its properties would also have to remove the old ones
(the sink's `SET r += props` keeps them), so the registers keep theirs
until there is a reason to re-emit them.

## History: declared changes

The graph holds each holder's latest stake. The statements behind it (a
threshold notice per crossing) stay in the stats store, in the source's own
schema (`amf.*`). `src/data/ownership_declared.py` turns each source's
schema into one row shape: dataset, notice, date, declarant, holder,
direction, thresholds, applies_to, pct_capital, pct_votes, shares, votes,
url. A company's rows are found by its listings' ISINs, or by the notices
its `OWNS` edges cite. A new source adds one `Source` entry (its SQL and
its row shaper).

## Reading a company

`GET /companies/{gmr_id}/ownership` reads the company's identity class (its
`SAME_AS` twins) as one company and returns owners, holdings, directors,
board_seats, group (parents, subsidiaries), declared_changes and sources,
in the vocabulary above. The web Ownership tab renders exactly that.

## Things the model does not settle yet

- **Event-based sources keep a holder's last declaration.** AMF holders file
  only when they cross a threshold, so a holder that stopped declaring
  (sold below 5 %, merged) keeps its last stake with its `as_of` date. Show
  the date; do not sum stakes.
- **One person in two registers is two `:Person` nodes.** People are keyed
  per dataset (`gmr_id = uuid5(dataset, id)`); there is no person matching.
- **GLEIF edges carry no source or dates.**

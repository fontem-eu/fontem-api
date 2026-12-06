-- The thin lexical search table, and the trigger that keeps it in step.
--
-- Why it exists. search.entity_embeddings carries everything a result needs,
-- the 1024-dim vector included: 2.3 KB a row on average, three rows to a
-- page, 36 GB of heap on prod. The lexical branch of /search/results has to
-- score every row whose name matches before it can keep the best 100, and a
-- common word matches tens of thousands of them ("group" 63k, "management"
-- 62k) — one page read each. Cold, that was 1.4–1.8 s for the lexical branch
-- alone, 2–4.7 s per query on prod, and the 5 s statement timeout (a 504)
-- in testing and staging. Warm, the same query takes a tenth of a second.
--
-- search.entity_lex holds only what the lexical branch reads: the two name
-- vectors, the filter columns, and the rank the nightly job writes
-- (src/etl/search_rank.py). About 250 bytes a row, 2–3 GB on prod, small
-- enough to stay in memory. The vector branch keeps using the HNSW index
-- on the big table; the 20 rows a page shows are read from it by key.
--
-- Who writes what:
--   * the trigger below copies the name and filter columns on every insert,
--     update and delete the embedding sink makes — the sink is unchanged;
--   * the rank job backfills rows that existed before the trigger, builds
--     the GIN indexes, then writes importance / member_importance /
--     cluster_id; the trigger never touches those three.
--
-- Run by the fontem-api chart's search-migrate PreSync hook when
-- searchMigrate.lex is on, and by the tests. Everything is idempotent, and
-- nothing happens before the sink has created search.entity_embeddings.

SET lock_timeout = '60s';

-- The sink creates it too; here so the functions below have somewhere to
-- live on a database the sink has not reached yet.
CREATE SCHEMA IF NOT EXISTS search;

DO $lex$
BEGIN
    IF to_regclass('search.entity_embeddings') IS NULL THEN
        RAISE NOTICE 'search.entity_embeddings absent - the embedding sink has not created it yet; nothing to do';
        RETURN;
    END IF;

    CREATE TABLE IF NOT EXISTS search.entity_lex (
        entity_type       text        NOT NULL,
        entity_id         text        NOT NULL,
        name_lex          tsvector    NOT NULL,
        name_lex_i18n     tsvector,
        country           text,
        event_date        date,
        nuts              text,
        sector            text,
        -- Contracts are ranked by value, read once here rather than from
        -- the big table's jsonb every night.
        value_eur         double precision,
        -- Written by the rank job. importance is the entity's cluster's
        -- (the same for every record of one real-world entity),
        -- member_importance its own, which picks the record a cluster is
        -- shown by; cluster_id groups the records SAME_AS joins.
        importance        real        NOT NULL DEFAULT 0,
        member_importance real        NOT NULL DEFAULT 0,
        cluster_id        text,
        -- Records that are one result without a SAME_AS between them: a
        -- contract published again under the same title by the same buyer
        -- (one :Contract per notice). NULL for everything else.
        dedupe_key        text,
        PRIMARY KEY (entity_type, entity_id)
    ) WITH (fillfactor = 70);

    -- Room on every page for the nightly rank update to rewrite a row in
    -- place. The rank columns are in no index, so with space on the page an
    -- update is HOT: no new entries in the two GIN indexes. Packed full, the
    -- first ranking of the shared database (1M rows) spent its time
    -- rewriting index entries for names that had not changed.
    -- Pages written from now on; a table filled before this keeps its
    -- packing until it is rewritten. Set only where it is not: ALTER TABLE
    -- waits for the lock an autovacuum holds, and the wait cancels the
    -- vacuum -- on every release that runs this.
    IF NOT EXISTS (SELECT 1 FROM pg_class
                    WHERE oid = to_regclass('search.entity_lex')
                      AND 'fillfactor=70' = ANY (coalesce(reloptions, '{}'))) THEN
        ALTER TABLE search.entity_lex SET (fillfactor = 70);
    END IF;

    -- What the job has done, for the search router (is the table complete?)
    -- and for the monitor (how old are the ranks?).
    CREATE TABLE IF NOT EXISTS search.lex_state (
        key        text        PRIMARY KEY,
        value      jsonb       NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    );

    -- What a company's or a public body's result card says in figures:
    -- the contracts it won (a company) or awarded (a public body) and
    -- their value, counted the way its page counts them — every record
    -- SAME_AS joins, each contract once, the trusted value. Written by the
    -- rank job (search_rank.figures); the router reads the rows a page
    -- shows by key. Absent where an entity has no contracts.
    CREATE TABLE IF NOT EXISTS search.entity_figures (
        entity_type text             NOT NULL,
        entity_id   text             NOT NULL,
        contracts   integer          NOT NULL,
        value_eur   double precision NOT NULL,
        PRIMARY KEY (entity_type, entity_id)
    );
END $lex$;

-- pg_prewarm, for the rank job to pull the thin table and its indexes into
-- memory after each run (search_rank.prewarm). The table is only fast while
-- cached: a common word's matches are scattered, about a page each, so cold
-- reads cost what they cost on the big table. Optional — where the
-- extension is not installed the job skips the step.
DO $ext$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_prewarm') THEN
        CREATE EXTENSION IF NOT EXISTS pg_prewarm;
    END IF;
END $ext$;

-- A contract's value from the sink's meta. Numbers only: a malformed value
-- is no value, not a failed write.
CREATE OR REPLACE FUNCTION search.value_eur_of(meta jsonb)
RETURNS double precision
LANGUAGE sql IMMUTABLE AS $fn$
    SELECT CASE WHEN jsonb_typeof(meta -> 'value_eur') = 'number'
                THEN (meta ->> 'value_eur')::double precision END
$fn$;

-- See entity_lex.dedupe_key.
CREATE OR REPLACE FUNCTION search.dedupe_key_of(entity_type text, name_lex tsvector, meta jsonb)
RETURNS text
LANGUAGE sql IMMUTABLE AS $fn$
    SELECT CASE WHEN entity_type = 'contract'
                THEN 'contract:' || md5(name_lex::text || '|' || coalesce(meta ->> 'authority_id', ''))
           END
$fn$;

CREATE OR REPLACE FUNCTION search.entity_lex_sync()
RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM search.entity_lex
         WHERE entity_type = OLD.entity_type AND entity_id = OLD.entity_id;
        RETURN OLD;
    END IF;
    INSERT INTO search.entity_lex AS l
        (entity_type, entity_id, name_lex, name_lex_i18n,
         country, event_date, nuts, sector, value_eur, dedupe_key)
    VALUES
        (NEW.entity_type, NEW.entity_id, NEW.name_lex, NEW.name_lex_i18n,
         NEW.country, NEW.event_date, NEW.nuts, NEW.sector,
         search.value_eur_of(NEW.meta),
         search.dedupe_key_of(NEW.entity_type, NEW.name_lex, NEW.meta))
    ON CONFLICT (entity_type, entity_id) DO UPDATE SET
        name_lex      = EXCLUDED.name_lex,
        name_lex_i18n = EXCLUDED.name_lex_i18n,
        country       = EXCLUDED.country,
        event_date    = EXCLUDED.event_date,
        -- The sink knows no region for a company; the rank job writes the
        -- one the graph has (LOCATED_IN), and a company update must not
        -- wipe it until the next run.
        nuts          = coalesce(EXCLUDED.nuts, l.nuts),
        sector        = EXCLUDED.sector,
        value_eur     = EXCLUDED.value_eur,
        dedupe_key    = EXCLUDED.dedupe_key;
    RETURN NEW;
END
$fn$;

-- Created once, not replaced on every sync: creating a trigger takes a lock
-- that waits for the sink's writes, and the function above is where any
-- change goes. The column list covers all three of the sink's write paths
-- (the upsert, the i18n-name update, the metadata touch).
DO $trg$
BEGIN
    -- to_regclass, not ::regclass: before the sink has created the big
    -- table the cast would fail the whole migration instead of skipping.
    IF to_regclass('search.entity_lex') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgname = 'entity_lex_sync'
           AND tgrelid = to_regclass('search.entity_embeddings')
    ) THEN
        CREATE TRIGGER entity_lex_sync
            AFTER INSERT OR DELETE OR UPDATE OF
                name_lex, name_lex_i18n, country, event_date, nuts, sector, meta
            ON search.entity_embeddings
            FOR EACH ROW EXECUTE FUNCTION search.entity_lex_sync();
    END IF;
END $trg$;

-- Initial schema: catalog, ingest queue and worker registry.
-- See docs/architecture.md, "Data model", and decisions D19, D23 and D39.

CREATE EXTENSION IF NOT EXISTS postgis;

-- One row per running ingest worker process. For liveness and monitoring only:
-- ownership of a sheet is the session advisory lock on its id (D39), never a
-- row here. A regular table, not UNLOGGED, because sheet.claimed_by needs a
-- foreign key to it.
CREATE TABLE worker (
    id           uuid PRIMARY KEY,  -- also the session's application_name
    hostname     text NOT NULL,
    os_pid       integer NOT NULL,
    code_version text NOT NULL,
    backend_pid  integer NOT NULL,  -- what the reaper passes to pg_terminate_backend
    started_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),  -- heartbeat; written only while the child reports progress
    phase        text NOT NULL DEFAULT 'idle'
                 CHECK (phase IN ('idle', 'downloading', 'converting', 'publishing')),
    progress     double precision CHECK (progress BETWEEN 0 AND 1)
);

-- One orthophoto sheet as advertised by the WFS index, and its pipeline state.
-- Also the ingest queue (D19). Column names follow GUGiK's field names so rows
-- stay traceable to the WFS.
CREATE TABLE sheet (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    source             text NOT NULL CHECK (source IN ('orto', 'true_orto')),
    layer              text NOT NULL,  -- the per-year WFS layer that produced the row
    godlo              text NOT NULL,
    url_do_pobrania    text NOT NULL,

    akt_rok            smallint,
    akt_data           date,
    dt_pzgik           date,
    piksel             double precision,
    kolor              text,
    zrodlo_danych      text,
    uklad_xy           text,
    modul_archiwizacji text,
    nr_zglosz          text,
    czy_ark_wypelniony boolean,
    wlk_pliku_mb       integer,

    -- Outline from the index; known before download.
    geom_index         geometry(Polygon, 4326) NOT NULL,
    -- Work still to do on the sheet. Independent of whether a COG is published:
    -- a sheet being reprocessed is 'pending' or 'running' while its previous COG
    -- keeps serving (D42).
    status             text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'running', 'ready', 'failed', 'skipped')),
    -- Incremented in the claim transaction, so a sheet that crashes its worker
    -- still reaches the retry limit (D11).
    attempts           integer NOT NULL DEFAULT 0,
    last_error         text,
    -- Earliest time a 'pending' sheet may be claimed again after a transient
    -- failure; NULL means now (D11).
    next_attempt_at    timestamptz,
    -- For display and the finishing UPDATE's "claimed_by = me" check (D39).
    claimed_by         uuid REFERENCES worker (id) ON DELETE SET NULL,

    -- The published COG. Swapped together by the finishing UPDATE and never
    -- cleared by reprocessing, so tiles keep serving the old output until the
    -- new one replaces it (D42). Tile candidates select processed_at IS NOT NULL.
    local_path         text,  -- unique per attempt, never overwritten (D39)
    output_bytes       bigint,
    -- Valid-data polygon from the COG's alpha band.
    geom_footprint     geometry(MultiPolygon, 4326),
    profile_version    text,  -- the COG settings that produced it (D10)
    -- ETag input (D33): set once per conversion, never touched by sync.
    processed_at       timestamptz,
    CONSTRAINT sheet_published_together CHECK (
        num_nulls(local_path, output_bytes, geom_footprint, profile_version, processed_at)
            IN (0, 5)
    ),

    first_seen_at      timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

-- The natural key is the download URL (D50). It was unique across all 1,365,720
-- features of a full sweep; (source, layer, godlo, dt_pzgik) wasn't, and no
-- combination of the other attributes is: 168 pairs differ only in the URL and
-- are different files.
CREATE UNIQUE INDEX ix_sheet_natural_key ON sheet (url_do_pobrania);
CREATE INDEX ix_sheet_status ON sheet (status);
CREATE INDEX ix_sheet_claimed_by ON sheet (claimed_by);
CREATE INDEX ix_sheet_geom_index ON sheet USING gist (geom_index);
CREATE INDEX ix_sheet_geom_footprint ON sheet USING gist (geom_footprint);

-- One row per execution of a sheet: who ran it, how it ended, and what it cost
-- (D48). Inserted in the claim transaction, closed by the worker when the job
-- ends, or by the reaper when the worker can't. History: it outlives the
-- worker row, so worker_id has no foreign key. The metric columns are NULL for
-- phases the attempt never reached.
CREATE TABLE attempt (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sheet_id          bigint NOT NULL REFERENCES sheet (id),
    worker_id         uuid NOT NULL,
    hostname          text NOT NULL,
    code_version      text NOT NULL,
    profile_version   text NOT NULL,
    started_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    -- NULL while running. D11's classes, plus how a run ended without a verdict:
    -- shutdown (a stop signal, not counted), died (session gone, closed by the
    -- reaper), reaped (heartbeat stale, terminated by the reaper).
    outcome           text CHECK (outcome IN ('ready', 'skipped', 'transient', 'permanent',
                                              'rate_limited', 'shutdown', 'died', 'reaped')),
    error             text,

    -- Download (Ingest step 2).
    source_bytes      bigint,
    http_status       smallint,  -- of the last response
    first_byte_s      double precision,
    max_read_gap_s    double precision,  -- longest pause between two reads
    resumes           smallint,
    download_s        double precision,
    -- Processing, seconds per step (3-6), and what they produced.
    grayscale_s       double precision,
    collar_s          double precision,
    collar_fraction   double precision,
    convert_s         double precision,
    footprint_s       double precision,
    zoom              smallint,
    output_megapixels double precision,
    output_bytes      bigint,
    -- The child's own usage, from os.wait4, so known even when it was killed.
    peak_rss_mb       integer,
    cpu_s             double precision,

    CONSTRAINT attempt_closed_together CHECK ((outcome IS NULL) = (finished_at IS NULL))
);

CREATE INDEX ix_attempt_sheet ON attempt (sheet_id);
CREATE INDEX ix_attempt_started_at ON attempt (started_at);
-- The reaper closes a dead worker's open attempt; few rows are ever open.
CREATE INDEX ix_attempt_open ON attempt (worker_id) WHERE outcome IS NULL;

-- Highest dt_pzgik already synced per WFS layer, the way tt_orto_wfs_bot's
-- last_date_{year}.txt files work.
CREATE TABLE layer_watermark (
    layer          text PRIMARY KEY,
    source         text NOT NULL CHECK (source IN ('orto', 'true_orto')),
    dt_pzgik       date,
    last_synced_at timestamptz
);

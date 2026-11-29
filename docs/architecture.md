# Architecture

## Status of this document

A working design doc. The decision tables at the bottom are the live part — flip
`Open` to `Decided` and record the answer as you settle each one. Decisions are
referenced by ID (`D1`, `D2`, …) elsewhere in this file.

Related: [`cogs_settings_investigation.md`](cogs_settings_investigation.md) for COG
encoding, [`titiler_notes.md`](titiler_notes.md) for the mosaic/serving side.

## What the app does

1. Periodically reads the GUGiK WFS indexes ("skorowidze") to learn which
   orthophoto sheets exist.
2. Downloads selected sheets and converts them to Web-Mercator COGs.
3. Serves them as XYZ raster tiles via TiTiler.

Two roles that must not share a process: **serving** is latency-sensitive and
cheap, **ingest** is a 16-minute CPU- and disk-bound batch job.

## Runtime shape

One build and one shared PostGIS. The build is the `ortopol` wheel plus its
hash-locked dependencies from `uv.lock`; every process runs that same release. On the
API's VM everything runs natively under systemd, with no container runtime: the app
as the `ortopol` user from `/opt/ortopol/current`, PostgreSQL 18 and PostGIS 3.6 from
Ubuntu's packages (2026-11-28, see [`deploy/`](../deploy/README.md)). Two long-running
roles, plus three scheduled commands:

| Process | Command | Scale | Why |
|---|---|---|---|
| `api` | `ortopol serve` | 1 | uvicorn + TiTiler |
| `worker` | `ortopol worker` | one process per conversion slot | Each process converts one sheet at a time; CPU parallelism comes from running more processes |
| catalog sync | `ortopol sync`, from a systemd timer | weekly (D14) | WFS sync |
| reaper | `ortopol reap`, from a systemd timer | every minute | Terminates hung workers' sessions, removes dead workers' rows (D39) |
| housekeeping | `ortopol gc`, from a systemd timer | daily | Deletes replaced and orphaned COGs, and scratch left by dead workers on its machine, which each worker start also sweeps |

There's no job library (D19). The database is the queue: workers claim sheets from
`sheet` directly. The same worker runs as one or two processes on the API's VM in
steady state, or as a fleet of spot machines for the initial load. A worker owns a
sheet through a session advisory lock and reports progress to a `worker` table
(D39, see [Claiming](#claiming)). Fleet workers connect to Postgres directly (D41)
and download without a cap until GUGiK pushes back (D40).

The scheduled commands take a Postgres advisory lock (`pg_try_advisory_lock`) and
exit if it's already held. Without a job library, nothing else stops a manual
`ortopol sync` from overlapping the scheduled one. These locks use the two-integer
keyspace, `(NAMESPACE, LockKey.X)` in `db/locks.py`, which never collides with the
single-`bigint` keyspace that sheet claims use.

`ortopol migrate` applies schema migrations before a deploy starts the other
processes (D23).

## Module structure

```
src/ortopol/
├── cli.py                  # serve | migrate | worker | sync | reap | reprocess | gc
├── config.py               # ORTOPOL_* settings
├── zoom.py                 # target_zoom, band_limit, MAX_ZOOM: shared by converter and ranking (D9, D26)
├── httputil.py             # User-Agent, Retry-After parsing
├── db/
│   ├── connect.py          # API pool; single connections for worker, reaper, CLI
│   ├── models.py           # row dataclasses: Sheet, Worker, LayerWatermark
│   ├── geometry.py         # PostGIS geometry → shapely loaders
│   ├── locks.py            # advisory lock keyspaces
│   ├── migrate.py          # in-repo migration runner
│   └── migrations/         # NNNN_name.sql, the schema itself
├── catalog/
│   ├── wfs.py              # GetCapabilities, hits, sorted paged GetFeature, GML → SheetRecord
│   └── sync.py             # upsert catalog from parsed pages, advance watermark
├── worker.py               # parent: claim → run child → publish loop, heartbeat (D39)
├── reaper.py               # terminate hung sessions, delete dead workers' rows (D39)
├── housekeeping.py         # gc: replaced and orphaned COGs, stale .partial files, scratch
├── processing/
│   ├── run.py              # child entry point: download → convert → footprint, JSON progress on stdout
│   ├── download.py         # streaming httpx2 → tmp_dir, Range resume, no HEAD
│   ├── failures.py         # Transient / Permanent / RateLimited, for D11
│   ├── grayscale.py        # single-band → 3-band intermediate (Ingest step 3)
│   ├── collar.py           # streamed collar mask → .msk sidecar (D46)
│   ├── cog.py              # creation options, profile_version, to_cog (COG driver), validate_cog
│   ├── footprint.py        # valid-data polygon from the alpha band
│   └── storage.py          # path layout, atomic rename, disk guard
└── api/
    ├── app.py, health.py   # exist
    ├── deps.py             # settings, db session
    ├── tiles.py            # /tiles, tilejson, /point: candidates → rank → footprint walk → ETag → mosaic; /overlay deferred (D38)
    └── catalog.py          # /sheets, /sheets/{id}, /status: operator-only (D35)
```

Build order that keeps you unblocked: `db/migrations` → `catalog/wfs` → `processing/cog`
→ `worker` → `api/tiles`.

## Data model

`sheet` is the source of truth and also the ingest queue (D19). Workers claim rows
from it directly, so there's no second job table to keep in sync. The claim query
has no priority order: which sheet goes first doesn't matter. Ownership is a session
advisory lock on the sheet `id`, not a column (D39); the columns below only record
it for display.

**Work and output are separate (D42).** `status` says what work is left to do.
The published COG is its own group of columns, set together by the finishing
`UPDATE` and never cleared by reprocessing, so a sheet that's being reconverted
keeps serving its previous COG until the new one replaces it. Tiles select on
`processed_at IS NOT NULL`, not on `status`.

The schema is [`db/migrations/0001_init.sql`](../src/ortopol/db/migrations/0001_init.sql),
and it's the authority if this section and the SQL disagree. Enum-like columns are
`text` with a CHECK constraint on the lowercase values. The natural key, which
sync upserts on, is `url_do_pobrania` (D50).

`sheet`: one row per sheet the WFS advertises. Column names follow GUGiK's field
names, so rows stay traceable to the WFS.

| Column | Type | Note |
|---|---|---|
| `id` | `bigint` identity | surrogate key; also the sheet's advisory lock key (D39) |
| `source` | `text` | `orto` \| `true_orto` |
| `layer` | `text` | the per-year WFS layer that produced the row, e.g. `gugik:SkorowidzOrtofomapy2024` |
| `godlo` | `text` | sheet identifier; not unique on its own (7,353 tie groups) |
| `url_do_pobrania` | `text` | download URL |
| `akt_rok`, `akt_data` | `smallint`, `date` | acquisition year and date. `akt_data` is what `as_of` and the rankings use |
| `dt_pzgik` | `date` | date added to the PZGIK register: the sync watermark (D43). A median of 320 days after `akt_data`, and up to decades |
| `piksel` | `double precision` | source ground pixel size in metres; sets the storage zoom (D26) |
| `kolor` | `text` | RGB, CIR or B/W; the first key of every ranking (D27) |
| `zrodlo_danych`, `uklad_xy`, `modul_archiwizacji`, `nr_zglosz` | `text` | carried from the index as-is. `uklad_xy` is the source CRS, which includes `ESRI:102173` |
| `czy_ark_wypelniony` | `boolean` | whether the sheet is fully filled; `NIE` for 42,777 rows (D25) |
| `wlk_pliku_mb` | `integer` | source size in MiB, rounded down (`Content-Length // 2**20` on every sheet sampled); empty for every true-ortho row |
| `geom_index` | `geometry(Polygon, 4326)` | outline from the index (`msGeometry`, a real polygon rather than a bbox); known before download |
| `status` | `text` | work left to do: `pending` \| `running` \| `ready` (nothing left) \| `failed` (gave up) \| `skipped` (nothing to publish, e.g. an all-collar sheet). Says nothing about whether a COG is published (D42) |
| `attempts`, `last_error` | `integer`, `text` | poison detection. `attempts` goes up in the claim transaction (D11, D39) |
| `next_attempt_at` | `timestamptz` | earliest claim time after a transient failure; NULL means now (D11) |
| `claimed_by` | `uuid` | FK to `worker.id`, `ON DELETE SET NULL`, set in the claim transaction. The finishing `UPDATE` checks it, so a worker that lost its claim updates nothing (D39) |
| `local_path`, `output_bytes` | `text`, `bigint` | **published output** (D42): the COG, at a path unique to the attempt that made it, relative to `data_dir`: `cog/{source}/{layer}/{godlo}_{sheet id}_{attempt id}.tif`, the layer without its `gugik:` prefix |
| `geom_footprint` | `geometry(MultiPolygon, 4326)` | **published output**: valid-data polygon, vectorised from the alpha band at ~1 m ground pixels, simplified by 1 px (D34). Answers `/point` and the overlay without COG reads |
| `profile_version` | `text` | **published output**: the COG settings that produced it; drives reprocessing (D10) |
| `processed_at` | `timestamptz` | **published output**, and the ETag input (D33). Set once per conversion by the finishing `UPDATE`, never touched by sync |
| `first_seen_at`, `updated_at` | `timestamptz` | bookkeeping. `updated_at` must never feed the ETag (D33) |

The five published-output columns are all NULL or all set (CHECK
`sheet_published_together`).

Indexes: the natural key `url_do_pobrania`, unique (D50); `status`; `claimed_by`;
GiST on both geometries.

Two geometry columns because candidates must be queryable before any footprint
exists, and because bboxes over-select badly once you are actually serving tiles.

`worker` has one row per running worker process. It's for liveness and monitoring
only and never decides ownership (D39). It's a regular table, not `UNLOGGED`, because
`sheet.claimed_by` needs a foreign key to it. A worker's current sheet isn't stored
here: it's the `running` sheet whose `claimed_by` is that worker.

| Column | Type | Note |
|---|---|---|
| `id` | `uuid` | generated by the worker at start-up, also set as the session's `application_name` |
| `hostname`, `os_pid`, `code_version` | `text`, `integer`, `text` | which machine and build. `code_version` is the package version plus the git commit, e.g. `0.1.0+g1a2b3c4` |
| `backend_pid` | `integer` | the worker's Postgres backend; what the reaper terminates |
| `started_at`, `last_seen_at` | `timestamptz` | `last_seen_at` is the heartbeat: during a job, written by the parent only while its child reports progress; between jobs, on each poll for work |
| `phase`, `progress` | `text`, `double precision` | `idle` \| `downloading` \| `converting` \| `publishing`; `phase` is what D40's download cap counts; `progress` is 0..1 |

`attempt` has one row per execution of a sheet: who ran it, how it ended and
what it cost (D48). It's history, so it outlives the `worker` row, and
`worker_id` has no foreign key. The parent inserts it in the claim transaction
and closes it when the job ends; when the worker can't, the reaper does. Metric
columns stay NULL for phases an attempt never reached. A CHECK keeps `outcome`
and `finished_at` set or NULL together, NULL meaning still running.

| Column | Type | Note |
|---|---|---|
| `id`, `sheet_id` | `bigint` | `sheet_id` references `sheet` |
| `worker_id`, `hostname`, `code_version`, `profile_version` | `uuid`, `text` ×3 | which worker, machine, build and COG settings |
| `started_at`, `finished_at` | `timestamptz` | `finished_at` for `died` is the worker's last heartbeat, the best estimate of when it died |
| `outcome` | `text` | NULL while running, then D11's classes: `ready` \| `skipped` \| `transient` \| `permanent` \| `rate_limited`; or how a run ended without a verdict: `shutdown` (a stop signal) \| `died` (session gone) \| `reaped` (heartbeat stale) |
| `error` | `text` | every attempt's error, where `sheet.last_error` keeps only the latest |
| `source_bytes`, `http_status`, `first_byte_s`, `max_read_gap_s`, `resumes`, `download_s` | | the download: what GUGiK sent, how slowly it started, its longest pause between reads, `Range` resumes used. The data for D40 and the timeouts |
| `grayscale_s`, `collar_s`, `collar_fraction`, `convert_s`, `footprint_s` | `double precision` | seconds per Ingest step 3–6, and the share of the sheet masked as collar |
| `zoom`, `output_megapixels`, `output_bytes` | | what was produced. Cost scales with output megapixels (0.39 CPU-s each in the PoC), so this is what capacity estimates divide by |
| `peak_rss_mb`, `cpu_s` | `integer`, `double precision` | the child's own peak memory and CPU, from `os.wait4`, so known even when it was killed (measured: a SIGKILLed child reported its 508 MB and 1.52 s) |

Indexes: `sheet_id`; `started_at`, for time-window aggregates; and `worker_id`
where `outcome IS NULL`, for the reaper. Size: ~1.4 M sheets × ~1.2 attempts ×
~300 bytes ≈ 0.5 GB, an estimate, so it's kept indefinitely.

`layer_watermark`: the highest `dt_pzgik` synced per WFS layer, the way
`tt_orto_wfs_bot` keeps `last_date_{year}.txt`.

| Column | Type | Note |
|---|---|---|
| `layer` | `text` | primary key |
| `source` | `text` | `orto` \| `true_orto` |
| `dt_pzgik` | `date` | the watermark; the next incremental sync asks for rows after it |
| `last_synced_at` | `timestamptz` | when the layer was last synced |

`schema_migrations` belongs to the migration runner (D23): one row per applied file,
with its checksum.

## Pipeline

### 1. Catalog sync (`ortopol sync`, cron)

Both datasets, full national extent (D5, decided). Responses are parsed in memory
and not kept (D18); rebuilding the catalog is `ortopol sync --full`.

1. `GetCapabilities` on both endpoints → discover available layers.
2. For each layer, page `GetFeature` with `STARTINDEX`/`COUNT` and
   **`SORTBY=url_do_pobrania`**. Every request carries the CIR filter (D24).
3. Parse each page → upsert `sheet` rows on `url_do_pobrania` (D50).
4. Record the max `dt_pzgik` seen per layer as the watermark.
5. **Reconcile:** `RESULTTYPE=hits` per layer, with the same filter, against the
   layer's row count in `sheet`. If GUGiK has more, sweep that layer in full.

A layer with no watermark (the first run, or a new year appearing in
GetCapabilities) gets a full sweep. After that, runs filter on
**`dt_pzgik >= watermark`** (D43). `>=` rather than `>`, because `dt_pzgik` is a
date and a sheet registered later on the watermark's own day would otherwise be
missed; the upsert makes re-fetching that day harmless. This is the mechanism
`tt_orto_wfs_bot` uses (it persists `last_date_{year}.txt` per year and posts the
diff to Discord). `ortopol sync --full` sweeps everything. Rows that disappear from
the WFS are never looked for or removed (D44). A row seen again has its catalog
columns updated and nothing else: sync never touches `status`, `attempts` or the
published output, so it never re-queues a sheet (D49).

Full sweeps are slow because deep `STARTINDEX` pages are: the 124 k-feature 2015
layer took 17 minutes, against 4 minutes for the 55 k-feature 2013 layer. A weekly
incremental run is a few pages per layer.

### 2. Ingest (`ortopol worker`, per sheet)

**One task, not two.** Download and convert stay in a single job so the ~1.08 GB
source file's lifetime is bounded by the job. Splitting them lets downloads (~2 min)
outrun conversions (~16 min) and pile up unconverted sources until the disk fills.
A failed conversion re-downloads on retry — 2 minutes against a 16-minute job.

1. **Free space, before claiming.** The worker doesn't claim while `tmp_dir` has
   under ~15 GB free (`min_free_bytes`), or `data_dir` under 20 GiB
   (`min_free_data_bytes`, 2026-11-28). It waits and checks again on the next
   pass. Checked after the claim, a full disk would leave a sheet held that the
   worker can't start (2026-11-24). The `data_dir` floor covers the COGs being
   published (4 workers × ≤525 MB) plus room for the nightly backups and XFS,
   about 0.3% of the 7.5 TB volume.
2. Stream download to `tmp_dir`, then check it before converting (D45):
   - the bytes received equal `Content-Length`; a short download is transient (D11).
     The server answers `Range`, so a dropped connection resumes from where it
     stopped instead of starting over;
   - the file starts with a TIFF signature (`II*\0`, `MM\0*`, or BigTIFF's
     `II+\0`/`MM\0+`), which fails an HTML error page in milliseconds rather than
     deep inside GDAL;
   - `Content-Length // 2**20` equals `wlk_pliku_mb` when the index has it. A
     mismatch means the file behind the URL isn't the one indexed, so it's logged,
     not failed.

   A `404` is permanent; GUGiK sends it as `text/html` with an empty body.

   **No `HEAD`.** The `GET`'s own `Content-Length` is the size to check against;
   it matched the `HEAD`'s on all 35 sheets downloaded (D45).

   **Timeouts are generous, because GUGiK is sometimes slow to answer.** 60 s to
   connect, 120 s for the response headers and between any two reads. There's no
   limit on the whole download, which can take minutes at 1 GB. A read timeout or
   a dropped connection resumes with `Range` from the bytes already on disk, up
   to 3 times within the job, before the job fails as transient (D11). The read
   timeout has to stay under the 5-minute stuck rule: past that, the parent kills
   the child before the timeout can fire. Measured on one evening (2026-11-24,
   the same 56 URLs, all `200`): `HEAD` p50 0.19 s, max 0.46 s; first byte of a
   `GET` p50 0.12 s, max 0.50 s; longest pause between reads over 14 full
   downloads 0.65 s. That evening was fast, so these numbers show nothing about
   the slow periods. The timeouts are set from experience, not from them.
3. **Grayscale to RGB.** Single-band sources are rewritten as 3-band, the band
   duplicated, into a DEFLATE intermediate in `workdir`. Band count varies within
   B/W: 1957 and 2001 sheets store grey as three identical bands, 2003 ones are
   true single-band. One band plus `ADD_ALPHA` gives two, and the WebP driver
   refuses that ("doesn't support 2 bands"). Duplicating keeps one encoder and one
   output shape across the archive, and WebP spends little on flat chroma. The
   intermediate is lossless so the WebP step stays the only lossy generation. It
   runs first so that steps 4 and 5 both see the file actually converted.
   Measured on a synthetic sheet at the archive's largest size (43,907 × 47,440):
   14 s, 622 MB peak with `GDAL_CACHEMAX=512`.
4. **Collar mask.** GUGiK's sheets carry `nodata` unset and an all-valid mask, so
   their unfilled border is treated as imagery. `ADD_ALPHA` only makes transparent
   what the *reprojection* leaves empty. Measured in the PoC: 24.7% of a digital
   sheet was pure black and came through opaque. The fill colour depends on the
   source. Digital sheets fill with black. Scanned analogue sheets fill with
   white: six B/W sheets checked were 0.00% near-black and the unfilled ones were
   71–96% pure white, so a black-only rule leaves 63.3% of the output opaque white.
   Nothing in the catalog says which to expect, so both rules run:
   - **flat:** every band ≤ 8 (dark), or every band ≥ 250 (bright);
   - **edge-connected along a straight run:** flat all the way from the left or
     right edge of its row, or from the top or bottom edge of its column. Snow,
     bright roofs and dark shadows are flat too, but don't reach an edge along a
     line. On one B/W sheet, 82.1% of pixels were near-white but only 73.7% were
     reachable from an edge;
   - **islands** (2026-11-29): noise in the fill breaks the runs and leaves
     specks of fill opaque, cut off from the imagery. On the one B/W sheet in
     the MVP list (M-34-87-B-d-1, a partial 1995 scan) that was 16,791 specks,
     mostly single pixels, drawn as white dots over whatever lies beneath. Its
     footprint became 12,220 parts, and the tile walk took 3.2 s per tile. A
     second pass also records each row's opaque runs; a third joins them into
     8-connected areas and clears each one of at most 4,096 px where at least
     half the pixels are within 32 levels of a fill. GDAL's polygonize was
     tried first and rejected: 28 s and a 1.7 GB block cache on a 2,083 Mpx
     mask, and over 200 s with the cache capped at 256 MB. Of the 24 scanned MVP sheets, 20
     had such islands (up to 1,440 px: near-white lines along a sheet's edge,
     grey specks at the frame). The colour test keeps real slivers: four
     near-empty 2010 sheets keep a corner of imagery a few thousand pixels big
     at values around 100;
   - the union of the dark and bright results is written as a `.msk` sidecar
     (`GDAL_TIFF_INTERNAL_MASK=FALSE`), which the COG driver turns into the alpha
     band. The PoC's sidecar was 0.3 MB for a 160 Mpx sheet. A sheet with nothing
     masked gets no sidecar.

   **Streamed, not whole-sheet.** The PoC's `write_collar_mask` holds full-sheet
   boolean arrays: on a sheet of the archive's largest size (2,083 Mpx, the 0.05 m
   class) it peaked at **23 GB**. The PoC had only run it on sheets up to 160 Mpx.
   The worker computes the same thing in strips. Rows are local to a strip, and
   columns carry one row of state: downward in a first pass, which also writes the
   mask, then upward in a second pass that re-reads the source. Measured at full
   size: 457 MB peak with 512-row strips (56 s), 275 MB with 256-row strips
   (66 s), against the PoC's 23 GB (31 s). The masks were pixel-identical to the
   PoC's on that sheet and on all five real sheets the PoC masked (four 2001 B/W
   at 0.75 m, one 2022 digital at 0.05 m). `GDAL_CACHEMAX` must be set: with
   GDAL's default of 5% of RAM, the dirty mask blocks alone took the same run to
   2 GB on this 31 GB machine. With the island pass (2026-11-29), measured on a
   synthetic sheet of the same size on another machine: 759 MB and 90 s, against
   479 MB and 69 s for the two-pass version there. The runs and fill counts
   recorded in pass 2 cost most of the difference. Real sheets go higher: on the
   server, a 1,778 Mpx sheet (0.03 m) peaked at **876 MB** for the whole job
   (`wait4`), against 615 MB before the island pass, and its collar mask took
   112 s against 93 s.

   **Our own code, not GDAL's `nearblack`** (D46): `processing/collar.py`.
5. **Convert:** `rasterio.shutil.copy(..., driver="COG", ...)`. It's roughly 2× faster
   than `cog_translate`, uses less memory, and adds the alpha band without the
   `WarpedVRT` workaround. `BIGTIFF=IF_SAFER` is mandatory (4 GB temp-file trap).
   GDAL's "does not support creation option" warning is turned into an error. That
   warning is how a mistyped `WEBP_LEVEL` once went unnoticed: GDAL logs it and
   carries on with the default, a silent quality regression across the archive.
   `GDAL_NUM_THREADS=1` and `GDAL_CACHEMAX=512` in the child.

   **Then validate** (`cog.validate_cog`, 2026-11-26), from headers and one
   decoded block, so the cost doesn't grow with the sheet:
   - structure, rio-cogeo's `cog_validate` (IFDs before data and in order,
     internal sorted overviews, block offsets);
   - the profile we asked for: EPSG:3857, uint8, RGB plus alpha, WebP, 512 px
     blocks, the zoom's pixel size, aligned to the tile grid, and
     `zoom − 9` overviews (the driver gave exactly that count at every sheet
     size tried);
   - the last block decodes. Full resolution is written last, so this reads the
     end of the file.

   Any problem fails the job as **permanent**: the same source and settings give
   the same file, so a retry can't help. The point is a GDAL upgrade or a
   changed default that quietly writes something else. It stops at the first
   sheet and shows up in `/status`, instead of spreading across the archive.
   The WebP quality can't be checked; it isn't stored in the file.
6. Extract the valid-data footprint → `geom_footprint`. If it's empty, the sheet was
   all collar: `skipped`, with nothing to publish. Parts under 25 m² are dropped,
   and a footprint the reprojection to 4326 made invalid is repaired with
   `make_valid` (2026-11-29). Simplified edges aren't axis-aligned, so a vertex
   10⁻¹⁰ m from another part's edge in 3857 can land across it in 4326: seen on
   M-34-87-B-d-1.

   A sheet whose only imagery is under 25 m² is therefore `skipped`, on purpose
   (decided 2026-11-29): a sliver that small adds nothing worth a COG. Seen on
   N-33-69-A-a-3-2, a 2024 coastal sheet that is 99.99996% black fill with a
   1.87 m² wedge of sea in one corner. The old code would have published it as a
   2.3 MB COG with a 2 m² footprint, and a filled 2025 sheet covers that corner
   anyway.
7. **Publish.** The child moves the COG to a new path unique to this attempt
   (`storage.output_path`, under `data_dir`). It uses `os.replace` on one
   filesystem. Across volumes, which fails with `EXDEV`, it copies to
   `….partial`, fsyncs, then renames, so no reader sees a partial file. Then the
   parent's single `UPDATE` sets `status = 'ready'` and swaps in all five
   published-output columns (D42). Until that commit the file is unreferenced, so
   a job that dies in between leaves an orphan for GC, never a broken row. The
   previous COG, if any, is left for GC, which deletes files no row
   references a day after they were replaced ([Housekeeping](#4-housekeeping-ortopol-gc-cron)).

Steps 2–7's file work runs in a child process ([Child process](#child-process)),
so that a multi-GB copy across volumes never blocks the parent's loop. Every
database write belongs to the parent.

**Measured end to end on the archive's largest class** (2026-11-26, this dev
machine). The run used the real `ortopol worker` against live GUGiK, on
N-34-138-B-d-1-3 (2025, RGB, 0.05 m, 43,888 × 47,436 = 2,082 Mpx, 1.11 GB
source). It went `ready` on the first attempt in 24 min 25 s, with the child's
stdout timestamped by a pass-through wrapper:

| Step | Time | Notes |
|---|---:|---|
| download | 350 s | 3.2 MB/s that evening; first byte 0.18 s, longest pause between reads 0.70 s, no resumes |
| grayscale | 0.01 s | already RGB, nothing to do |
| collar mask | 69 s | a filled sheet: 9 pixels masked |
| convert | 1,045 s | z21, 2,645 output Mpx, 0.40 s CPU per output Mpx (the PoC's 0.39) |
| validate | ~0.1 s | `validate_cog`, all checks passed |
| footprint, publish | 0.26 s, 0.26 s | |

- **Peak memory 522 MB** (`wait4`), during the collar mask; the conversion
  stayed under 200 MB.
- **Peak scratch 12.5 GB** in `tmp_dir`, during the conversion: the source plus
  GDAL's warped and overview temp files plus the output. That is above the
  ~10 GB this doc assumed before, and inside the 15 GB `min_free_bytes`.
- **Output 525 MB**, 47% of the source, 199 KB per output Mpx.
- **The longest gap between progress lines was 4.0 s**, in the conversion,
  against the 5-minute stuck rule; 0.75 s in the download and 0.51 s in the
  collar mask. The heartbeat never went more than 10.8 s without a write.
- **The stop was clean:** SIGTERM while idle exited 0, and the workdir was gone.

Every step must be idempotent. If a hung worker's session is killed, a second
worker claims the same sheet while the first may still wake up and carry on. Output
paths unique to each attempt, and the `claimed_by` check when marking `ready`, are
what make that safe.

#### Claiming

Decided in D39. A worker owns a sheet by holding a **session-level advisory lock** on
its `id`. Postgres drops session locks when the session ends, whatever the cause:
measured on the dev PostGIS 18, a SIGKILLed worker's sheet lock was free again
within 0.1 s, and one released by `pg_terminate_backend` within 0.2 s.

1. **Claim**, in one short transaction:
   - `SELECT … FOR UPDATE SKIP LOCKED LIMIT 1` picks a claimable sheet: `pending`, or
     `running` with no advisory lock held on its `id` in `pg_locks` (its owner died).
   - `pg_try_advisory_lock(id)`. A session-level lock survives the commit. If it
     fails, an owner appeared after the lookup, so pick again.
   - Set `status = running`, `claimed_by`, and `attempts + 1`.
   - Insert the `attempt` row (D48), then commit.

   **An orphaned `running` sheet isn't claimed; it gets D11's transient
   transition** (decided 2026-11-26). Its worker died, and the attempt was
   already counted at claim time. So the claim puts it back to `pending` with
   `next_attempt_at` 10 min or 1 h out, or to `failed` once its 3 attempts are
   used, and picks again. Otherwise a sheet that kills its worker, say by running
   the machine out of memory, would take down the next worker within seconds. The
   cost: a sheet whose spot machine vanished waits 10 minutes. The wait runs from
   when the orphan is found, not from the death, which nothing records. The claim
   may beat the reaper to it, so it writes the "worker … on … ended without
   finishing" note itself, unless the reaper's own note is already there (a
   `reaped:` note naming that worker, or any note once the reaper has deleted the
   row and `claimed_by` has gone `NULL`). A `failed` orphan gets
   "(gave up after N attempts)" appended. The orphan's open `attempt` is left for
   the reaper to close as `died` or `reaped`.

   Look the lock up in `pg_locks`. Don't call `pg_try_advisory_lock()` in a `WHERE`
   clause: Postgres doesn't guarantee the `LIMIT` applies before the function runs,
   so it can lock more rows than it returns. A `bigint` key appears in `pg_locks`
   as `classid` = high 32 bits, `objid` = low 32 bits, `objsubid = 1` (checked on
   PostGIS 18), so the lookup must match all three. Cast the key to `bigint` before
   shifting it: psycopg sends a small `id` as `smallint`, and `smallint >> 32` is the
   key itself, not 0 (measured).
2. **Work** with no transaction open. The session holds no transaction ID, so it
   doesn't hold back vacuum. The parent runs the child and turns its progress
   reports into `worker.phase`, `progress` and `last_seen_at`.
3. **Finish:** `UPDATE … SET status = 'ready' … WHERE id = $1 AND claimed_by = $me`,
   and in the same transaction close the `attempt` with its outcome and metrics,
   `WHERE id = $attempt AND outcome IS NULL`. Commit, unlock. Zero sheet rows
   updated means the claim was lost, and the output is discarded; the attempt was
   already closed by the reaper as `reaped`, and the guard keeps it that way.

**A worker never reconnects mid-job.** A lost connection means a lost lock, and
another worker may already own the sheet, so the job is abandoned. Committing
`attempts + 1` at claim time means a sheet that crashes its worker still runs into
D11's limit instead of looping forever.

#### Child process

Download, conversion and footprint run in a child process, one per job. The parent
owns the connection, the lock, the `worker` row, the heartbeat and the finishing
`UPDATE`. The child never touches the database.

**Why not in the worker's own thread.** `rasterio.shutil.copy` calls
`GDALCreateCopy(…, NULL, NULL)`, passing no progress callback, and this environment
has neither the `osgeo` bindings nor `gdal_translate`. So the calling thread gets no
control back for the whole conversion: 970 s for a 1 GB 0.05 m sheet at z21,
measured. A thread running it also can't be stopped if GDAL hangs.

- **Start it with `subprocess`** (`python -m ortopol.processing.run …`), not a forked
  `multiprocessing` child. A forked child inherits the parent's Postgres socket, and
  closing it there can end the parent's session and with it the lock.
- **Protocol:** JSON lines on stdout, such as `{"phase": "converting", "bytes": …}`.
  The parent passes the job as one JSON argument: URL, `workdir`, the absolute
  destination path, `piksel` and `wlk_pliku_mb`. The last line is exactly one of
  `{"result": …}`, which is `ready` with the byte count and the footprint as hex
  WKB, or `skipped`, and `{"failure": …}`, which carries the kind
  (`transient`, `permanent`, `rate_limited`), the message and `retry_after`. Both
  carry the attempt's metrics (D48): seconds per step, the download's first-byte
  time, longest pause and resumes, zoom, output megapixels and collar fraction.
  A failing child's last line carries what it measured before failing. Peak
  memory and CPU don't come from the child but from `os.wait4`.
- **Progress signal.** For the download, bytes received. For the grayscale
  expansion and the collar mask, strips processed, reported by the child's own
  loop. Each strip takes well under a second, so a 5-minute gap means a stall.
  The collar mask writes its sidecar only in pass 1, so file growth alone would
  show nothing during pass 2. For the conversion, the
  growth of GDAL's temp and output files in the child's workdir, sampled by a thread
  in the child. rasterio releases the GIL during the copy (`with nogil`), so the
  thread keeps running. Measured on a 0.75 m sheet (76 s) and a 1 GB 0.05 m sheet at
  z21 (970 s): the files grew throughout all three driver phases (`*.warped.tif.tmp`,
  then `*.ovr.tmp`, then the output), never pausing longer than 5 s, and the
  sampling thread never stalled beyond its 0.25 s interval. That was this dev
  machine's CPU and local disk. A slower spot vCPU or disk stretches the pauses,
  which is why the timeout below has a wide margin.
- **`worker.progress`** (2026-11-28) is a fraction only where the step knows its
  total: the download (bytes of `Content-Length`), grayscale and collar
  (strips), and a cross-volume publish (bytes copied). Fractions are sent at
  most every 0.25 s, plus the last one. The conversion has none: rasterio passes
  GDAL no progress callback. Predicting the warped temp file's size from the
  tiles the sheet touches was tried and missed by 35–46%, because the file is
  sparse and compressed. Instead the child reports which of the driver's three
  passes is writing (`warp`, `overviews`, `write`, from the temp file names),
  and the parent logs each pass's start and duration. On the 0.05 m sheet the
  warp was ~75% of the conversion.
- **Stuck rule:** no progress for **5 minutes**, more than 60× the longest pause
  measured, and the parent SIGKILLs the child, writes `last_error`, and moves on.
  The attempt counts towards D11.
- **Crash:** a segfault or out-of-memory kill takes down only the child. The parent
  records the exit signal or code as `last_error`, followed by the child's stderr
  (below).
- **stderr goes to the parent** (2026-11-28), through a second pipe read in the
  same loop as stdout. Each line is logged at WARNING as `child: …`, tagged with
  the sheet and attempt. On a failure, except a shutdown or a 429, the attempt's
  `error` and the sheet's `last_error` get the first 12 and the last 8 lines, with
  a count of any in between. The first lines hold what a crash prints first: the
  child enables `faulthandler`, whose dump after a segfault starts with the
  headline, the Python frames and the innermost C frames (23 lines on Python
  3.14). The last lines hold what a Python exception prints last. Lines over 500
  characters are cut. The parent drains the pipe every pass, so it never fills:
  a full 64 KB pipe would block the child mid-write and look like a stall
  (tested: 2 MB of stderr, and the child still exits on its own). After the
  child exits, up to 1 MB more is read. With an inherited stderr, the lines were
  untagged, and the database kept only "killed by signal 11".
- **Spot notice, deploy or stop (SIGTERM):** the parent kills the child, puts the
  sheet back to `pending` without counting the attempt, deletes its `worker` row
  and exits; see [Worker lifecycle](#worker-lifecycle).
- **Cost:** 0.39 s per child start (interpreter plus rasterio, shapely, httpx2 and
  rio-cogeo imports, median of 7 runs, 2026-11-26; rio-cogeo's `morecantile`
  dependency is ~0.1 s of it; it was 0.22 s before `validate_cog`). Across all
  213 k sheets at 0.5 m, the smallest class, that's about 23 CPU-hours.

temportofoto runs `cog_translate` in a thread inside its API process and parses
rio-cogeo's progress bar. That bar comes from rio-cogeo's own window-by-window copy
loop, and the GDAL COG driver (D20) has no equivalent.

**Heartbeat.** During a job the parent writes `last_seen_at`, `phase` and `progress`
at most every **10 s**, and only if the child reported progress since the last
write, plus once on every phase change. A timer would keep ticking while the job
was stuck. Between jobs it writes on each poll for work, every 60 s while the
queue is empty. 100 workers make 10 writes/s, about 1.2 KB/s of WAL at the
measured 124 bytes each, and only during the initial load.

**Reaper** (`ortopol reap`, `src/ortopol/reaper.py`). A scheduled command, once a
minute from cron or a systemd timer on the API's VM, under `LockKey.REAP` like
sync and gc. It never signals a worker *process*, which it couldn't reach on
another machine anyway. It acts on the worker's Postgres session, a backend on
the database server. Whether that session still exists is the liveness test, not
the sheet lock: a worker between jobs holds no sheet lock and is alive.
It logs one WARNING for each worker it terminates or removes, with the host and
the last heartbeat. A worker that stops cleanly deletes its own row, so every
row the reaper acts on means something went wrong. A run with nothing to do
logs nothing, so cron mails only when there is something to read. A run that
finds the previous one still holding the lock warns and skips.

| Session (`pid` and `application_name` both match) | Heartbeat | Meaning | Action |
|---|---|---|---|
| alive | fresh | working or idle | none |
| gone | any | dead | note it in its sheet's `last_error`, close its open `attempt` as `died` (ending at its last heartbeat), delete the `worker` row; the sheet's lock is already free, and the next claim gives it D11's backoff |
| alive | stale, over **10 min** | hung | note it in `last_error`, close its open `attempt` as `reaped`, `pg_terminate_backend(backend_pid)`, which releases the lock |

- **Why match `application_name` too:** a recycled backend PID must not keep a dead
  worker looking alive, nor get an unrelated session terminated.
- **The 10 min threshold** is longer than the child's 5-minute stuck rule plus one
  heartbeat, so a parent about to kill its own stuck child is never terminated for
  it. Derived from that rule, not measured. A hung parent holds its sheet for at
  most ~11 min.
- **What termination does to the worker:** its process keeps running, but its next
  database call fails. A worker never reconnects mid-job, so it kills its child,
  abandons the job and exits, and its supervisor (systemd `Restart=always`, or the
  fleet's equivalent) starts a fresh one with a new `id`. A parent hung outside the
  database is beyond the reaper's reach; the reaper only frees its sheet, and the
  watchdog below restarts the process.
- **Same role:** workers and the reaper connect as one non-superuser role. Measured
  on PostGIS 18: another non-superuser role sees the session's `pid`,
  `application_name` and locks, but `pg_terminate_backend` fails with "permission
  denied to terminate process". Granting `pg_signal_backend` instead would also
  let it terminate the API's sessions. The dev `ortopol` role is a superuser, which
  hides this.
- **One statement per check:** `pg_stat_activity` is a snapshot taken once per
  transaction, so the dead check runs after the terminate, in its own statement.
  `pg_terminate_backend(pid, 5000)` waits for the exit, so a terminated worker's
  row goes in the same pass (tested).

Time to clean up: a crashed parent's session closes at once and its row goes at the
next tick; a vanished spot machine after the keepalives give up (~2 min, below);
a hung parent within 60 s, when its watchdog exits the process.

**Watchdog** (decided 2026-11-24). The parent watches itself with `faulthandler`:
each pass of its main loop calls `faulthandler.dump_traceback_later(60, exit=True)`,
which re-arms the timer. If the loop stops for 60 s, faulthandler's own C thread
prints every thread's traceback to stderr and calls `_exit(1)`. Whatever supervises
the worker restarts it on that exit: systemd `Restart=always`, Docker
`--restart=unless-stopped`, Kubernetes. The reaper sees only the database and can
free the sheet but not the process; the watchdog restarts the process. Each covers
what the other can't.

- **Measured** with a 2 s timeout. The process exited at 2.01 s whether the main
  thread was blocked in `time.sleep`, in a C loop holding the GIL
  (`sum(range(10**11))`), in a pure-Python busy loop, or deadlocked on a
  `threading.Lock`. Re-arming every second for 6 s never fired. The watchdog
  thread doesn't need the GIL, so a C call that never releases it can't silence
  it, and the traceback shows where the worker hung.
- **Re-arm from the main loop.** A thread that re-armed it would keep doing so
  while the loop it vouches for hangs.
- **Unlike the database heartbeat, re-arming doesn't wait for child progress.**
  The parent polices the child with the 5-minute stuck rule; the watchdog polices
  the parent. So 60 s suffices where the reaper needs 10 min.
- **The parent never blocks for more than a few seconds.** Its own work is a
  child start (0.39 s), short statements and a rename. Anything slower, such as
  moving a COG across volumes or uploading it to shared storage (D41), runs in the
  child. A statement stuck on a dead network trips the watchdog before the
  keepalives (~2 min), which is fine: the session is as good as lost.
- **On firing,** the session closes with the process, so the sheet's lock is free at
  once and the next claim backs it off (D11). The child exits on its next progress write (`BrokenPipeError`, 0.05 s
  measured), the reaper deletes the row on its next tick, and the next start's
  sweep removes `workdir` ([Worker lifecycle](#worker-lifecycle)). The shutdown
  path isn't involved, so the attempt counts towards D11.
- **Works under any supervisor.** It needs no systemd notify socket, so workers
  can run natively or in Docker. A systemd watchdog (`WatchdogSec` with
  `sd_notify` pings) was rejected because it ties workers to systemd. Docker can't
  forward the pings when systemd runs `docker run`: the container lives under
  `dockerd`, outside the unit's cgroup. Docker's `HEALTHCHECK` marks a container
  unhealthy but doesn't restart it. Supporting several watchdog backends means a
  restart path per runtime to build and test.
- **What it can't catch:** a process in uninterruptible I/O (`D` state, say on a
  dead network mount). `_exit` can't complete there, and neither can a
  supervisor's SIGKILL.

**Noticing a vanished machine.** When a spot machine disappears, no TCP close
arrives. With the default `tcp_keepalives_idle = 7200`, 75 s × 9 probes, Postgres
would hold that worker's lock for ~2 h 11 min (computed from the settings, not
measured). Set the server keepalives to about 60 s / 10 s / 6. Workers also set
libpq's client keepalives, because cloud NATs drop idle TCP connections well inside
a job (AWS's NAT gateway after 350 s).

Step 7 assumes the worker and the API share a filesystem. Workers on other machines
can't `os.replace` into the API's disk, so they would publish to shared storage
instead (D41).

#### Worker lifecycle

Everything a worker does from start to exit, so nothing a clean start or a clean
exit needs is left implicit. Written 2026-11-24; the `flock` sweep and the
`faulthandler` watchdog were agreed the same day.

**Start-up.** In this order. Any failure exits non-zero before a sheet is claimed,
and the supervisor restarts the worker.

1. **Signal handlers** for `SIGTERM`, `SIGINT` and `SIGHUP`, installed first. They
   only set a shutdown flag. Doing work in a handler would run it at an arbitrary
   point, for example halfway through a commit.
2. **Worker id**, `uuid4()`.
3. **Arm the watchdog**, `faulthandler.dump_traceback_later(60, exit=True)` (D39).
4. **Sweep `tmp_dir`.** Delete every `ortopol-*` directory whose `flock` can be taken.
   Those are left over from a worker on this machine that died without cleaning
   up. A live worker holds the lock on its own directory, so it's skipped. Measured:
   the lock is busy while the holder runs and free the moment it is SIGKILLed.
5. **Connect.** One autocommit connection with `application_name` = the worker id
   and the client keepalives (D39).
6. **Check the schema.** Run `migrate(dry_run=True)` and exit if anything is pending.
   It already refuses a database with migrations this code doesn't know. A worker
   never applies migrations itself (D23).
7. **Register.** `INSERT` the `worker` row with `backend_pid = pg_backend_pid()`.
   Start the loop only after this, because the reaper treats a session it can't
   match to a row as nothing to do with it.

**Main loop.** Each pass takes about a second at most, so the shutdown flag and
the watchdog are serviced that often:

- shutdown flag set → shutdown, below;
- ping the watchdog;
- downloads paused after a 429 and the pause not over → wait;
- under `min_free_bytes` free in `tmp_dir`, or `min_free_data_bytes` in
  `data_dir` → wait, so nothing is claimed that can't be started or published
  (Ingest step 1);
- claim (D39). If nothing is claimable, heartbeat and wait 60 s in one-second ticks;
- otherwise run one job, below.

**One job.**

1. `with tempfile.TemporaryDirectory(dir=tmp_dir, prefix="ortopol-") as workdir:`,
   with an exclusive `flock` on `workdir`. The parent owns the directory, not the
   child, so it's removed on every path the parent survives: success, a child crash
   or out-of-memory kill, the stuck rule, and a shutdown signal. Measured: under the
   default `SIGTERM` disposition the directory is left behind, and with a handler it
   is removed. `dir=tmp_dir` is explicit because `tempfile` otherwise uses `/tmp`.
   That is a RAM-backed `tmpfs` on current Debian and Fedora, and a job needs
   up to 12.5 GB of scratch (measured on the largest sheet class, 2026-11-26).
2. Start the child (`subprocess`, `start_new_session=True`), passing `workdir`. In a
   new session, a terminal's Ctrl-C reaches only the parent. The child also sets
   `SIGINT` and `SIGTERM` to ignore, because systemd signals the whole cgroup and
   only the parent decides when the child dies. The child writes only inside
   `workdir`.
3. Read progress lines; write the heartbeat; apply the 5-minute stuck rule.
4. The child's result arrives, with the COG already moved into place (step 7 of
   Ingest) → the finishing `UPDATE` and closing the `attempt` in one transaction
   → `pg_advisory_unlock`. A child that exits without a result line is
   recorded as a transient crash, with the signal or exit code and the phase it
   was in as `last_error`.
5. A 429 result: put the sheet back without counting the attempt, with
   `next_attempt_at` from `Retry-After` (60 s if absent), and pause this worker's
   downloads for as long (D11, D40). The attempt closes as `rate_limited`.
6. Any other failure (a classified error, a crash, the stuck rule) closes the
   attempt as `transient` or `permanent` with the error, in the same transaction
   as the sheet's D11 update.
7. Always reap the child with `os.wait4(pid)`, not `Popen.wait()`: it also
   returns the child's peak memory and CPU for the attempt, and the child is never
   left a zombie.

**The child outlives its parent by milliseconds.** If the parent dies, the child's
next progress write fails with `BrokenPipeError` and it calls `os._exit`. Measured
after a parent SIGKILL: 0.05 s. The sampling thread writes every 0.25 s, so this
holds even in the middle of a GDAL call.

**Shutdown on `SIGTERM`, `SIGINT` or `SIGHUP`.** This covers `systemctl stop`,
`docker stop`, a deploy, a spot interruption and Ctrl-C. There's no draining
(D39).

1. The loop sees the flag within about a second.
2. If the child has already returned its result, finish publishing first. It takes
   under a second, and a finished conversion isn't thrown away.
3. Otherwise SIGKILL the child and reap it with `os.wait4`.
4. Return the sheet: `status = 'pending'`, `attempts = attempts - 1`,
   `claimed_by = NULL`, `WHERE id = $1 AND claimed_by = $me`, and close the
   attempt as `shutdown`, in one transaction. Then unlock. Shutdown isn't the
   sheet's fault (D11).
5. Leave the `TemporaryDirectory` block, which deletes `workdir`.
6. `DELETE` this worker's row.
7. Close the connection, disarm the watchdog (`faulthandler.cancel_dump_traceback_later()`), and exit 0.

A second signal during shutdown exits at once with `os._exit(1)`, leaving the rest
to the reaper and the next start's sweep. The sequence should take about a second,
well inside Docker's default 10 s before it sends SIGKILL. That's an estimate, not a
measurement.

**Logging** (2026-11-28): plain text to stderr, for journald or `docker logs`,
with ids in the messages. JSON is deferred until logs go to a log store (D17).
The parent logs every step above at INFO:
- **start-up:** the id, host, code and profile; the watchdog; the sweep; the
  connection; the schema check; registering;
- **waits:** idle, low disk, or a 429 pause. Each is logged once when it begins
  and once when it ends, not on every poll;
- **orphans:** each orphan the claim returns or fails;
- **jobs:** each claim, the child's start, every phase and conversion pass with
  its duration, the child's exit with peak memory and CPU, a stuck or shutdown
  kill. Then one **finish** line per job: the outcome, total time, what happens
  to the sheet next (failed, or pending again from when), and the step times
  and sizes;
- **shutdown:** the signal, deleting the row, disconnecting, the exit code.

A job's lines start with `sheet N attempt M:`, and the ids are also attributes
of each record (`sheet_id`, `attempt_id`), so a structured formatter can emit
them as fields. Heartbeats and lock releases are DEBUG. The signal handler only
sets a flag and logs nothing: logging there could deadlock on the logging
module's own lock.

**Losing the database mid-job.** SIGKILL the child, leave the `TemporaryDirectory`
block, and exit 1 for the supervisor to restart. A worker doesn't reconnect (D39),
and there's no connection left to return the sheet with. Its lock went with the
session, the attempt stays counted, and the reaper deletes the row and closes the
open `attempt` as `died`. The metrics the child had sent are lost with it.

**Deaths that skip the shutdown sequence**, and what cleans up after each:

| Death | Sheet | `worker` row | Child | `workdir` |
|---|---|---|---|---|
| child crashes, out of memory, or stuck | parent records it (D11) and closes the attempt | stays, the worker carries on | parent reaps it with `os.wait4` | parent's `with` block |
| parent SIGKILLed, out of memory, or its watchdog fired | lock freed with the session; the next claim backs it off (D11); the reaper closes the attempt as `died` | reaper, within a minute | exits on `BrokenPipeError` | next start's sweep on that machine |
| parent hung | its watchdog exits it within 60 s, then as above | reaper | as above | as above |
| loop runs but no heartbeat reaches the database | reaper terminates the session at 10 min and closes the attempt as `reaped` | reaper | parent kills it once its next statement fails | parent's `with` block |
| machine vanishes | lock freed after keepalives, ~2 min, then backed off as above | reaper | gone with the machine | gone with a spot machine; otherwise the next start's sweep |

**In a container:**
- **Signals:** the worker is PID 1, and the kernel ignores any signal whose
  disposition in PID 1 is the default. Step 1's handlers are what make
  `docker stop` work at all.
- **Use `--init`** (tini) so orphans get reaped. Measured here, where PID 1 is
  `sleep`: an orphaned child exited but stayed a zombie.

#### Running workers

The worker doesn't care how it is launched, so there is no single way. One
process is one conversion slot. It reads only `ORTOPOL_*` settings, stops cleanly
on `SIGTERM`, `SIGINT` and `SIGHUP`, and exits non-zero on what it can't recover
from (its watchdog, a lost database connection), expecting to be started again.
Any launcher that meets these conditions works:

- **Restarts it on any exit** other than a stop the launcher itself asked for.
- **Stops it with `SIGTERM`**, allowing at least 10 s before `SIGKILL`. The shutdown
  sequence should take about a second.
- **Reaps orphans** where the worker is PID 1, as in a container: an init such as
  tini.
- **All workers on a machine share one `tmp_dir`**, sized for 12.5 GB per worker, the peak
  measured on a sheet of the largest class.
  Sharing is safe because each job's directory carries its own `flock`.
- **The shared worker role** in the database settings (D39).
- **One worker per vCPU.** Memory doesn't limit it: the largest steps peak at
  about 880 MB (collar mask, with the island pass: 876 MB measured for a whole
  job on a real 1,778 Mpx sheet) and 622 MB (grayscale expansion) on sheets of
  the archive's largest size, and conversion at 208 MB. The steps run one
  after another.

Ways that meet them:

| Where | How | Notes |
|---|---|---|
| A VM, natively | systemd template unit `ortopol-worker@.service`, `systemctl enable --now ortopol-worker@{1..N}` | `Restart=always`. The defaults already fit: `KillSignal=SIGTERM`, `TimeoutStopSec=90s`, `KillMode=control-group`, which also kills a child left behind. The natural choice on the API's VM |
| Docker Compose | a `worker` service with `deploy.replicas: N` or `--scale worker=N` | `restart: unless-stopped`, `init: true`, `stop_grace_period: 30s`, `tmp_dir` a volume shared by the replicas |
| Plain Docker | N × `docker run --restart unless-stopped --init` | as Compose, without the file |
| Kubernetes | a Deployment with N replicas | `terminationGracePeriodSeconds: 30`. `tmp_dir` as an `emptyDir`, which goes with the pod, so the sweep has nothing to find |
| A terminal | `ortopol worker` | development. Ctrl-C stops it cleanly; nothing restarts it |

A spot machine runs any of these from its image or cloud-init. A built-in
`ortopol worker --processes N` supervisor isn't needed: every launcher above
already runs N copies.

### 3. Serving (`api`)

The live mosaic serves z12–z21 (D12). Per tile:

1. **Candidates** come from PostGIS:
   - published sheets (`processed_at IS NOT NULL`, whatever their `status`, D42) whose `geom_footprint` meets the tile;
   - `akt_data <= as_of` (today when absent);
   - ranked per D27 in Python (`rank`), with **`id` as the last sort key**;
   - not capped: the footprint walk (step 2) runs over the full ranked list (D47).
     The render list it produces is capped at 32 sheets (`MAX_RENDER_SHEETS`), the
     PoC's hard cap, as a safety limit for a pathological tile.

   Sheets that tie on date, resolution and colour otherwise come back in arbitrary order. That changes the ETag, and which sheet wins along a shared edge, between identical requests.
2. **Footprint walk.** Walk the candidates in rank order, subtracting footprints from the tile until it's covered. Only the sheets that gain area, the render list, are handed to `mosaic_reader`.
   - Tiles on the border or coast never fill, so `FirstMethod`'s early exit never fires there. Without the walk, every candidate would be opened.
   - For rendering, footprints are grown by ~1 m, so a footprint that falls a few tenths of a metre short doesn't leave transparent specks.
3. **ETag** from the ordered render list (D33). A matching `If-None-Match` is a `304` with no COG read. The walk reads no COG either: 0.02 ms per tile at z16–z21 and about 1 ms at z12 in a microbenchmark on the PoC's footprints (median 5 vertices; real footprints with collars will have more).
4. **Mosaic and encode** to the requested size and format.

`/point` and the overlay stop after step 2: attribution comes from footprints alone (D34).

This departs from [`titiler_notes.md`](titiler_notes.md) in two places:
- There's no `/tiles/{z}/{x}/{y}/assets` endpoint; `/point` replaces it.
- Contributors come from footprint geometry, not from a tracked render.

### 4. Housekeeping (`ortopol gc`, cron)

- **Crashed, killed and hung workers:** a dead worker's sheet is claimable as soon as
  its session ends, so a spot interruption costs one re-run. The reaper
  (`ortopol reap`, every minute, not part of `gc`) terminates hung sessions and
  removes rows for dead workers ([Child process](#child-process)). Delivery
  is at-least-once, which is why every ingest step must be idempotent.
- **Retention: keep everything** (D3). `gc` deletes only files no sheet points to.
- **What it deletes** (`housekeeping.py`), under `data_dir/cog`:
  - *replaced COGs*, left by reprocessing (D42);
  - *orphans*, from a job that published its file and died before the finishing
    `UPDATE`, or finished after losing its claim;
  - `*.partial` files of a copy between volumes that was killed, older than the
    grace period (a live copy keeps its mtime recent);
  - and, in this machine's `tmp_dir`, dead workers' scratch (the same flock sweep
    a worker start runs).
- **When a COG may go.** Its name carries its sheet and attempt ids
  (`storage.output_path`), so no extra state is kept. All of these must hold:
  - its sheet and attempt exist and belong together. Otherwise the database
    isn't the one these files belong to, and the file is logged and kept;
  - the sheet's `local_path` isn't this file;
  - the attempt is closed: an open one may be between publishing and the
    `UPDATE`;
  - both the file's mtime and the sheet's `processed_at` are older than
    `gc_grace` (1 day). mtime is when the file was published, not when it was
    replaced; `processed_at` is when the sheet's current file replaced the
    previous one. So a COG served for months and replaced a minute ago stays a
    day, and requests that read its path finish on it.

  A closed attempt can't become the published one, since the finishing
  `UPDATE` needs the claim that closing it ended (D39).
- **Brake.** A run that would delete more than a quarter of the COGs on disk
  (and more than 50) deletes nothing and exits 1, so a wrong
  `ORTOPOL_DATABASE_URL` or `data_dir` can't wipe the tree. `--force` overrides
  it, `--dry-run` lists what would go.
- **No disk alerting** in `gc` (2026-11-29): daily is too coarse for it.

## Public API

Everything the public API offers is read-only. Every route answers `GET` and `HEAD`; other methods are `405`. CORS is `Access-Control-Allow-Origin: *`: MapLibre loads tiles with `fetch()` and draws them through WebGL, which needs it. With `*` there's no `Vary: Origin` to split cache keys.

| Route | Returns |
|---|---|
| `/tiles/{ranking}/{z}/{x}/{y}[@2x].{webp\|jpg\|png}?as_of=` | mosaicked tile; 256 px, or 512 px with `@2x` (D31, D32) |
| `/tiles/{ranking}/tilejson.json?format=&tile_size=&as_of=` | TileJSON 3.0.0 for one variant; defaults `webp`, `256` |
| `/overlay/{ranking}/{z}/{x}/{y}[@2x].{png\|webp}?as_of=` | acquisition-date overlay for editors; PNG default (D34, D38) |
| `/point/{ranking}?lon=&lat=&z=&as_of=` | sheet at the point, plus the tile's contributor list (D34) |
| `/health` | liveness |

`ranking` is `latest`, `sharpest` or `balanced` (D27).

**Query parameters:** `as_of` (ISO date) is the only one a tile URL takes. Ranking, size and format are in the path, because many CDNs leave the query string out of the cache key by default. TileJSON may take query parameters, since it's fetched once per map.

**Zooms:**
- Tiles and the overlay: z12–z21, or z12–z20 for `@2x`.
- A `@2x` tile is the same grid with twice the pixels, so its zoom has the detail of the 256 px zoom one deeper. The `balanced` band and the zoom floor use z+1 for it.

**Status codes (D30):**

| Case | Status |
|---|---|
| any value outside what's supported: ranking, format, suffix, x/y outside the zoom, z outside the range, malformed `as_of` | `400`, `Cache-Control: public, max-age=86400` |
| valid tile with no imagery | `200` with a transparent image (black for JPEG), same caching and ETag as any tile |
| path that matches no route | `404` |
| server error, `/health` | `no-store` |

A malformed query parameter would be FastAPI's `422` by default; an exception handler turns it into a `400`.

**Caching (D33):**
- Tiles and `/point`: `Cache-Control: public, max-age=3600, stale-while-revalidate=86400`. A `304` repeats `ETag` and `Cache-Control`.
- TileJSON: `public, max-age=3600`.
- `max-age` is mainly how long a bad deploy stays on screens, since browser caches can't be purged. Revalidation is cheap.

**ETag (D33):** weak, `W/"{RENDER_VERSION}-{sha256[:32]}"`.
- **It hashes** a render key (a hand-bumped `RENDER_VERSION`, plus the GDAL and rio-tiler versions) and the ordered render list as `(id, processed_at)`: exactly the sheets the tile is drawn from. A new sheet that ranks below others already covering the tile doesn't change it.
- **New imagery needs no purge.** When a sheet is published or replaced, every tile it now draws on gets a new ETag, and clients pick it up within `max-age`.
- **Nothing from the URL goes in.** An ETag is scoped to its URL, and ranking, size, format and z/x/y are all in the URL.
- **`updated_at` must not be used,** because any row write, such as a catalog sync, would invalidate every tile.
- `If-None-Match` is parsed per RFC 9110: `*`, or a comma-separated list compared weakly.

**Clients (D31, D32):**
- **iD** always treats a custom background as 256 px.
- **JOSM** needs `tile-size` in its imagery entries for 512 px, and can't decode WebP without the ImageIO plugin; a WebP layer there fails silently.
- So 256 px is the default, and JPEG (no alpha, ~6× faster to encode than WebP) and PNG (alpha, 3.5× WebP's CPU) are both served.

**Attribution and licence (D36):** orthophotos are public data, need no attribution and may be used freely by OpenStreetMap. TileJSON carries `Ortofotomapa: GUGiK`, linked to geoportal.gov.pl, as a courtesy.

**Operator endpoints (D35):** `/status`, `/sheets` and `/sheets/{id}` expose `local_path`, `last_error` and pipeline state. They stay in the same app, and the reverse proxy blocks or authenticates them.

## Notes on the GUGiK WFS

All verified against the live service on 2026-09-19. The full index is archived under
`example_data/wfs/` (1,399 pages, 147 MB gzipped).

- **The ortho index is split per year**: `gugik:SkorowidzOrtofomapy{year}`, **49
  layers spanning 1957–2026**. There is no single layer for everything — enumerate
  years via `GetCapabilities`. True ortho is one layer:
  `gugik:SkorowidzPrawdziwejOrtofomapy`.
- **Fields per sheet**: `godlo`, `akt_rok`, `akt_data`, `dt_pzgik`, `piksel`,
  `kolor`, `zrodlo_danych`, `uklad_xy`, `modul_archiwizacji`, `nr_zglosz`,
  `czy_ark_wypelniony`, `wlk_pliku_mb`, `url_do_pobrania`, plus a `msGeometry`
  Polygon (not merely the bbox envelope).
- **`wlk_pliku_mb` is empty for every true-ortho row** though populated for all
  1,337,084 ortho rows. True-ortho sizes come from the download's own `Content-Length`; ingest sends no `HEAD`.
- **`akt_data` and `dt_pzgik` differ by months** — a 2020-03-15 acquisition was
  registered 2020-11-24. Incremental sync keys on `dt_pzgik`; anything user-facing
  about currency should use `akt_data`.
- **`Ortofomapy` is GUGiK's own typo** (no second `t`), in both layer names. Do not
  "fix" it.
- **Useful fields**: `dt_pzgik` (register date — the watermark), `akt_data`
  (acquisition date), `url_do_pobrania` (download URL).
- **Source CRS varies, including non-EPSG codes.** RGB sheets are EPSG:2178/2180;
  every analogue sheet checked is **`ESRI:102173`**. PROJ resolves it and the COG
  driver reprojects it correctly, but anything that validates or whitelists source
  CRS must accept `ESRI:` authority codes.
- **Band count varies within a colour type.** 1957 and 2001 B/W sheets are 3-band
  (grey stored as RGB); 2003 ones are single-band. Single-band plus `ADD_ALPHA`
  gives 2 bands and WebP refuses it, so grayscale needs expanding to RGB first.
- **Axis order**: with `SRSNAME=EPSG:4326` the GML envelope comes back lat/lon, not
  lon/lat. `tt_orto_wfs_bot` parses `ymin, xmin = lowerCorner.split(" ")`. The
  true-ortho example URL uses EPSG:2180 instead.
- **`numberMatched` is the literal string `unknown`** on GetFeature, so page until
  `numberReturned < COUNT`. `RESULTTYPE=hits` does return an exact count per layer,
  filters included: it matched a full sorted sweep feature for feature on all 50
  layers (D43). That's how the 276,162-feature shortfall in the archived catalog
  was found; see [`poc_bbox_results.md`](poc_bbox_results.md).
- **Paging is not stable without `SORTBY`.** GetCapabilities declares
  `PagingIsTransactionSafe = FALSE`, and `STARTINDEX` with no sort order
  silently drops and duplicates features across pages. The `next` link carries
  no continuation token, so it does not help. Sort on a unique field —
  `url_do_pobrania` works; `godlo` has 7,353 tie groups and is not unique.
- **Filter syntax**: `tt_orto_wfs_bot` sends `PropertyIsGreaterThan` containing
  `LowerBoundary`/`UpperBoundary`, which are `PropertyIsBetween`'s children. It
  appears to work through server leniency. Use a well-formed `PropertyIsBetween`.
- Paging is `STARTINDEX` + `COUNT`. Be polite: serial paging, retry on 429/5xx with
  backoff, identifying User-Agent:
  `ortopol/<version> (+https://github.com/ttomasz/ortopol)`.

## Decisions

### Decided

| ID | Decision | Answer |
|---|---|---|
| D5 | Which datasets | Both `orto` and `true_orto`, full national extent |
| D18 | Catalog sync strategy | **Parse responses in memory; keep no raw archive** (revised 2026-11-26). Incremental on `dt_pzgik` (D43). Rebuilding the catalog, after a parser fix or a new column, is a `sync --full`: 2.1 h for all 50 layers. Replaces archiving every raw page under `{data_dir}/wfs/`, ~147 MB gzipped per full sweep |
| D19 | Queue | **Postgres itself, with no job library.** Ingest claims straight from `sheet`; sync and GC are CLI commands run by cron under an advisory lock. No APScheduler, no broker. Revised 2026-11-22, replacing Procrastinate: with ingest on `sheet`, Procrastinate would only have been a cron for two tasks. In exchange it added a second state machine, a second schema next to Alembic, 5 DB connections per worker (4 pooled + 1 for LISTEN), and a global 30 s stall threshold that is too tight for workers on other networks |
| D13 | Promote-N vs enqueue-everything | **Moot.** With `sheet` as the queue (D19) there's no separate queue to promote into |
| D20 | Converter | GDAL COG driver via `rasterio.shutil.copy`, not `cog_translate` |
| D21 | Ingest granularity | Download + convert in one task |
| D39 | Claim and ownership | **A session advisory lock on the sheet `id` owns it; a regular `worker` table carries the heartbeat and progress; a scheduled reaper terminates the sessions of workers that stopped reporting.** The table never decides ownership. **Download, conversion and footprint run in a `subprocess` child per job**, which the parent SIGKILLs after 5 minutes without progress; progress is bytes downloaded, then the growth of GDAL's temp and output files. Measured: no pause over 5 s through a 970 s z21 conversion, and 0.39 s per child start. A thread was rejected because rasterio passes GDAL no progress callback and a hung thread can't be stopped. See [Claiming](#claiming) and [Child process](#child-process). Rejected: holding a `FOR UPDATE` row lock for the whole job (its open transaction held back vacuum database-wide, measured as 2,000 unremovable dead tuples in an unrelated table; a crash rolls back `attempts + 1`, so a sheet that kills its worker loops forever; `running` is invisible to `/status`). Also rejected: leases (renewal code, and recovery waits for expiry). `UNLOGGED` for `worker` rejected: no foreign key from `sheet` allowed, and at 124 bytes of WAL per heartbeat there's nothing worth saving. **Heartbeat and reaper** (decided 2026-11-24, see [Child process](#child-process)): heartbeat at most every 10 s while the child reports progress, and on each poll between jobs; the reaper is its own command, `ortopol reap`, once a minute from cron or a systemd timer, and treats a worker as hung after 10 min without a heartbeat (above the 5-minute child rule plus a heartbeat). Liveness is the worker's session in `pg_stat_activity`, matched on `pid` and `application_name`, not the sheet lock, which an idle worker doesn't hold. It terminates sessions only, never processes, so workers and reaper must share one non-superuser role (measured: another role gets "permission denied to terminate process"). Rejected: reaping inside every worker (a timer and take-turns lock in the parent loop, logs scattered over the fleet), in the daily `gc` (a hung worker would hold its sheet up to a day), in the API (it shouldn't be able to terminate workers), and `pg_cron` (an extra extension); a long-running reaper daemon would need its own supervision for nothing a minutely cron run doesn't give. **Watchdog** (2026-11-24): in-process, `faulthandler.dump_traceback_later(60, exit=True)`, re-armed on every pass of the parent's main loop (never from a thread) regardless of child progress, since the child is policed by the 5-minute rule and the watchdog polices the parent. Measured to fire on a thread blocked in sleep, in a C call holding the GIL, in a pure-Python loop and in a deadlock; it prints every thread's traceback on firing. Any supervisor's restart-on-exit does the rest, so workers can run natively or in Docker (with `--init`). Rejected: a systemd watchdog (ties workers to systemd, and can't reach a container started by `docker run`), and several watchdog backends (a restart path per runtime). The reaper stays as the backstop for a worker whose loop runs but stops heartbeating, and the only way to free a sheet held by a process the watchdog can't end. **Temp files**: the parent owns each job's `TemporaryDirectory` under `tmp_dir` and holds a `flock` on it; each worker start deletes `ortopol-*` directories whose lock is free (measured: busy while the holder runs, free once it's SIGKILLed). **Deploys and stops don't drain** (2026-11-24): a shutdown signal abandons the job in progress, as a spot notice does, at a cost of up to one conversion per worker. **Start-up and shutdown** are in [Worker lifecycle](#worker-lifecycle) |
| D9 | Max zoom | **z21.** 0.05 m imagery is 92,420 RGB sheets and visibly better at its native zoom; z22 would serve only 0.03/0.04 m, 0.16% of the archive. Costs ~1.3× storage against a z20 cap |
| D26 | Zoom per source resolution | **Bands derived at one reference latitude** (49.0 N, Poland's south), so zoom is a function of `piksel` alone and nothing is stored coarser than its source. Replaces nearest-rounding on each sheet's own latitude, which discarded ~half the pixels of 155,855 northern sheets |
| D27 | Ranking policy | **Three endpoints** — `latest`, `sharpest`, `balanced` — rather than one tuned rule, because the quality-vs-recency trade is a product choice. **Colour is the first key in all three**: RGB outranks B/W and CIR outright, so non-colour imagery fills only pixels no RGB covers. **Fill status is the second** (D25): a partially-filled sheet ranks below filled ones of its colour. `balanced` then prefers imagery within 1 year of the newest colour sheet covering the tile and inside the zoom's resolution band, then newest, then finest. **Ties break on newer `dt_pzgik`, then `id`** (2026-11-23): 257 sheets share layer, `godlo`, `akt_data`, `piksel` and `kolor` with another registration, such as `7.183.12.4` (2009) as a 1 MB and a 16 MB file. A later registration is more likely the correction, and the footprint walk already lets a mostly empty sheet's neighbour fill the rest, so file size isn't needed as a key |
| D29 | B/W / analogue imagery | **Ingest.** 53,339 sheets for 0.52 TB and 19 CPU-days — 1.1% of output — and it is the only imagery over 67% of Poland for an `as_of=2005` view. Needs three things RGB does not: a white-fill collar rule, single-band expansion to RGB before WebP (both now Ingest steps 3–4), and `ESRI:102173` in the accepted CRS list |
| D28 | Overview depth | **Build down to z9** via `OVERVIEW_COUNT` + `OVERVIEWS=IGNORE_EXISTING`, in the single conversion pass. The driver otherwise stops at `BLOCKSIZE`, leaving the coarsest level at z13/z14 and everything below it aliased |
| D23 | Database access | **Raw SQL on psycopg 3, with migrations as plain SQL files and a small in-repo runner** (`ortopol migrate`). Decided 2026-11-22, replacing the provisional SQLAlchemy 2.0 + GeoAlchemy2 + Alembic. The app needs about 15 queries, nearly all Postgres- or PostGIS-specific: `COPY` plus `ON CONFLICT`, `FOR UPDATE SKIP LOCKED`, advisory locks and `pg_locks`, `&&`/`ST_Intersects`. psycopg serves the synchronous worker and CLI and the async API with one API; rows are dataclasses via `class_row`; geometry loads as shapely, and writes use `ST_GeomFromWKB(%s, 4326)`. The runner applies each file in its own transaction under an advisory lock, and refuses edited, unknown or out-of-order migrations. Rejected: asyncpg (asyncio only, so the worker and CLI would need a second driver); Trio (its one Postgres library, triopg, wraps asyncpg through `trio-asyncio` and was last released in March 2021, psycopg has no Trio support, and uvicorn and h2corn are asyncio only); dbmate/yoyo (another tool for about 40 lines of logic) |
| D6 | Time dimension | **User-selectable via `?as_of=YYYY-MM-DD`**, the only query parameter on tile URLs. It is applied always (today when absent), so future-dated acquisitions never show. The resolution band stays a *preference*, never a filter: with a hard filter, `as_of=2005` returned blank tiles above z18 |
| D12 | Low-zoom strategy | **Live mosaic from z12; `400` below**, for imagery and overlay alike. A live low-zoom tile is infeasible: a z5 tile spans 490k–820k candidate sheets and never fills, so `FirstMethod` never exits early. Overview depth (D28) makes each read cheap, but not the tile. A z4–z11 pyramid is wanted but deferred (D37) |
| D30 | Public API surface | `/tiles`, `/tiles/…/tilejson.json`, `/overlay`, `/point`, `/health`; `GET`+`HEAD` only; CORS `*`. **`400` for any unsupported value**, including x/y outside the zoom; `200` with a transparent image for a valid empty tile; `404` only for unmatched paths. See [Public API](#public-api) |
| D31 | Tile size | **256 px default, 512 px at `@2x`.** 512 is ~1.45× cheaper per area, with 4× fewer file opens and the same bytes, but iD's custom backgrounds are 256-only and JOSM's "Add TMS" dialog has no tile-size field. `@2x` max zoom is one lower (z20) |
| D32 | Formats | **`webp` (default), `jpg`, `png`**, one spelling each, extension required. Every format is a fresh encode. JPEG: ~6× faster than WebP, ~2× the bytes, no alpha. PNG: 3.5× WebP's CPU, 10–15× the bytes, but JOSM decodes it (and JPEG) without a plugin |
| D33 | HTTP caching and ETag | Tiles and `/point`: `public, max-age=3600, stale-while-revalidate=86400`; TileJSON `max-age=3600`; `400` one day. Weak ETag over a render key plus the ordered `(id, processed_at)` **render list** (the footprint walk's output, not every candidate; revised 2026-11-23), with no URL parts. A `304` touches no COG. New imagery invalidates by changing ETags, so nothing is ever purged |
| D34 | Traceability | **`/point` plus a date overlay, both from `geom_footprint` alone. No `/assets` endpoint.** Footprints at 1 m put 99.92–99.97% of pixels on the right sheet at z18–z21, against 99.5–99.8% for the PoC's rectangles. Tile contributor lists apply a **0.5% minimum share**, since every PoC edge sliver was ≤0.26% |
| D35 | Operator endpoints | `/status` and `/sheets*` stay in the same app; **the reverse proxy guards them** |
| D36 | Attribution and licence | Orthophotos are public data: no attribution required, free for OSM use, so OSM editors are a target audience. TileJSON carries `Ortofotomapa: GUGiK` as a courtesy |
| D24 | CIR (infrared) sheets | **Excluded, filtered out in the WFS request itself** (`fes:PropertyIsNotEqualTo` on `kolor`, decided 2026-11-23), so CIR rows never reach `sheet`. Measured on the 2025 layer: 88,648 features, 50,506 not CIR. Saves 8.28 TB and 270 CPU-days. Bringing CIR back later means a full sweep without the filter |
| D11 | Retry/poison policy | **Two kinds of failure.** Transient (network errors, timeouts, HTTP 5xx, a short download, a stuck or crashed child): back to `pending` with `next_attempt_at` **10 min after the first failure and 1 h after the second** (2026-11-24), `failed` after 3 attempts. **Not the sheet's fault, so the attempt isn't counted:** a shutdown signal (spot notice, deploy, `systemctl stop`), and HTTP 429, which GUGiK hasn't been seen to send. On a 429 the sheet goes back with `next_attempt_at` from `Retry-After` (60 s if absent), and that worker pauses its own downloads for as long ([Worker lifecycle](#worker-lifecycle)). Permanent (HTTP 404/410, a file that isn't a TIFF, a CRS PROJ can't resolve, an output that fails `validate_cog`): `failed` at once, without spending retries. The claim query skips rows whose `next_attempt_at` is in the future. **A worker that died mid-job counts as a transient failure of its sheet:** the claim that finds the orphan applies the same transition instead of claiming it ([Claiming](#claiming), 2026-11-26). **Nothing retries `failed` automatically:** `ortopol reprocess --failed` puts them back to `pending` with `attempts = 0` (2026-11-24) |
| D3 | Retention | **Keep everything** (2026-11-29). `ortopol gc` deletes only files no sheet references: replaced COGs a day after replacement, orphans, and dead workers' scratch ([Housekeeping](#4-housekeeping-ortopol-gc-cron)). Rejected for now: dropping superseded years, and a TTL after last access |
| D42 | Reprocessing keeps serving | **`status` is work left to do; the published COG is separate columns** (`local_path`, `output_bytes`, `geom_footprint`, `profile_version`, `processed_at`, all set or all NULL). Tiles select on `processed_at IS NOT NULL`. The finishing `UPDATE` swaps all five; reprocessing never clears them. Otherwise a re-ingest from sync, or `ortopol reprocess` after a profile change, would blank every affected sheet until reconverted: days of holes across 100k sheets. Replaced files go to GC after a grace period |
| D43 | Finding new sheets | **Watermark on `dt_pzgik`, asked as `>= watermark`; reconcile every layer with `RESULTTYPE=hits`; full-sweep a layer when GUGiK has more than `sheet` does.** `akt_data` can't be the watermark: registration comes a median of 320 days after acquisition (p99 7.9 years), and 885 sheets from the 1950s–2000s were registered in the last two years, so they'd never be seen. Measured 2026-11-23: a full `SORTBY` sweep of all 50 layers returned 1,365,720 distinct features, exactly the sum of `hits`, with 0 layers off and `hits` unchanged before and after each layer's sweep; the CIR-filtered `hits` on 2025 (50,506) matched the sweep's non-CIR count exactly. Between the 2026-09-19 archive and now, the 34 layers the archive held completely gained 649 features, every one dated after the archive's watermark: none backdated, none removed, no `dt_pzgik` changed. Up to 107 sheets share one registration date, hence `>=`. A full sweep took 2.1 h |
| D44 | Sheets GUGiK withdraws | **Keep serving; don't look for them.** No evidence it happens (none of 129,529 features in completely archived layers went missing in two months), so sync never deletes or hides rows, and reconciliation acts only when GUGiK has *more* rows than `sheet` |
| D45 | Download checks | **Received bytes = `Content-Length`; a TIFF signature; `Content-Length // 2**20 = wlk_pliku_mb`, logged rather than failed on mismatch.** Measured on 56 URLs across all 14 source × colour × decade strata: every `HEAD` was `200` with `Content-Length` and `Accept-Ranges: bytes`; 35 of 35 full downloads matched it to the byte and started `II*\0`; `wlk_pliku_mb` matched the MiB floor on 48 of 48 orto rows. Ranges return `206`, so downloads resume. A missing file is `404` `text/html` with an empty body. True-ortho rows have no `wlk_pliku_mb`, and HEAD gives their size (65–404 MB in the sample) |
| D40 | Concurrent GUGiK downloads | **No cap until GUGiK pushes back** (2026-11-24). Workers respect 429 (D11): `Retry-After` is honoured and the attempt isn't counted. A global cap, counting `worker.phase = 'downloading'` in the claim query, stays the remedy if 429s or 5xx start to show. For scale: the whole 90.6 TB at a sustained 1 Gbit/s is ~8.4 days of download alone |
| D41 | How remote workers reach the queue | **Direct Postgres** (2026-11-24): remote workers are assumed to have connectivity to the database, so no HTTP claim API. That needs TLS, the shared worker role (D39), and `max_connections` raised for under 100 held connections. Remote workers still publish through shared storage (D2), not the API's disk |
| D7 | WebP quality | **85** (2026-11-24), already the default in `cog_webp_level`. It feeds `profile_version`, so changing it later means a reprocess (D10) |
| D8 | Alpha band vs internal mask | **Alpha band** (2026-11-24), `cog_add_alpha`: safer for web clients. The collar mask's `.msk` sidecar is folded into it by the COG driver |
| D25 | Partially-filled sheets, `czy_ark_wypelniony = NIE`, 42,777 rows | **Ingest them, and rank them below filled sheets of the same colour** (2026-11-24): colour stays the first key (D27), fill status is the second, then each policy's own keys. The footprint and collar mask turn the unfilled part into transparency, so where a partial sheet is the only coverage it is still used. The flag is reliable: measured on B/W sheets, `TAK` came out 0.0–0.9% fill and `NIE` 71–96% |
| D10 | `profile_version` semantics | **Explicit** (2026-11-24): a changed encoding setting re-queues nothing by itself. `ortopol reprocess --stale-profile`, with `--year` and `--dry-run`, does it, so a config typo can't start ~1,500 CPU-days of reconversion. Old COGs keep serving until each replacement lands (D42), and ETags pick up the new ones (D33) |
| D46 | Collar masking | **Our own streamed mask, not GDAL's `nearblack`** (2026-11-24). Same result, measured through rasterio's bundled GDAL 3.12.2 with `-color 0,0,0 -color 255,255,255 -near 8 -nb 0 -setmask`. On the five real collar sheets its mask matched ours to within 0.005% and never missed a pixel we mask. The z21 COG of a real 0.05 m sheet differed in alpha on 6 of 211 M pixels, and conversion took the same time (64.1 vs 64.7 s). Rejected because `nearblack` always writes the image back, line by line, in both passes (`GF_Write` in `nearblack_lib.cpp`). In place, that re-encodes our JPEG sources, a second lossy generation. With `-o`, it writes a full copy of every sheet, collar or not: 252–473 MB for a 160 Mpx sheet, and 6 GB uncompressed (137 s) at the largest 2,083 Mpx against our 457 MB peak and a sidecar of under a megabyte (56 s). Using it would also mean the GDAL CLI or Python bindings in the image. Its `-nb` tolerance and `floodfill` algorithm for concave collars weren't needed on any sheet seen. **Amended 2026-11-29:** a third pass clears small fill islands the runs leave on noisy scans (Ingest step 4). The thresholds feed `profile_version` |
| D47 | Render list selection | **Walk the full ranked candidate list in rank order; no `LIMIT 20` with top-up** (2026-11-25). The PoC kept the top 20, then added whichever remaining sheet filled the largest uncovered area, up to 32. Once the top 20 leave gaps, that adds sheets out of rank order, so a lower-ranked sheet can win pixels in an overlap. The walk keeps strict rank order in every pixel. Measured on catalog bounding boxes (non-CIR, all years, `balanced`) over 10 tiles at z12 and z14 in Warsaw, the PoC area, rural Podlasie, the coast and the western border: both covered the same share of every tile; the render lists differed in 4; selection was faster with the walk in 8 (e.g. Warsaw z12, 353 candidates: 2.5 vs 10.8 ms). The cost is more COG opens on fragmented low-zoom tiles: coast z12 rendered 23 sheets against 13. Bounding boxes cover the sea, so on real footprints coastal and border tiles never fill and both would walk further. The render list keeps the PoC's hard cap of 32 |
| D48 | Execution history | **An `attempt` table: one row per execution, kept indefinitely** (2026-11-25). Inserted in the claim transaction, closed with outcome and metrics by the worker in the same transaction as the sheet's update, or by the reaper as `died` or `reaped` when the worker can't (tested, including that it never overwrites a closed attempt). Records what D40, the timeouts, the stuck rule, memory sizing and capacity estimates were set from too few samples to know: per-step seconds, download first-byte time, longest pause, resumes and HTTP status, output megapixels and bytes, and the child's peak memory and CPU from `os.wait4`, which reports them even for a SIGKILLed child (measured). ~0.5 GB for the archive, estimated. Rejected: logs only (nothing to query them yet), and per-worker Prometheus endpoints (a changing spot fleet to scrape) |
| D49 | Re-ingesting a changed sheet | **Never automatic** (2026-11-25). Sync updates an existing row's catalog columns and leaves `status`, `attempts`, `next_attempt_at` and the published output (D42) alone. A file replaced behind its URL shows up only as D45's logged size mismatch at its next download, and is reconverted only by `ortopol reprocess`. Measured: none of the 1,089,558 URLs in the 2026-09-19 archive was missing from the 2026-11-23 sweep, so in two months no URL was replaced. Whether `wlk_pliku_mb` changes under an unchanged URL isn't known: the sweep didn't record it. Rejected: putting the row back to `pending` with `attempts = 0` when `url_do_pobrania` or `wlk_pliku_mb` changes. There's no evidence it happens, and on a `running` sheet it races the worker: the finishing `UPDATE` still matches `claimed_by`, sets `ready` with the old file's output and drops the re-queue, while the `pending` row lets another worker select it and then block on the advisory lock |
| D50 | Sheet natural key | **`url_do_pobrania`, unique** (2026-11-26), and the upsert's `ON CONFLICT` target. Replaces `(source, layer, godlo, dt_pzgik) NULLS NOT DISTINCT`, which isn't unique: in the 2026-11-23 sweep 434 such keys held 2+ non-CIR sheets (885 rows), so the upsert would have merged distinct sheets or failed its batch. No attribute-only key works. On the 2026-09-19 archive (822,779 distinct non-CIR URLs, ~80% complete, so these are floors), keys on `source, layer, godlo` plus `akt_data` collided 1,639 times, plus `akt_data, piksel` 479, plus `akt_data, piksel, dt_pzgik` 212, and every attribute but the URL 168. Those 168 pairs are real distinct files: 165 are true ortho, whose empty `wlk_pliku_mb` hides the difference, and all six pairs checked with `HEAD` differed in size and ETag (one 29 MB against 336 MB). `godlo` doesn't imply `piksel` either: 9,845 (layer, godlo) pairs carry more than one. The URL was unique across all 1,365,720 features of the full sweep, both sources and CIR included. A file GUGiK moves to a new URL becomes a new row; the old one keeps serving (D44), and the two rank by `dt_pzgik`, then `id` (D27) |

### Open — blocking (these size the hardware or shape the schema)

| ID | Decision | Options | Lean |
|---|---|---|---|
| D1 | **Imagery scope** — which sheets actually become COGs | Bbox/voivodeship · newest coverage only · on-demand + retention | **End goal: the whole country, all years** (2026-11-24). An MVP deployment may convert only the newest sheets first. Then the claim query needs a scope filter, so out-of-scope sheets stay `pending` and wait, rather than being marked `skipped`, which would have to be undone. Current national RGB coverage is ~65k sheets (≥0.25 m, newest) |
| D2 | Disk budget, and output vs temp volume layout | — | Separate volumes; temp needs up to 12.5 GB per concurrent job (measured 2026-11-26) |
| D4 | Catalog/serving schema | Custom PostGIS · pgstac + titiler-pgstac | Custom — your metadata doesn't map cleanly onto STAC |

D5 settled the *catalog* scope, which is cheap: the whole index is 147 MB gzipped.
D1 is the separate, still-open question of which catalogued sheets become COGs.
Measured, that is 1.37 M sheets and ~90.6 TB — roughly 440 days of conversion on
this VM. See the capacity table below.

### Open — settle before first ingest (cheap now, a full re-run later)

| ID | Decision | Options | Lean |
|---|---|---|---|

### Open — deferrable

| ID | Decision | Note |
|---|---|---|
| D37 | Low-zoom pyramid (z4–z11) | Wanted: a whole-Poland image down to z4–z5. Built from our own COGs by downscaling z12 tiles (4,294 tiles over the Poland bbox). Updated per ingest: re-render the 1–4 z12 tiles under the sheet, then one tile per lower zoom. Unsettled: rankings and `as_of` below the floor (one current image vs yearly snapshots) |
| D38 | Overlay rendering | What `/overlay` draws: a region map (sheet outlines, the date inside each part, labels kept inside each tile) or a per-tile list of dates. Label text and drawing library follow from it. Measured: at z12 a tile holds p50 4 dates, almost all with room for a label |
| D14 | Sync cadence | GUGiK publishes rarely; weekly is probably right |
| D15 | Tile caching | HTTP headers and ETags are decided (D33). A server-side render cache is the remaining question, and it depends on traffic, which is parked. Replaying one day of OSM tile logs, it saves ~70% of render CPU at ~10 req/s and under 1 CPU-h/day at ~1 req/s. If built: nginx `proxy_cache` with `proxy_cache_revalidate`, so expired entries revalidate against the ETag and nothing needs explicit invalidation |
| D16 | Public exposure | Rate limiting, referer policy. The operator endpoints are guarded at the proxy (D35) |
| D17 | Observability | `/status` over `sheet`, which is also the queue (D19), `worker` and `attempt` (D48); logging from day one, plain text with the ids in each message (2026-11-28), and record attributes (`sheet_id`, `attempt_id`) so a JSON formatter can be added without touching call sites once logs go to a log store. **Scheduled commands log** (`worker`, `reap`, and later `sync` and `gc`); interactive ones (`migrate`, `reprocess`) print their answer. From `attempt`, `/status` shows the last hour and day: sheets finished per outcome, median and p95 seconds per step by zoom, download MB/s and first-byte time, 429 and 5xx counts, and the error text most seen |
| D22 | h2corn | Still open in `TODO.md`; the answer probably also settles D1 |

## Capacity reference

Measured, not estimated. The full index was fetched on 2026-09-19 and flattened with
`example_data/xml_to_csv.py`; sizes come from the index's own `wlk_pliku_mb`.

**The whole archive: 1,365,071 sheets, ~90.6 TB of source imagery.**

| | sheets | source |
|---|---:|---:|
| `orto` (49 year layers, 1957–2026) | 1,337,084 | 83.3 TB |
| `true_orto` | 27,987 | ~7.3 TB * |

\* `wlk_pliku_mb` is empty for every true-ortho row, so this is extrapolated from 12
sampled `HEAD` requests (mean 274 MB, range 94 MB–1.3 GB). Sizing true ortho properly
needs a `HEAD` pass at ingest.

By resolution — the high-res sheets are a minority by count but dominate by volume:

| `piksel` | sheets | source | mean |
|---|---:|---:|---:|
| 0.25 m | 818,826 | 25.7 TB | 33 MB |
| 0.05 m | 130,818 | 25.6 TB | 205 MB |
| 0.07 m | 90,789 | 15.3 TB | 176 MB |
| 0.10 m | 69,048 | 10.6 TB | 161 MB |
| 0.08 m | 21,198 | 2.4 TB | 120 MB |
| 0.50 m | 213,256 | 2.2 TB | 11 MB |
| all others | 21,136 | 1.5 TB | |

Largest acquisition years: 2017 (13.1 TB), 2024 (11.0 TB), 2018 (9.5 TB),
2025 (8.1 TB), 2022 (6.8 TB).

Other splits that bear on scope: `kolor` is RGB 970,332 / **CIR 341,400** / B&W 53,339
(D24), and `czy_ark_wypelniony` is `NIE` for 42,777 sheets (D25).

### Conversion cost

> **Superseded by measurement.** The projection below is kept for provenance; it
> is wrong in both of its assumptions. See
> [`poc_bbox_results.md`](poc_bbox_results.md), which converted 65 real sheets.
>
> - **~14.8 min/GB does not generalise.** Source compression varies by an order
>   of magnitude across the archive (2001 is uncompressed, 2023 is JPEG q95) and
>   the *target zoom*, not the source, sets how much work there is. That
>   benchmark was also a z21 conversion, so 14.8 min/GB is a z21 rate. Cost
>   scales with **output megapixels**: ~0.39 s CPU and ~162 KB per output
>   megapixel, near-constant across the resolution range.
> - **Output is ~20% of source, not 45%** — though the ratio spans 7%–54% by
>   class, so no single figure is safe.
>
> At the current settings (z21 cap, band-based zoom assignment) the whole archive
> projects to **~49 TB and ~1,500 CPU-days**, or **~40 TB and ~1,210 CPU-days**
> for RGB alone. That is ~2.3× this table's estimate, and the increase is a
> deliberate quality choice rather than a correction: ~1.3× from raising the cap
> to z21 and ~1.35× from never storing imagery coarser than it arrived.

The original estimate: the benchmark in
[`cogs_settings_investigation.md`](cogs_settings_investigation.md)
is 1.08 GB in ~16 min on one CPU, i.e. **~14.8 min/GB**. Assuming output lands at
~45% of source, and 2 convert workers on a 4-CPU VM:

| Scope | sheets | source | output | wall clock |
|---|---:|---:|---:|---:|
| Everything | 1,365,071 | 90.6 TB | ~38 TB | ~440 days |
| ≤ 0.10 m only | 317,126 | 54.8 TB | ~25 TB | ~289 days |
| 0.25 m + 0.50 m only | 1,032,082 | 27.9 TB | ~13 TB | ~147 days |
| 2025 acquisitions | 89,387 | 8.1 TB | ~3.7 TB | ~43 days |
| True ortho only | 27,987 | ~7.3 TB | ~3.3 TB | ~39 days |

No column of that table fits a single VM without a scope decision, which is D1.
Note the lever this reveals: dropping to 25 cm and 50 cm sheets only would be
1.03 M sheets for 27.9 TB — most of the *country*, for a third of the bytes.

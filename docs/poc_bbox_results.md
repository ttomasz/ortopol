# PoC: every RGB sheet over one bbox, converted to COG

## What was run

The bbox from `TODO.md` — [52.198822, 20.868788, 52.210815, 20.893464](https://bboxfinder.com/#52.198822,20.868788,52.210815,20.893464),
about 1.7 × 1.3 km on the western edge of Warsaw — and **every RGB sheet the
catalog has over it**: 65 distinct files, 13.8 GB, acquisitions from 2001 to 2025
at 0.75 m down to 0.05 m. Converted on a 12-core VM, 6 single-threaded worker
processes, WebP quality 85, max zoom 20.

**65 converted, 0 failed, 25.5 min wall clock.** 13.8 GiB of source became
2.72 GiB of COG — **14.79 GB → 2.92 GB** in SI units, a ratio of 19.8%. Every
output validates as a COG with no errors or warnings.

Units matter here because both appear in this file's sources: `wlk_pliku_mb` and
the figures carried over from `cogs_settings_investigation.md` are GiB-based,
while `timings.csv` records bytes. Where this document writes GB it now means
10⁹ bytes.

That first run is not the final state. Three later rounds changed the output and
are recorded below: collar masking and real footprints (visual defects), deeper
overviews (low-zoom aliasing), and a new zoom-assignment rule with max zoom
raised to z21. **The COGs currently on disk predate the zoom rule** — they were
built with `round()` and per-sheet latitude at a z20 cap — so 0.75 m sits at z17
where the rule now says z18, and 0.05 m at z20 rather than z21. Reconverting
needs the sources again, which are deleted after each run.

Output is 19.8% of source overall, but the ratio spans 7%–54% by class, so a
single compression figure is misleading:

| source px | sheets | raw GB | COG GB | ratio | source compression | out zoom |
|---|---:|---:|---:|---:|---|---|
| 0.05 m | 18 | 10.81 | 1.47 | **14%** | JPEG | z20 (capped) |
| 0.10 m | 12 | 2.29 | 0.84 | 37% | JPEG | z20 |
| 0.25 m | 27 | 1.01 | 0.55 | **54%** | JPEG | z19 |
| 0.50 m | 4 | 0.05 | 0.02 | 39% | JPEG | z18 |
| 0.75 m | 4 | 0.62 | 0.04 | **7%** | **none** | z17 |

The 0.05 m class is 73% of the download for 28% of the sheets, and compresses
hardest because the z20 cap discards 4× its pixels before encoding. The 0.75 m
figure is mostly WebP-against-uncompressed, not a real saving. **0.25 m at 54% is
the only honest WebP-against-JPEG number**, since no cap applies to it.

Per sheet, raw spans 11 MB / 62 MB / 1,247 MB (min / median / max) and output
5 MB / 25 MB / 173 MB.

Code: `bbox_poc.py` (select, download, convert, time), `tile_bench.py` (read
latency), `zoom_tradeoff.py` (what one zoom level costs), `latency_sim.py` (reads
over simulated remote storage), `serve_poc.py` (the XYZ endpoint and ranking,
prototyping `src/ortopol/api/tiles.py`), `viewer.html` (OSM basemap plus the
mosaic, for looking at it), `deepen_overviews.py` (retrofits overview depth onto
already-converted sheets), and later `tilesize_bench.py` and `footprint_bench.py`.
Raw per-sheet timings were in `poc_data/timings.csv`.

The scripts lived in `poc/` and their outputs in `poc_data/`. Both were removed
on 2026-11-28, once the code had been ported to `src/ortopol` (the viewer is now
`/viewer`). What each script did is described beside the numbers it produced, and
the command lines are kept under [How it was run](#how-it-was-run).

## Two corrections to `cogs_settings_investigation.md`

Both were found by probing the driver before the long run, and both are silent
failures rather than errors. They matter because that document's conclusions were
reached with `rio_cogeo` profiles, which go to the **GTiff** driver, while
[`D20`](architecture.md) selected the **COG** driver — the option names differ.

1. **The quality option is `QUALITY`, not `WEBP_LEVEL`.** The COG driver rejects
   `WEBP_LEVEL` with `driver COG does not support creation option WEBP_LEVEL`,
   and because GDAL only *warns*, the job succeeds at the default quality of 75.
   Measured on a test raster: `QUALITY=50` → 455 KiB, `QUALITY=95` → 1159 KiB,
   `WEBP_LEVEL=50` → 570 KiB, i.e. exactly what quality 75 produces.
   Confirmed from the other side: finished COGs carry `WEBP_LEVEL: 85` in their
   `Image Structure` metadata when built with `QUALITY=85`.
2. **`ZOOM_LEVEL` is off by one at `BLOCKSIZE=512`.** `GoogleMapsCompatible` is a
   256 px scheme; with 512 px blocks the driver counts levels of the 512 px
   scheme, so `ZOOM_LEVEL=n` lands on standard XYZ zoom `n + 1`:

   | BLOCKSIZE | ZOOM_LEVEL | resulting m/px | standard zoom |
   |---|---|---:|---|
   | 256 | 19 | 0.298582 | z19 |
   | 256 | 20 | 0.149291 | z20 |
   | 512 | 19 | 0.149291 | **z20** |
   | 512 | 20 | 0.074646 | **z21** |

   So `cog_max_zoom = 20` must pass `ZOOM_LEVEL=19`, and the full-sheet outputs
   in `cogs_settings_investigation.md` described as z21 were produced by the
   setting that *reads* as 20. The finished file is self-describing about this:
   GDAL writes `Tiling Scheme ZOOM_LEVEL: 18` while rio-cogeo independently
   reports `MaxZoom: 19` for the same file.

`bbox_poc.py` turned that GDAL warning into an exception
(`_OptionGuard`; `processing/cog.py` keeps the guard), because a silently-ignored encoding option would otherwise cost
a re-run of the whole archive.

A third option behaves the same way and is covered under overview depth below:
**`OVERVIEW_COUNT` is accepted and does nothing** unless `OVERVIEWS` is also set
to `IGNORE_EXISTING`. `_OptionGuard` cannot catch that one, because the option is
genuinely supported — it is simply not consulted.

## The cost model: output megapixels, not source bytes

`architecture.md` costs conversion at **~14.8 min per source GB**. That number
does not generalise, because source compression varies by an order of magnitude
across the archive — the 2001 sheets are uncompressed, the 2023 ones are JPEG q95
— and because the target zoom, not the source, sets how much work there is.

| piksel | sheets | zoom | source | COG | ratio | out MP | s/out MP | min/source GB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 0.05 | 18 | z20 | 10.07 GB | 1.37 GB | 0.14× | 6587 | 0.43 | 4.7 |
| 0.10 | 12 | z20 | 2.13 GB | 0.78 GB | 0.37× | 6239 | 0.37 | 17.9 |
| 0.25 | 27 | z19 | 0.94 GB | 0.51 GB | 0.54× | 4041 | 0.35 | 25.1 |
| 0.50 | 4 | z18 | 0.05 GB | 0.02 GB | 0.39× | 191 | 0.35 | 23.1 |
| 0.75 | 4 | z17 | 0.58 GB | 0.04 GB | 0.07× | 236 | 0.34 | 2.3 |
| **all** | **65** | | **13.77 GB** | **2.72 GB** | **0.20×** | **17294** | **0.39** | **8.1** |

Cost per source GB spans 2.3–25.1, a factor of eleven. Cost per **output
megapixel** spans 0.34–0.43 — near-constant. That is the number to plan with:

> **~0.39 s of CPU and ~165 KB of output per output megapixel.**

Output megapixels are a function of ground area and target zoom alone, both known
before anything is downloaded. Two consequences:

- **Output is 0.20× source overall, not the 45% `architecture.md` assumes.** At
  0.05 m it is 0.14×, because capping at z20 discards three quarters of the
  pixels a z21 output would carry.
- **A sheet's resolution does not predict its cost; its zoom does.** The 0.25 m
  class is *upsampled* 2.12×: a 25 cm sheet's 83 MP of source becomes 177 MP of
  output at z19.

Peak RSS was **208 MB** per worker (mean 185 MB). Against the ~10 GB temp files
and the out-of-memory `rio_cogeo` run in `cogs_settings_investigation.md`, memory
is a non-issue for the COG driver, so worker count can be set by CPU alone — this
box would take 12 workers, not 6.

> **Not true of `write_collar_mask` (added 2026-11-24).** This run had collar
> masking off, and the collar run below only covered sheets up to 160 Mpx. On a
> synthetic sheet of the archive's largest size (43,907 × 47,440, the 0.05 m
> class) the function as written peaks at **23 GB**, since it holds whole-sheet
> boolean arrays. The worker streams it instead: 457 MB with an identical mask.
> See Ingest step 4 in [`architecture.md`](architecture.md).

### Download and conversion are the same speed, which D21 does not expect

[`D21`](architecture.md) keeps download and convert in one task because
"downloads (~2 min) outrun conversions (~16 min)" and would otherwise pile up
unconverted sources until the disk fills. That 8:1 premise does not survive the
z20 cap. Per sheet, on the five ~1 GB sheets:

| sheet | source | download | convert CPU | ratio |
|---|---:|---:|---:|---:|
| 2023, 0.05 m | 1189 MB | 313 s | 293 s | 0.94 |
| 2023, 0.05 m | 1099 MB | 313 s | 288 s | 0.92 |
| 2023, 0.05 m | 1067 MB | 388 s | 298 s | 0.77 |
| 2025, 0.05 m | 1060 MB | 299 s | 293 s | 0.98 |
| 2025, 0.05 m | 1032 MB | 286 s | 288 s | 1.01 |

**Roughly 1:1.** Across all 65 sheets conversion is 1.49× its own download, and
the run came out almost perfectly balanced: 18.7 min of wall-clock download on 4
connections against 18.6 min of conversion on 6 workers, for 25.5 min total.

The conclusion of D21 still holds, but its *reason* changes. Downloads no longer
outrun conversions, so a split pipeline would not fill the disk by rate mismatch;
the argument for one task is now simply that it bounds the lifetime of the ~1 GB
source file to the job that needs it. The practical consequence is different
though: at this ratio the pipeline is network-bound as much as CPU-bound, and
adding convert workers without adding download concurrency buys nothing. GUGiK
gives ~3-4 MB/s per connection and ~16 MB/s across four, so **download
concurrency should scale with worker count**, which the current design does not
provide for.

## What a zoom level costs

Measured by converting the same sheet twice (`zoom_tradeoff.py`):

| source | comparison | out px | out MP | COG size | CPU |
|---|---|---|---:|---:|---:|
| 0.25 m, 2024 | z19 (natural) | 12800 × 13824 | 177 | 28 MB | 0.9 min |
| 0.25 m, 2024 | z18 | 6656 × 7168 | 48 | 11 MB | 0.3 min |
| | **z18 vs z19** | | **0.27×** | **0.38×** | **0.30×** |
| 0.05 m, 2025 | z20 (capped) | 25088 × 27136 | 681 | 165 MB | 4.3 min |
| 0.05 m, 2025 | z21 (natural) | 49664 × 53248 | 2645 | 501 MB | 14.0 min |
| | **z21 vs z20** | | **3.88×** | **3.03×** | **3.25×** |

The z21 row independently reproduces `cogs_settings_investigation.md`: that
document converted a 1.08 GB 5 cm sheet to 49664 × 53248 at q85 in ~16 min for
488 MB, and this run gives 49664 × 53248 in 14.0 min for 501 MB from a 1.03 GB
sheet. So the old benchmark *was* a z21 benchmark, its 14.8 min/GB is a z21 rate,
and **the z20 cap is what makes the archive affordable** — it is 3.25× cheaper in
CPU and 3.03× smaller per sheet, for 9.2 cm ground pixels instead of 4.6 cm.

Zoom choice is where nearly all the money is, and there are two levers, not one.
[`D9`](architecture.md) frames max zoom as z20-vs-z21, but that only bites where
the natural zoom actually exceeds 20, which is just the 0.05 m and 0.03 m classes
— at 52°N even 0.07 m rounds to z20 on its own. Nationally the cap is worth **233
CPU-days** (952 uncapped, 719 capped). Worth noting that the uncapped 952 is
almost exactly the ~954 CPU-days `architecture.md` projected, which is consistent
with its benchmark having been a z21 one.

The larger lever, and the undecided one, is the 0.25 m class: **636,435 sheets,
2.69 M km², 64% of all catalogued area**, which nearest-zoom rounding sends to
z19 — 18 cm ground pixels from a 25 cm source, so roughly **half** of those
output pixels are interpolation (29.6 MP/km² at z19 against 16 MP/km² of source).
Rounding that class down to z18 (37 cm ground) costs 0.30× the CPU and 0.38× the
storage, and nationally takes the job from 719 to **377 CPU-days — a 342-day
saving, half again more than the z20 cap buys.** The price is visibly softer
25 cm imagery at high zoom. That is a product decision rather than a tuning one,
and it deserves its own ID alongside D9.

**That saving was not taken.** It became [`D26`](architecture.md) and was decided
the other way: the rule now rounds *up*, so 0.25 m stays at z19 and the 0.07 m
and 0.08 m classes join it in moving a level higher. The reasoning is below under
"Choosing each sheet's zoom" — in short, rounding down meant storing imagery
coarser than it arrived, and measurement put the cost of dropping a level at
31–37 dB PSNR, which is visible rather than marginal. The 342 days are real and
still available if storage ever outranks fidelity; what changed is the default,
not the arithmetic.

## Tile latency

### Which layer these numbers are

TiTiler serves the tiles but does not read them. Its tile endpoint, in the
installed `titiler.core.factory`, is:

```python
with rasterio.Env(**env):
    with self.reader(src_path, tms=tms, ...) as src_dst:   # reader = rio_tiler.io.Reader
        image = src_dst.tile(x, y, z, tilesize=tilesize)
content, media_type = self.render_func(image, output_format=format, ...)
return Response(content, media_type=media_type, headers=headers)
```

So the raster work is `rio_tiler`, and `tile_bench.py` called the same
`Reader.tile()`. TiTiler adds the `render_func` compression and the FastAPI /
uvicorn round trip on top. The read figures below are therefore a floor twice
over: local files rather than object storage, and read-only rather than
read-plus-encode. The encode column closes the second gap.

Local files, 256 px tiles, GDAL tuned as in [`titiler_notes.md`](titiler_notes.md).

### Per asset, latency is the same order of magnitude but not flat

Single asset, the newest 0.05 m sheet (25088 × 27136, overviews /2 to /64),
sampled over the sheet's own footprint — the test bbox is one tile below z16, too
few to tell a trend from noise. Three passes, first discarded:

| zoom | tiles | warm read p50 | p95 | open+read p50 | KB read / tile |
|---|---:|---:|---:|---:|---:|
| z10 | 1 | 5.92 ms | 6.21 ms | 6.89 ms | 134 |
| z11 | 1 | 5.88 ms | 5.89 ms | 7.24 ms | 134 |
| z12 | 2 | 5.81 ms | 5.91 ms | 6.89 ms | 133 |
| z13 | 4 | 5.86 ms | 7.28 ms | 7.05 ms | 133 |
| z14 | 9 | 5.91 ms | 6.45 ms | 6.97 ms | 130 |
| z15 | 16 | 6.85 ms | 10.84 ms | 8.35 ms | 211 |
| z16 | 49 | 3.30 ms | 13.67 ms | 10.33 ms | 231 |
| z17 | 120 | 1.91 ms | 10.45 ms | 8.88 ms | 223 |
| z18 | 120 | 1.86 ms | 6.54 ms | 7.12 ms | 188 |
| z19 | 120 | 1.86 ms | 2.00 ms | 4.91 ms | 124 |
| z20 | 120 | 1.47 ms | 1.51 ms | 3.71 ms | 72 |

Everything is single-digit milliseconds, but a low-zoom read costs about **4× a
z20 one** (5.9 ms against 1.5 ms), and the bytes explain it. At z20 a tile lands
on one or two 512 px blocks of whichever level matches — 72 KB. At z14 and below a
single tile covers the entire sheet, so the read has to pull the whole smallest
overview and decimate it: 130–134 KB, flat from z14 all the way down to z10,
because below z14 there is nothing smaller left to read. The mid zooms (z15–z17)
are the worst for *variance* — p95 of 10–14 ms — where a tile straddles block
boundaries and pulls four blocks instead of one.

The `open+read` column is the fixed cost an endpoint pays per asset per request:
**~1–2.5 ms** on a local file. That is the number that gets replaced by an HTTP
round trip against object storage, which is what `GDAL_INGESTED_BYTES_AT_OPEN`
and `GDAL_DISABLE_READDIR_ON_OPEN` exist to keep to one.

### Low zoom reads overviews, it does not decimate full resolution

Worth confirming rather than assuming, because it is the difference between a
low-zoom tile being cheap per asset and being unservable. GDAL picks the overview
level itself inside `RasterIO` when the requested output is smaller than the
window, and the bytes it pulls prove it: a z12 tile spans 4.29 billion
full-resolution pixels of this sheet and reads **61 KB**.

Across zooms the bytes read stay flat, which is the signature of one web tile
mapping onto a handful of 512 px blocks from whichever level matches:

| zoom | full-res px under the tile | bytes read | ms |
|---|---:|---:|---:|
| z12 | 4,294,967,296 | 61,078 | 6.9 |
| z14 | 268,435,456 | 58,307 | 6.3 |
| z16 | 16,777,216 | 123,675 | 18.8 |
| z18 | 1,048,576 | 82,024 | 5.9 |
| z20 | 65,536 | 86,120 | 5.9 |

Controlled against the same read with the overviews hidden
(`OVERVIEW_LEVEL=NONE`), decimating the whole sheet to 256 × 256:

| overviews | bytes read | ms |
|---|---:|---:|
| available | 49,252 | 4 |
| `OVERVIEW_LEVEL=NONE` | 101,484,334 | 6,626 |

**2,060× fewer bytes and 1,650× faster.** Two things follow. The overview chain
is load-bearing, so the `OVERVIEWS`/`OVERVIEW_RESAMPLING` settings are a serving
concern and not just an archival one. And the z12 problem measured below is
purely the *number of assets*, not the cost of each: per asset, a z12 read is as
cheap as a z20 one.

The chain bottoms out at the smallest overview — /64 here, 392 × 424, which is
z14 for this sheet. Below that GDAL decimates that smallest level further, still
cheaply. That is also why rio-cogeo reports a `MinZoom` per file.

### Encoding costs as much as reading

`render_func` is the half TiTiler adds, and at high zoom it dominates:

Same tile sets for both formats, p50 over all tiles covering the bbox:

| zoom | tiles | read p50 ms | encode WebP ms | WebP KB | encode PNG ms | PNG KB |
|---|---:|---:|---:|---:|---:|---:|
| z14 | 2 | 7.0 | 4.0 | 4 | 5.7 | 39 |
| z18 | 24 | 5.4 | 5.7 | 12 | 15.1 | 120 |
| z20 | 352 | 1.6 | 5.3 | 9 | 16.9 | 106 |

At z20 a PNG tile costs ~17 ms to compress and 106 KB on the wire against ~5 ms
and 9 KB for WebP — roughly 3× the CPU and 12× the bytes. The source COGs are
WebP already, so **serve WebP tiles**; PNG means paying to re-expand and
re-compress imagery that is lossy regardless. Note the inversion this creates: at
z20 encode (5.3 ms) costs more than three times the read (1.6 ms), so the tile
endpoint is CPU-bound on compression, not on I/O. That reframes
[`D15`](architecture.md) — a tile cache saves mostly encode, and the 512 px
blocks plus overviews have already made the read nearly free.

> **Corrected later.** The 1.6 ms read is `tile_bench`'s warm nearest-neighbour
> read against an already-open dataset. The endpoint's own path opens each asset
> per request and resamples bilinear, so it costs 14.2 ms for read + mosaic
> against 5.2 ms of encode at z20. That makes the tile read-bound after all. See
> "Encode cost per format, and a correction" under the serving API section.

Mosaic over all 65 sheets, newest first, `FirstMethod`, `chunk_size=1`:

| zoom | tiles | p50 ms | p95 ms | assets read (mean) | candidates |
|---|---:|---:|---:|---:|---:|
| z12 | 1 | 520.3 | 520.3 | 65.0 | 65 |
| z14 | 4 | 38.5 | 256.8 | 9.8 | 65 |
| z16 | 20 | 18.3 | 86.4 | 1.9 | 65 |
| z18 | 285 | 11.5 | 28.3 | 1.2 | 65 |
| z20 | 4234 | 10.2 | 19.1 | 1.2 | 65 |

Both predictions in `titiler_notes.md` hold. **The early exit works**: with 65
overlapping candidates, a z18–z20 tile resolves after a mean of 1.2 asset reads,
p50 ~10 ms. **The low-zoom cliff is real**: at z12 every one of the 65 is opened
and the tile takes 520 ms — and that is with 65 candidates over 2 km², where
nationally a z12 tile covers thousands. This is [`D12`](architecture.md), and the
numbers say ship the `MOSAIC_STRICT_ZOOM` floor rather than hope.

The two tables multiply out, which is the useful part: 65 assets × 5.9 ms of
per-asset low-zoom read ≈ 384 ms, against 520 ms measured, the remainder being
the per-asset open and the mosaic's own stacking. So **the cliff is the asset
count, not the per-asset cost** — each of those 65 reads is only ~4× a z20 read.
Nothing about the COG encoding can fix it; only cutting the candidate list can,
which is why the answer is a zoom floor or a precomputed low-zoom pyramid rather
than tuning.

## Simulated high-latency storage

`tc netem` needs NET_ADMIN, which the devcontainer does not have, so
`latency_sim.py` served the PoC's COGs over loopback
HTTP from a handler that sleeps a fixed delay before every response and reads them
through `/vsicurl`. That charges latency **per request** rather than per byte,
which is how object storage behaves, and lets the server count the requests.

Two caveats, both making this optimistic: loopback HTTP/1.1 means
`GDAL_HTTP_MULTIPLEX` and HTTP/2 cannot help as they would against a real
endpoint, and there is no bandwidth limit, so only round trips are modelled.

A first attempt measured 0.2 requests per tile, which is impossible and exposed
the trap: **`/vsicurl`'s cache is process-global and outlives the dataset
handle**, so reopening the same URL replays from memory. Everything below varies
the URL to force a cold read, and reports warm separately.

### A cold tile is three round trips, and two of them are metadata

Single sheet, z20, traced request by request:

```
HEAD                                  -> file size
GET bytes=0-32767                     -> 32 KB of header + IFDs
GET bytes=43319296-43335679           -> 16 KB, the actual data block
```

48 KB moved, of which 32 KB is header. Scaling the delay confirms the model is
`baseline + requests x RTT`:

| per-request delay | z14 cold | z18 cold | z20 cold | requests/tile |
|---|---:|---:|---:|---:|
| 0 ms | 50 ms | 94 ms | 87 ms | 3–4 |
| 20 ms | 111 ms | 172 ms | 147 ms | 3–4 |

Two things that do **not** help, both measured rather than assumed:

- **Raising `GDAL_INGESTED_BYTES_AT_OPEN`.** From 16 KB to 512 KB the request
  count stays at 3.0 while bytes fetched grow from 48 KB to 528 KB. The 32 KB
  `titiler_notes.md` recommends is already enough to avoid a fourth trip for this
  layout; more is waste. (This sheet's tile offset/bytecount arrays are ~55 KB
  across 3,524 internal tiles, so the IFD read does spill past 32 KB at low zoom —
  but the continuation lands in the same request as the smallest overview's data,
  because COG layout puts them adjacent.)
- **`CPL_VSIL_CURL_USE_HEAD=NO`**, which sounds like it removes the HEAD. It
  replaces it with a `GET` of the **whole 141 MB file** to learn the size: still 3
  requests, 141 MB instead of 48 KB.

### What the endpoint actually costs remotely

Mosaic over all 65 candidates, newest first, 25 ms per request:

| zoom | pass | p50 ms | requests/tile | assets read |
|---|---|---:|---:|---:|
| z20 | cold | 124 ms | 3.0 | 1.0 |
| z20 | **warm** | **6 ms** | **0.0** | 1.0 |
| z14 | cold | 662 ms | 44.5 | 9.8 |
| z14 | **warm** | **39 ms** | **0.0** | 9.8 |

The early exit holds up remotely: at z20 only one of the 65 candidates is opened,
so the tile costs 3 round trips rather than 195. At z14 nearly ten assets
contribute and the tile costs 662 ms, which is the low-zoom cliff again, now
multiplied by RTT.

### Could stored metadata remove those requests?

Partly, but not by feeding GDAL. Two of the three cold requests are pure
metadata, and the pipeline either already has both or could: file size is
`output_bytes` on the `sheet` row, and the header is a fixed ~48 KB per sheet.
**GDAL offers no way to inject them** — there is no API for "here is the size and
the first 64 KB", and the one config that claims to skip the HEAD is worse than
the HEAD. So stored metadata pays off only where it avoids the open altogether:

1. **Footprint filtering, already decided.** This is where metadata already earns
   the most: 1 asset opened at z20 instead of 65 is 3 requests instead of 195.
   The PostGIS candidate query in `titiler_notes.md` is the single largest
   remote-storage optimisation in the design, and it is a metadata optimisation.
2. **Cache affinity, not yet considered.** Warm reads cost **zero** requests
   because the `/vsicurl` cache is process-global. Routing tiles for the same
   area to the same worker turns a 124 ms tile into a 6 ms one without storing
   anything new. Worth noting the cache is small by default
   (`CPL_VSIL_CURL_CACHE_SIZE`, 16 MB — roughly 340 sheet headers at 48 KB), so
   it wants raising and it wants affinity to be useful.
3. **Keep the low-zoom levels local.** The smallest overview is ~134 KB per
   sheet; the levels low zoom actually reads are tiny. Storing just those locally
   while the full-resolution bulk lives remote addresses the z14 cliff directly,
   and overlaps with the D12 pyramid question.
4. **Store per-block byte ranges and fetch blocks directly** — the full version
   of the idea, and it does reach one request per tile. Because these COGs are
   WebMercatorQuad-aligned with 512 px blocks, `(z, x, y)` maps onto a known
   internal block, so a stored offset table makes the data fetch a single ranged
   GET. Cost: ~55 KB per sheet, ~17 GB across 307k sheets, which is 0.25% of the
   imagery. Price: writing a COG reader and WebP decode path by hand and giving
   up rio-tiler's mosaicking and resampling. Not worth it before (1)–(3) are
   exhausted.
5. **Tile cache and candidate-set ETag**, already D15 — avoids all of the above
   and answers `If-None-Match` with no storage request at all.

The short version: the remaining metadata win is **not** fetching less per file,
it is opening fewer files and reopening them warm.

## The archived catalog is incomplete, not merely duplicated

`example_data/sheets.csv` has 1,365,071 rows but **1,089,558 distinct download
URLs** — 275,513 duplicate rows, 20.2%, all of them in `orto`. The duplicates are
byte-identical including `dt_pzgik`, which rules out re-registration.

The duplicates turned out to be the visible symptom of a worse problem. Taking
the 2017 layer, which the sweep archived as 148 pages:

| | features |
|---|---:|
| returned by the sweep | 147,937 |
| **distinct** in the sweep | **101,997** |
| the layer actually contains (`RESULTTYPE=hits`) | **147,937** |
| therefore never collected | **45,940 (31%)** |

The sweep requested the right number of pages — 147,937 returned matches the
layer's true size exactly — but spent 46k of those slots on repeats and **never
saw 31% of the features**. One feature came back 7 times. Deduplicating hides
this completely: the result looks like a clean 102k-row catalog.

### Cause, confirmed against the live service

Paging is `STARTINDEX`/`COUNT` over an ordering the server does not hold stable
between requests. Proof: request rows 0–5 and rows 3–8, and compare the overlap.

| sort key | overlap agrees at STARTINDEX 50000 / 78000 | repeatable |
|---|---|---|
| none | **no** / **no** | **no** — the same request twice returns different features |
| `SORTBY=godlo` | yes / yes | yes |
| `SORTBY=url_do_pobrania` | yes / yes | yes |

Without a sort key an *identical* request is not even reproducible. The same
feature `SkorowidzOrtofomapy2017.665416` sits in archived pages 74000, 78000 and
79000, with the same `gml:id` each time.

**The service documents this in GetCapabilities**, which is where it should have
been caught:

```
ImplementsResultPaging   = TRUE
PagingIsTransactionSafe  = FALSE     <- pages are not from a consistent snapshot
ImplementsSorting        = TRUE
ImplementsResourceId     = TRUE
```

### The fix, and two traps in it

1. **`SORTBY` on a unique property.** `url_do_pobrania` is unique within a layer
   (101,997 of 101,997 in 2017). `godlo` is **not**: 7,353 values are shared by up
   to 4 features, leaving 14,929 features in tie groups whose order within a tie
   is still unconstrained, so a page boundary landing inside one re-opens the same
   hole. Sorting by the feature id is not available — `DescribeFeatureType`
   exposes only `godlo, akt_rok, piksel, kolor, zrodlo_danych, uklad_xy,
   modul_archiwizacji, nr_zglosz, akt_data, czy_ark_wypelniony, url_do_pobrania,
   dt_pzgik, wlk_pliku_mb` and `msGeometry`; the `gml:id` is MapServer-generated
   and not a sortable element.
2. **The `next` link does not help.** Responses do carry one, but its parameters
   are just `SERVICE, REQUEST, VERSION, TYPENAMES, COUNT, SRSNAME,
   STARTINDEX=1000` — no cursor, no token. Following it is identical to building
   the URL yourself, and inherits the same instability.

**Verify, don't assume.** `RESULTTYPE=hits` returns an exact `numberMatched` per
layer even though normal `GetFeature` responses report `numberMatched="unknown"`.
`architecture.md` says to fall back to `numberReturned`; that advice holds only
for feature-bearing requests, and relying on it is what let this go unnoticed.
Every sync run should compare distinct features received against the `hits` count
per layer and fail loudly on a shortfall.

### How much is missing, per layer

`RESULTTYPE=hits` against all 50 layers, against distinct URLs held per layer:

| layer | on the server | archived | missing | % |
|---|---:|---:|---:|---:|
| 2017 | 147,937 | 101,997 | 45,940 | 31.1% |
| 2015 | 124,074 | 91,828 | 32,246 | 26.0% |
| 2010 | 81,142 | 57,707 | 23,435 | 28.9% |
| 2023 | 87,500 | 64,077 | 23,423 | 26.8% |
| 2024 | 100,487 | 77,069 | 23,418 | 23.3% |
| 2016 | 92,594 | 69,382 | 23,212 | 25.1% |
| 2025 | 88,648 | 67,899 | 20,749 | 23.4% |
| 2012 | 66,354 | 50,037 | 16,317 | 24.6% |
| 2018 | 69,176 | 53,909 | 15,267 | 22.1% |
| 2019 | 68,041 | 53,606 | 14,435 | 21.2% |
| 2020 | 54,963 | 52,225 | 2,738 | 5.0% |
| 2013 | 55,345 | 52,712 | 2,633 | 4.8% |
| 2014 | 36,663 | 36,513 | 150 | 0.4% |
| **all 50 layers** | **1,365,720** | **1,089,558** | **276,162** | **20.2%** |

**The loss has a threshold.** 33 of the 43 layers measured individually are
*perfectly* complete, and the largest complete one holds 30,858 features; the
smallest lossy one holds 36,663. So paging is stable up to roughly 30 pages and
degrades above it, which is consistent with the backing query switching plan for
large result sets. Every layer over ~55k features lost 20–31%.

Two caveats on that table: the archive was fetched on 2026-09-19, so part of the
2026 layer's 57.6% shortfall (1,126 vs 477) is genuine growth since, and the same
applies in small part to other recent years. For a closed year like 2017, 31% is
not growth.

### This corrects an earlier conclusion in this document

An earlier draft read the duplicates as `architecture.md` *overstating* the
archive — "1.09 M files, not 1.37 M". That was wrong, and wrong in the dangerous
direction. The server holds **1,365,720** features; `architecture.md`'s
1,365,071 is very nearly exact. It matches the CSV's row count only by
coincidence: the sweep requested the right number of pages, so it returned about
one row per existing feature, but 20% of those rows were repeats of features it
had already seen and 20% of the archive was never returned at all.

So the 1.09 M distinct URLs are a floor. Every capacity and cost figure in this
document derives from them and is therefore **~20% low** — the archive-to-truth
scale factor is about **1.25**. The whole-archive projection of 719 CPU-days and
21.3 TB should be read as roughly **900 CPU-days and 27 TB**, and the sheet counts
in the D1 table scale similarly. Re-running the sweep with `SORTBY` is a
prerequisite for trusting any of those numbers to better than that.

## Visual quality: four defects, four different causes

The first run was measured but never looked at. Opening it in a viewer produced
four complaints at once, and they turned out to have four unrelated causes —
worth recording separately, because three of them were in this PoC's own code
rather than in the imagery or the encoding.

| symptom | cause | fix | verified |
|---|---|---|---|
| black fill instead of transparency | source collars are pure black with `nodata` unset | detect the collar at conversion, write it to the mask | 24.7% of source pixels were pure black; mean black fill across 65 outputs is now **0.000%**. Analogue sheets fill with *white* instead and needed a second rule — see B/W below |
| slivers and tiles empty at one zoom but not another | the `LIMIT 20` candidate cap dropped the only sheets with coverage | greedy coverage top-up after the ranked picks | bare cap emptied 22% of a z12 tile; **0.0% loss at every zoom** after |
| two tiles still unfilled | the top-up reasoned on **bounding boxes**, so it believed a tile was covered and dropped the sheets that actually had pixels | derive a real valid-data polygon from the alpha band | `z14/9140/5396` and `z14/9143/5396` were 16.3% and 14.5% transparent; both **0.0%** now |
| soft imagery at high zoom | newest-first ranking served 2024 @ 0.25 m over 2023 @ 0.05 m | zoom-aware ranking, later replaced by the band rule below | affected 4.9% of the test area at z21 |

Collar detection flood-fills inward from all four edges with
`np.logical_and.accumulate`, thresholding at 8/255 in every band — deliberately
near-pure black, since real imagery almost never reaches it and GUGiK's unfilled
areas are exactly 0. It writes a `.msk` sidecar that the COG driver folds into
the alpha band.

The footprint fix is the one worth generalising: **a bounding box is the wrong
shape to reason with.** Reprojected sheets carry transparent collars, collar
masking adds more, and a bbox claims coverage where there is nothing.
[`titiler_notes.md`](titiler_notes.md) says this directly — build the index on
real footprints — and the schema's `geom_footprint` exists for it. Deriving them
by vectorising the alpha band costs 0.9 s for 65 sheets, cached to JSON
afterwards.

The fifth complaint, graininess at low zoom, had nothing to do with any of these.
It is the next two sections.

## Resampling is almost never the answer

rio-tiler defaults to `resampling_method="nearest"`, which looks like an obvious
bug to fix. Setting it to `bilinear` made tiles **1,300× slower**:

| zoom | nearest | bilinear |
|---|---:|---:|
| z12 | 201 ms | >200,000 ms |
| z14 | 39 ms | 50,966 ms |
| z16 and above | ~20 ms | ~26 ms |

**The cause is padding, not reprojection.** This was initially mis-diagnosed as
a `WarpedVRT` built because the source was EPSG:2180 — it is not. These COGs are
already EPSG:3857 (`TILING_SCHEME=GoogleMapsCompatible`), and instrumenting
`WarpedVRT.__init__` shows **zero** are constructed. What actually happens:
`rio_tiler.reader.read` sets `boundless=True` only when the requested window
reaches outside the dataset, and rasterio serves a boundless read by building a
plain `VRTDataset` whose `<ComplexSource resampling="...">` carries the method. A
VRT source does not hand decimation back to the source band's overview-aware
`RasterIO`, so the kernel runs over far more pixels than the 256×256 output
needs. Same sheet, same zoom, one tile inside it and one across its edge:

| z14 tile | nearest | bilinear |
|---|---:|---:|
| interior | 2 ms | 2 ms |
| crosses the sheet edge | 7 ms | 49 ms |

Confirmed from the other direction: the same decimated read done straight on the
dataset, bypassing rio-tiler, costs 3 ms with bilinear against rio-tiler's
301 ms.

Two things that look like they should predict the cost, and do not:

- **Decimation ratio.** On the 0.0746 m sheet, bilinear cost 2.2 ms at ratio 1
  and 2.8 ms at ratio **128**. A ratio threshold is the wrong rule.
- **Zoom.** The cliff falls at z12 for the 1.1943 m class but z13 for the
  others, because it depends on when a tile outgrows the sheet. No fixed zoom
  threshold describes both.

`read_tile` therefore tests overhang per asset. But the more useful finding is
that **it barely matters**: because `TILING_SCHEME` aligns the pixel grid to the
XYZ grid, every zoom lands on an exact overview level and GDAL serves the tile by
reading that level directly. Measured graininess was *identical* at z12 through
z20 with nearest and with bilinear. Only z21 improved (−64%), where there is no
level above native and real interpolation happens.

So `OVERVIEW_RESAMPLING` at write time, not the resampling the tile server asks
for, is what decides how the mosaic looks below native zoom.

## Overview depth decides low-zoom quality

Given the above, low-zoom graininess has to come from a zoom with no exact
overview to read. That is exactly what was happening: **the COG driver stops
adding levels once one would be smaller than `BLOCKSIZE`** (512), which leaves
the coarsest level at z13 or z14 depending on the sheet.

| native res | native zoom | overview factors | coarsest level | first aliased zoom |
|---|---|---|---|---|
| 1.1943 m | z17 | 2, 4, 8, 16 | z13 | z12 |
| 0.5972 m | z18 | 2, 4, 8, 16 | z14 | z13 |
| 0.2986 m | z19 | 2 … 32 | z14 | z13 |
| 0.1493 m | z20 | 2 … 64 | z14 | z13 |
| 0.0746 m | z21 | 2 … 128 | z14 | z13 |

Everything below that gets decimated further at read time, and that is the
aliasing. Adding deeper levels with AVERAGE, measured on one sheet per
resolution class:

| class | z10 | z11 | z12 | z13 | size growth |
|---|---:|---:|---:|---:|---:|
| 0.0746 m | −29% | −39% | −38% | −18% | +0.35% |
| 0.1493 m | −20% | −36% | −34% | −25% | +0.70% |
| 0.2986 m | −25% | −37% | −35% | −25% | +0.70% |
| 0.5972 m | −27% | −44% | −38% | −30% | +2.01% |
| 1.1943 m | −38% | −35% | −26% | −0% | +0.29% |

Graininess as mean |Laplacian|; **lower is better**, so every figure is an
improvement. It is also *faster* — 6–8 ms per tile down to 4–5 ms — because
reading an exact level beats decimating one. The 1.1943 m class shows −0% at z13
because it already had an exact level there, which is the control this prediction
needed.

### `OVERVIEW_COUNT` works, but only with `OVERVIEWS=IGNORE_EXISTING`

This is a third silent trap to add to the two above, and it was initially
recorded here as "the option is accepted and ignored". That was wrong.
`OVERVIEWS` defaults to `AUTO`, which **reuses whatever overviews the source
already has** and never consults the count — so testing the option with a COG as
input makes it look dead. With `IGNORE_EXISTING` the driver builds exactly the
number asked for.

So the deeper levels cost one pass, not two:

- **Free in time**: 11.8 s against 11.9 s for the same sheet, +0.5% size.
- **No extra loss**: the main raster is **bit-identical across all four bands**
  with and without the option, as are the overview levels both variants share.
  It purely appends deeper levels.
- Verified on a GUGiK-shaped input (EPSG:2180, no overviews) so the warp path is
  exercised, not just a COG-to-COG copy.

`creation_options` now passes `OVERVIEW_COUNT = zoom_level - 9`, which puts the
coarsest level at z9 — one past the serving floor, so z10 is itself exact.

`OVERVIEW_QUALITY` needs no setting: it is documented as defaulting to 75, but
that applies only when `QUALITY` is unset, and leaving it alone is bit-identical
to passing 85 explicitly. It does bite when forced (40 → 3.23 MB against 85 →
4.21 MB), and it matters more than it looks, because **everything below native
zoom is served from overviews** — if `QUALITY` were ever unset, the whole mosaic
below native would quietly be quality-75 imagery.

### Retrofitting the existing 65 sheets

For sheets already converted, the deeper levels need two passes: build them with
`IGNORE_EXISTING` on a copy (which needs `IGNORE_COG_LAYOUT_BREAK` and leaves the
file without COG layout), then copy that to a COG with
`OVERVIEWS=FORCE_USE_EXISTING`, which restores the layout and keeps every level.
`deepen_overviews.py` did this.

The cost is a second lossy WebP generation: **PSNR 47.8 dB**, mean absolute
error 0.55/255, max 9 — visually transparent. The alpha band comes through
**bit-identical**, so collar masking survives untouched. Measured on all 67
files: 22.7 min, and the set got *smaller*, 3.87 → 3.72 GB (−4.04%), because
re-encoding at quality 85 more than paid for the extra levels.

On the real mosaic, before and after:

| zoom | z12 | z13 | z14–z19 | z20 | z21 |
|---|---:|---:|---:|---:|---:|
| graininess | **−31%** | **−12%** | ~0% | +5% | −2% |

Exactly as predicted: z12 and z13 had no exact level and gained, z14–z19 already
had one and were untouched. The **+5% at z20** is the re-encode generation loss
showing up at native resolution — the price of retrofitting rather than
converting from source.

## Choosing each sheet's zoom (D26)

The section above on what a zoom level costs left this as "a product decision
that deserves its own ID alongside D9". It now has one, and the rule changed
twice before settling.

### Rounding to nearest was discarding detail in the north

`target_zoom` originally took each sheet's own latitude and rounded to the
nearest zoom. Web Mercator ground resolution is inflated by 1/cos(lat), so the
same source resolution has a different natural zoom at different latitudes — and
where that crosses a half-level, `round()` falls the other way:

- **0.25 m** → z19 south of **53.70° N**, z18 north of it
- **0.5 m** → z18 south, z17 north
- **1.0 m** → z17 south, z16 north

The same boundary for all three, since they are powers of two apart. Rounding
*down* means the stored grid is coarser than the source, so detail is thrown
away. Measured across the catalog, stored resolution ÷ source resolution:

| region | 0.25 / 0.5 / 1.0 m sheets | ratio | source pixels kept |
|---|---:|---:|---:|
| north of 53.70° N | 155,855 | **1.40×** | ~51% |
| south of it | 883,071 | 0.74× | 100% (upsampled) |

So Pomerania and Warmia-Masuria were being stored at roughly **half the pixel
count** of identical imagery elsewhere — not a cosmetic inconsistency, since no
serving change can recover pixels that are not in the COG.

### The rule: bands derived at one reference latitude

Zoom is now a function of `piksel` alone, derived at Poland's southern limit:

```python
LAT_REF = 48.978
natural = math.ceil(math.log2(CELL0 * cos(LAT_REF) / res_m))
zoom = max(MOSAIC_MIN_ZOOM, min(natural, max_zoom))
```

The south is the binding case because ground resolution is coarsest there, so
choosing here guarantees **no sheet anywhere is stored coarser than its source**.
This is a closed form rather than a lookup table on purpose: a table would be
silently wrong for any `piksel` value GUGiK adds later. Verified against all 17
values in the catalog, and the floor matters for hypothetical coarse input —
without it a 20 m source would be clamped to z16 and blown up 64×.

| zoom | EPSG:3857 m/px | ground @49.0° N | @52.2° N | @54.9° N | `piksel` band | values present |
|---|---:|---:|---:|---:|---|---|
| z21 | 0.0746 | 0.049 | 0.0458 | 0.0429 | ≤ 0.098 | 0.03, 0.04, 0.05, 0.07, 0.08, 0.095 |
| z20 | 0.1493 | 0.098 | 0.0915 | 0.0859 | 0.098 – 0.196 | 0.1, 0.15 |
| z19 | 0.2986 | 0.196 | 0.1830 | 0.1717 | 0.196 – 0.392 | 0.2, 0.25, 0.3 |
| z18 | 0.5972 | 0.392 | 0.3660 | 0.3434 | 0.392 – 0.784 | 0.4, 0.5, 0.6, 0.65, 0.75 |
| z17 | 1.1943 | 0.784 | 0.7320 | 0.6868 | 0.784 – 1.568 | 1.0 |
| z16 | 2.3887 | 1.568 | 1.4640 | 1.3737 | > 1.568 | — |

**Nothing in the archive reaches z16.** The coarsest imagery anywhere is RGB at
1.0 m. B/W is the *finest*-bounded of the three colour types despite being the
oldest:

| colour | sheets | years | `piksel` range | coarsest |
|---|---:|---|---|---|
| B/W | 53,339 | 1957–2005 | 0.1 – 0.65 | 0.65 m |
| CIR | 341,400 | 2010–2026 | 0.03 – 0.5 | 0.5 m |
| RGB | 970,332 | 1995–2026 | 0.03 – 1.0 | 1.0 m |

B/W contributes 0.3 m and 0.6 m, which RGB lacks — both land in existing bands.
Its 1957–2005 range is also where nominal GSD is least trustworthy: 1957 aerial
film at a nominal 0.1 m almost certainly does not resolve 10 cm, and 53,339
sheets would otherwise be stored at z20 on the strength of that label.

### Max zoom is z21 ([`D9`](architecture.md)), and z22 is not worth it

z22 would only help the two classes that still lose detail at z21:

| `piksel` | stored/source at z21 | sheets (all colours) |
|---|---:|---:|
| 0.03 m | 1.63× coarser | 1,699 |
| 0.04 m | 1.22× coarser | 499 |
| 0.05 m | 0.98× — already exact | 130,818 |

2,198 sheets, **0.16% of the archive**, for a whole extra pyramid level. The cap
at z21 is therefore the only place anything is stored coarser than its source.

### How much detail a zoom level actually carries

Dropping one level is not free, measured as PSNR between a sheet's finest stored
level and the same view rebuilt from one level down:

| `piksel` | PSNR, one level down | vintage spread |
|---|---:|---|
| 0.05 m | 31.9 dB | 30.3 (2022) … 32.6 (2021) |
| 0.1 m | 35.9 dB | 33.7 (2019) … 37.1 (2013) |
| 0.25 m | 36.2 dB | 33.9 (2020) … 38.2 (2017) |
| 0.5 m | 37.3 dB | one year only (2007) |
| 0.75 m | 31.1 dB | one year only (2001) |

For scale, the WebP re-encode above measured 47.8 dB and is invisible; 31–37 dB
is real, visible information. Two things fall out:

- **Vintage predicts sharpness better than nominal GSD.** 0.25 m from 2011–2017
  measures 36.9–38.2 dB but 2020–2024 measures 33.9–35.9 dB. Newer imagery at the
  same label carries more real detail, so a fixed `piksel` → zoom table will be
  increasingly wrong for future acquisitions in a way a measurement would not.
- **0.75 m is sharp for its label** (31.1 dB) because it arrives *uncompressed*,
  unlike every other class, which is JPEG.

A sharpness check at ingest — choosing the zoom from measured high-frequency
content rather than the `piksel` label — was priced and **rejected for now**: it
landed within 0.5% of the hand-written rule on storage. Its value would be
robustness to future acquisitions, not TB.

### What the rule costs

| policy | RGB projected | vs chosen |
|---|---:|---:|
| `floor()`, 0.05 m at z21 | 20.6 TB | 0.51× |
| `round()`, cap z20 (the first run) | 21.9 TB | 0.54× |
| `round()`, cap z21 | 29.3 TB | 0.73× |
| **bands, cap z21 (chosen)** | **40.2 TB** | 1.00× |

The chosen rule is the most expensive option considered, and that is a deliberate
trade: it is the only one that never stores imagery coarser than it arrived. Most
of the gap to `round()` is 0.07 m and 0.08 m (110,481 RGB sheets) moving up to
z21, and **those two classes were never measured** — they are absent from this
bbox, so every PSNR figure above is for 0.05, 0.1, 0.25, 0.5 and 0.75 m. Sampling
them is the cheapest way to revisit a ~10 TB decision.

## Serving: candidate selection and ranking (D27)

Candidate selection filters on footprint intersection and on
`acquisition_date <= as_of`, then ranks. Three findings shaped the ranking, each
of which killed a design that looked right on paper.

**A hard resolution filter empties historical views.** Restricting candidates to
imagery fine enough for the requested zoom is the obvious reading of the band
rule, and it produces blank tiles: with `as_of=2005` the only imagery that old is
2001 at 0.75 m, which qualifies solely for z17 and below, so z19–z21 returned
nothing at all.

| zoom | as_of 2005 | 2010 | 2015 | 2020 | 2026 |
|---|---|---|---|---|---|
| hard filter, z19–z21 | **0%** | **0%** | 0–100% | 100% | 100% |
| preference with fallback | 100% | 100% | 100% | 100% | 100% |

The band must be a **preference that degrades**, never a filter.

**A flag keyed to the calendar year never fires.** "Acquired in the same year as
`as_of`" reads as equivalent to "current imagery" and is not: only **700 sheets
(0.05%)** of the catalog are from 2026, so on the default layer the flag is false
for every candidate almost everywhere and the ranking silently collapses to plain
recency. Measured, it was byte-for-byte identical to having no flag at all. The
window has to be relative to the newest asset covering *this tile*.

**The band bounds upsampling, it does not equalise detail.** An asset at the
coarse edge of a band has a source 2× coarser than that zoom's grid, so within
one band real detail still varies 2× linear. At z19, 0.25 m delivers **75% less**
detail than 0.05 m (92% less at z20).

### The three rankings

Which trade is right is a product decision, not a correctness one, so the caller
picks:

| ranking | rule | character |
|---|---|---|
| `latest` | newest wins; finest breaks ties | most temporally consistent; will show coarse-but-new imagery |
| `sharpest` | finest wins; newest breaks ties | maximum detail; will show old imagery |
| `balanced` | prefer assets within 1 year of the newest covering this tile **and** inside the band; then newest, then finest | detail where it is visible, recency where it is not |

Delivered on the PoC bbox:

| zoom | ranking | 0.05 m | 0.25 m | mean year |
|---|---|---:|---:|---:|
| z21 / z20 | `latest` | 44.0% | 56.0% | 2024.4 |
| | `sharpest` | 100.0% | 0.0% | 2023.9 |
| | `balanced` | **96.8%** | 3.2% | 2023.9 |
| z19 and below | `latest` | 44.0% | 56.0% | 2024.4 |
| | `sharpest` | 100.0% | 0.0% | 2023.9 |
| | `balanced` | 44.0% | 56.0% | 2024.4 |

`balanced` tracks `sharpest` at z20/z21 and `latest` at z19 and below, which is
the intent — the band does the work where detail shows, recency wins where it
does not. Latency is identical across all three at every zoom (z21 20–21 ms,
z14 102–103 ms), so `sharpest` preferring fine imagery at low zoom costs nothing.

**Why the window is 1 year, and why recency comes before resolution.** Sampled
nationally over 800 z19 tiles, the window's effect is almost entirely at N=0→1,
and N *is* the staleness bound by construction:

| N | winner is finest available | staleness p50 / p90 / max |
|---|---:|---|
| 0 | 54% | 0 / 0 / 0 yr |
| **1** | **68%** | 0 / 1 / **1 yr** |
| 2 | 69% | 0 / 1 / 2 yr |
| 3 | 71% | 0 / 1 / 3 yr |

Tightening the band test instead — preferring only imagery that truly resolves
the zoom — reaches 90% finest and never serves anything more than 2× coarse, but
gets there with **p90 staleness of 7 years and 6% of tiles more than 8 years
stale**. On a layer whose promise is "latest imagery" that is the wrong trade.

Putting acquisition date ahead of resolution inside the preferred set costs
nothing at z20 and z21 and everything at z19, which is where the decomposition
matters:

| zoom | tiles with nothing in the band | of the rest, served >2× coarse **because of date-first** |
|---|---:|---:|
| z21 | 90% (no sub-0.1 m imagery exists there) | **0%** |
| z20 | 65% | **0%** |
| z19 | 0% | **36%** |

So the coarse imagery visible at z21 is 90% "nothing finer exists here", which is
unavoidable and better than a hole, and the ordering choice is confined to z19
and below.

### Endpoint shape

```
/tiles/{ranking}/{z}/{x}/{y}[.{fmt}]        ?as_of=YYYY-MM-DD
```

> **Superseded by [`D30`–`D32`](architecture.md).** The production route is
> `/tiles/{ranking}/{z}/{x}/{y}[@2x].{webp|jpg|png}`. The extension is required,
> because an optional one gives two URLs for one tile and splits the cache. The
> reasoning below about path segments and `as_of` still holds.

No tile-matrix-set segment: WebMercatorQuad is the only scheme that will ever be
served, because the COGs are written to its grid at conversion time. The ranking
is a path segment rather than a query parameter because many CDNs leave query
strings out of the cache key by default, which would let one ranking's tiles be
served for another — `as_of` has the same exposure, so whatever fronts this must
include the query string regardless.

`as_of` filters unconditionally, including on the default layer. It is a no-op
today — the catalog's latest acquisition is 2026-05-26 and nothing is
future-dated — but skipping it would serve imagery from the future the day GUGiK
publishes a planned acquisition.

`?year=` and `?layer=` existed in `serve_poc.py` only,
as scaffolding for A/B screenshots, and must not reach `src/ortopol/api/tiles.py`.

## B/W and the analogue archive (D29)

53,339 sheets are `kolor = B/W`, all of them `zrodlo_danych = Zdj. analogowe`
(scanned film), 1957–2005. Eleven sheets were downloaded and inspected to answer
whether they are usable; the short answer is yes, for **0.52 TB and 19 CPU-days
— 1.1% of the archive's output** — and the reason to bother is `as_of`.

### Why it is worth ingesting: it is most of the 2000s

98% of B/W (52,241 sheets) is from the 2000s, not the mid-century; only 1,076
sheets predate 1995. The value is therefore not deep history but the decade when
RGB coverage was still being built out. Sampling 4,000 points across Poland:

| `as_of` | RGB covers | B/W covers | **B/W only** |
|---|---:|---:|---:|
| 1970 | 0.0% | 0.4% | 0.4% |
| 1995 | 0.0% | 0.7% | 0.7% |
| 2000 | 19.9% | 0.7% | 0.1% |
| **2005** | 29.8% | 81.2% | **67.0%** |
| 2010 | 96.0% | 81.2% | 3.4% |
| 2026 | 100.0% | 81.2% | 0.0% |

For an `as_of=2005` view, **B/W is the only imagery over two-thirds of the
country**. Without it that view shows 30% of Poland; with it, 81%. That makes
B/W a direct enabler of [`D6`](architecture.md) rather than a curiosity. It never
adds coverage where RGB is absent entirely — 0 of 4,000 sample points.

The deep-historical material is real but tiny: 0.4–0.7% of the country,
presumably city surveys.

### Three things differ from RGB, and one of them was a bug

**The collar is white, not black.** Every B/W sheet checked was 0.00%
near-black; the unfilled ones were 71–96% pure white. The existing near-black
rule finds nothing on them:

| rule | collar detected | result after conversion |
|---|---:|---|
| near-black only (≤8) | **0.00%** | **63.3% of the output is opaque white** |
| + bright rule (≥250) | 71.41% | 0.0% opaque white |

`write_collar_mask` now runs both tests and unions the result. The edge
flood-fill constraint matters more for white than for black, because snow,
bright roofs and overexposed film are legitimately near-white: on one sheet
82.1% of pixels were near-white but only 73.7% were reachable from an edge, the
remaining 8.4% being real imagery or enclosed gaps.

`czy_ark_wypelniony` predicts this well — the `TAK` sheets measured 0.0% and
0.9% white, the `NIE` ones 71–96%, which is evidence for
[`D25`](architecture.md).

**Band count is not consistent, and WebP cares.** The 1957 and 2001 B/W sheets
store grey as three identical RGB bands; the 2003 ones are true single-band
grayscale. One band plus `ADD_ALPHA=YES` is two bands, and the driver refuses:
`WEBP driver doesn't support 2 bands. Must be 3 (RGB) or 4 (RGBA) bands`. This
was missed on a first pass that happened to sample six 3-band sheets — the same
"do not generalise from a few files" trap as the resolution classes.

`expand_to_rgb` writes a 3-band DEFLATE intermediate for single-band sources
before anything else runs, so the collar mask and the COG copy both see a
3-band file. Duplicating the band is preferred over compressing grey losslessly
or with JPEG because it keeps one encoder and one output shape for the whole
archive, so the tile server never special-cases band count. Verified end to
end: a 1-band 2003 sheet converts to 4-band RGBA, and the 3-band path is
unchanged.

**The CRS is `ESRI:102173`**, not the EPSG:2178/2180 the RGB sheets use. It
reprojects cleanly — a full conversion produced EPSG:3857 at 0.2986 m with ten
overview levels and `LAYOUT=COG` — but it is a code the pipeline had not seen.

### Nominal `piksel` is trustworthy, which was not the expected answer

Analogue film scanned at a nominal 0.25 m looked like a case where the catalog
label would overstate what was resolved. Measured, it does not.

The method: downsample a crop by *k*, upsample back, and take the RMS residual
as a fraction of the crop's own contrast. Detail that exists at that scale shows
up; detail the optics or scan never captured does not. Calibrated against the
same sheet blurred by known factors, it reads out in metres. Validated on a
known-sharp crop: residual(k=2) goes 0.542 → 0.186 at 2× blur → 0.101 at 4×.

**Scene content dominates, and a first attempt at this was wrong because of it.**
Calibrating every analogue sheet against one digital sheet from elsewhere
reported analogue as 3.5–6× softer than its label. That is an artefact: the
digital reference's own 1× residual ranges **0.164 to 0.522** across sheets,
because farmland has little high-frequency content however sharp it is. The fix
is to calibrate against the digital sheet of the **same godło**, resampled onto
the test sheet's own grid so both probe the same ground scale.

Corrected, with same-location references:

| nominal | analogue sheets | measured | verdict |
|---|---:|---|---|
| 0.5 m | 77,515 | ~0.50 m (1.0×) | label honest |
| 0.25 m | 21,518 | ~0.25 m (1.0×) | label honest |
| 0.20 m, 1957 | ~100 | ~0.33 m (1.7×) | soft at the fine end |

That is **98.6% of all analogue imagery resolving its nominal GSD**, so D26's
band rule needs no colour- or vintage-specific case. The 2003 B/W sheets scored
0.389 and 0.313 against same-location digital references at 0.170 and 0.196 —
above, on the same 0.25 m nominal.

One honest qualification: scanned film carries **grain**, which this metric
cannot distinguish from real detail. A 1.0× reading means *no detectable
softness at nominal scale*, not "sharper than digital", even where the numbers
read that way. That is enough for a zoom decision, which only needs to know the
label is not overstating.

Two things this corrected on the way through. Analogue is **not** a B/W
question — 47,134 of the 100,473 analogue sheets are RGB. And the digital
references themselves measured 1.2–1.3×, so modern imagery is marginally soft
against its own label too; everything is within half a zoom level of its claim,
which is the resolution the band rule works at anyway.

### It cannot share the colour mosaic

With recency ahead of colour, a 2005 B/W sheet outranks a 2004 RGB one and
punches a grey hole. Since 98% of B/W is from the 2000s, that overlap is the
common case. **Colour is therefore the first key in all three rankings**
([`D27`](architecture.md)): RGB outranks B/W and CIR outright, and non-colour
imagery contributes only where no RGB covers the pixel. The fallback is per
pixel rather than per tile, so `as_of` views stay populated instead of choosing
between a grey tile and a hole.

`balanced` additionally measures its recency window against the newest *colour*
sheet when one exists, so a stray recent B/W sheet cannot shrink the window and
push every RGB candidate out of the preferred set.

This ranks CIR last rather than excluding it, which is weaker than
[`D24`](architecture.md) asks — infrared beside RGB reads as a rendering bug
even in the gaps. Excluding it belongs in the catalog query, not the ranking.

### Caveats

Eleven sheets, four analogue/digital pairs with same-location references, and
only two acquisition years for the 0.25 m case. The sharpness metric normalises
for contrast but remains content-sensitive, which is exactly the error that
wrecked the first attempt, so the 1.0× findings are "no softness detected"
rather than a measured MTF. A proper answer would be slanted-edge MTF on
identifiable targets, which needs a human to pick the edges. The coverage
sampling uses catalog **bounding boxes**, not real footprints.

## What this means for the national archive (D1)

Projected with the measured 0.39 s/MP and the per-class KB/MP from the table
above, over the covered area of every deduplicated catalog row (sheet bboxes,
+15% for the tile-aligned padding and collar measured here), at this PoC's zoom
caps:

| scope | sheets | area km² | out MP | CPU days | 6 workers | 12 workers | output |
|---|---:|---:|---:|---:|---:|---:|---:|
| everything (all colours, all years) | 1,089,558 | 4,256,473 | 159 M | 719 | 120 d | 60 d | 21.3 TB |
| RGB only, all years | 769,440 | 2,823,587 | 119 M | 535 | 89 d | 45 d | 16.1 TB |
| RGB, newest per godło | 306,967 | 832,397 | 47 M | 211 | 35 d | **18 d** | **6.7 TB** |
| RGB, newest per godło, filled only | 291,983 | 789,478 | 45 M | 203 | 34 d | 17 d | 6.4 TB |

`architecture.md` put the whole archive at ~440 days on 2 workers (~954 CPU-days)
and ~38 TB. Measured, it is **719 CPU-days and 21.3 TB** — the difference is the
z20 cap and output landing at 0.20× source rather than 0.45×.

### Superseded by the zoom rule and the z21 cap

The table above is at this PoC's original settings: `round()` on each sheet's own
latitude, capped at z20. [`D9`](architecture.md) is now z21 and the zoom rule is
the band rule in D26, which raises both figures substantially. Recomputed over
all 1,365,071 catalog rows on one consistent basis, so the three rows are
directly comparable:

| scope | rule | out MP | CPU days | output |
|---|---|---:|---:|---:|
| all colours | `round()`, cap z20 | 187 M | 842 | 28.5 TB |
| all colours | `round()`, cap z21 | 243 M | 1,097 | 37.1 TB |
| all colours | **bands, cap z21** | **332 M** | **1,499** | **49.1 TB** |
| RGB only | `round()`, cap z20 | 139 M | 629 | 21.9 TB |
| RGB only | `round()`, cap z21 | 188 M | 850 | 29.3 TB |
| RGB only | **bands, cap z21** | **268 M** | **1,210** | **40.2 TB** |

The first row reconciles with the 21.3 TB above: this basis counts the full
catalog rather than the 1,089,558 archived URLs, which is the ~1.25× the
completeness section says to apply. So the two methods agree to within ~8%, and
the honest headline for the **current** settings is **~49 TB and ~1,500 CPU-days
for everything, ~40 TB and ~1,210 CPU-days for RGB** — roughly 2.3× the original
projection, of which about 1.3× is the z21 cap and 1.35× is never storing
anything coarser than its source.

These use per-class KB/megapixel fitted on the 65 measured sheets (median error
12–18%), a +15.2% calibration for tile-grid padding, and a 0.76-per-level
correction because upsampled pixels interpolate and compress better — that last
factor comes from the z21 A/B, so it rests on **two sheets**. Treat the TB
figures as ±15% and the ratios as firmer.

Split by colour, at the current settings:

| colour | sheets | out MP | CPU days | output | zooms used |
|---|---:|---:|---:|---:|---|
| RGB | 970,332 | 268 M | 1,210 | 40.25 TB | z17–z21 |
| CIR | 341,400 | 60 M | 270 | 8.28 TB | z18–z21 |
| **B/W** | **53,339** | **4 M** | **19** | **0.52 TB** | z18–z20 |

This makes [`D1`](architecture.md) sharper rather than blurrier: at 49 TB for
everything, "newest RGB coverage only" stops being one option among several and
starts being the only one that fits on a single disk. It also makes
[`D24`](architecture.md) (CIR) the second-largest scope lever after the zoom
rule, at 8.28 TB — while B/W, the oldest and least obviously useful imagery, is
cheap enough at 0.52 TB that excluding it saves nothing worth the lost `as_of`
coverage.

**These rows are ~20% low.** They are computed over the 1,089,558 distinct URLs
in the archived catalog, which the completeness check above shows is 276,162
features short of what the service holds. Multiply by ~1.25 for the true archive:
~900 CPU-days and ~27 TB for everything, ~264 CPU-days and ~8.4 TB for newest RGB
coverage. The *ratios* between scopes, and every per-pixel figure, are unaffected
— the shortfall is a missing-rows problem, not a measurement error. Memory measurements say this box runs 12 workers rather than 6, which
halves every wall-clock column again (network permitting — see the 1:1 ratio
above).

Rounding the 0.25 m and 0.50 m classes *down* one zoom, as argued above, roughly
halves the whole job:

| scope | at PoC zooms | rounded down | |
|---|---:|---:|---|
| everything | 719 d / 21.3 TB | **377 d / 12.1 TB** | 52% of the CPU |
| RGB only | 535 d / 16.1 TB | 319 d / 10.3 TB | 60% |
| RGB, newest per godło | 211 d / 6.7 TB | 162 d / 5.4 TB | 76% |

The decision-relevant row is the third: **newest RGB coverage of Poland is
211 CPU-days and 6.7 TB** — 35 days on 6 workers, 18 on 12, or ~5 months of
evenings on one core. Rounded down as above it is 162 CPU-days and 5.4 TB. That
is a scheduling decision rather than a hardware purchase. Caveat on that row: "newest per godło" is an
approximation, because the 0.05 m sheets use a different identifier scheme
(`7.173.19.20.3`) from the 1:5000 godła (`N-34-138-B-d-1-3`), so grouping by
godło mixes two grids and can pick a 0.25 m sheet where a newer 0.05 m one exists
under a different key. A real "newest coverage" selection needs PostGIS geometry,
not string grouping — but the order of magnitude holds.

## Serving API: the measurements behind D30–D36

The public API was designed against measurements rather than defaults; the
decisions are in [`architecture.md`](architecture.md). All timings are warm
local reads on the dev VM unless marked otherwise. Where storage matters they
are a floor, not a production figure (D2 is open).

### Tile size: 512 px costs ~1.45× less per area, and saves no bytes

`tilesize_bench.py` compared one 512 px tile at
z−1 with its four 256 px children at z. Same ground, same pixels on screen.
It ran through `serve_poc`'s own `candidates`, `read_tile` and a WebP encode.
Mosaic over the 65 sheets:

| 256 zoom | units | 1×512 p50 | 4×256 p50 | ratio | files opened, 512 / 4×256 | KB, 512 / 4×256 |
|---|---:|---:|---:|---:|---:|---:|
| z16 | 9 | 65 ms | 99 ms | 1.52× | 1.8 / 5.4 | 66 / 67 |
| z18 | 80 | 59 | 84 | 1.42× | 1.2 / 4.6 | 41 / 41 |
| z19 | 285 | 51 | 76 | 1.48× | 1.2 / 4.4 | 26 / 26 |
| z20 | 1073 | 36 | 53 | 1.48× | 1.1 / 4.3 | 12 / 12 |

- **The single-sheet mode agrees.** Across all five output classes (0.0746–1.194 m), 512 wins by 1.3–1.8× wherever tiles have content.
- **The saving is per-tile fixed cost**, not encode: about 4× fewer file opens, candidate queries and encoder setups. Encode itself scales with pixel count.
- **Per request, 256 arrives sooner.** At z20 a 256 tile takes ~13 ms against ~36 ms for one 512 tile, and browsers fetch the four 256 tiles in parallel.
- **The worst 512 tiles are worse:** z15 p95 was 464 ms against 244 ms for 256, though that sample is only 4 tiles.

**Decision:** both sizes, with 256 as the default and 512 at `@2x` (D31). That's because of the editors:
- **iD** treats every custom background as 256 px. `rendererBackgroundSource.Custom` passes only the template, and `update_imagery.js` ignores ELI's `tile-size` except for two hardcoded layer IDs.
- **JOSM** reads `tile-size` from imagery entries, but its "Add TMS" dialog has no tile-size field.

### Encode cost per format, and a correction

rio-tiler's default encoder settings (WebP q75, PNG zlevel 6, JPEG q85) over mosaicked PoC tiles, as p50 per tile:

| | WebP | PNG | JPEG |
|---|---|---|---|
| z18, 256 px | 5.5 ms / 11 KB | 18.3 ms / 123 KB | 0.8 ms / 17 KB |
| z20, 256 px | 4.5 / 5 | 15.7 / 76 | 0.7 / 10 |
| z20, 512 px | 17.8 / 25 | 64.0 / 333 | 2.1 / 47 |

- **JPEG encodes ~6× faster than WebP, at ~2× the bytes, and has no alpha.** Decoded, it has 3 bands, and gaps come out near-black (mean RGB 14).
- **PNG is 3.5× WebP's CPU at 10–15× its bytes.** It's kept because JOSM can't decode WebP without the ImageIO plugin, and a WebP layer [fails silently](https://josm.openstreetmap.de/ticket/24106) there.

**Correction to "Encoding costs as much as reading" above:**
- **That section's read figure doesn't hold for the endpoint.** It used `tile_bench`'s warm nearest-neighbour reads, against one dataset already open. The endpoint's own path, `serve_poc.read_tile` (open per asset, bilinear unless the tile overhangs), costs more.
- **Per 256 tile, p50, ranking `balanced`:**

  | zoom | candidate query | read + mosaic | WebP encode |
  |---|---:|---:|---:|
  | z14 | 1.1 ms | 27.0 ms | 6.5 ms |
  | z18 | 0.2 | 15.2 | 5.6 |
  | z20 | 0.2 | 14.2 | 5.2 |

- **So encode is about a quarter of a tile,** and JPEG saves ~23% of a tile's total cost, not ~3×.

### Attribution from footprints alone

`/point` and the date overlay answer "which sheet is here" without reading a COG. That holds only if footprints reproduce what `FirstMethod` does pixel by pixel. `footprint_bench.py` tested that:
- It renders each tile with a pixel-selection method that records which asset filled each output pixel. That's the truth, resampling included.
- It scores every pixel against "first ranked sheet whose footprint contains it". Render and footprints share one ranked list, so ranking effects are excluded.

**Sample:** 150 tiles per zoom on the PoC bbox, plus the two-sheet 0.05 m layer at z20–z21.

| zoom | footprints | pixels right | wrong: distance p50 | p99 | tile list exact, tiles with ≥2 sheets |
|---|---|---:|---:|---:|---:|
| z18 | PoC (512 px preview, 15 m) | 99.750% | 1.46 m | 4.03 m | 66.7% |
| | **1 m, 1 px simplify** | **99.964%** | 0.37 m | † | **100%** |
| | 0.3 m | 99.989% | 0.37 m | † | 33.3% |
| z19 | PoC | 99.766% | 1.46 m | 4.21 m | 77.8% |
| | **1 m** | **99.961%** | 0.18 m | 0.92 m | 77.8% |
| | 0.3 m | 99.990% | 0.18 m | † | 33.3% |
| z20 | PoC | 99.736% | 1.28 m | 4.30 m | 83.3% |
| | **1 m** | **99.922%** | 0.27 m | 0.92 m | 83.3% |
| | 0.3 m | 99.984% | 0.09 m | † | 16.7% |
| z21 (0.05 m layer) | PoC | 99.534% | 1.10 m | † | – |
| | **1 m** | **99.938%** | 0.23 m | 0.59 m | – |
| | 0.3 m | 99.985% | 0.05 m | 0.23 m | – |

† The wrong pixels went to a sheet that supplied nothing in that tile, so there's no real boundary to measure a distance to.

**What the table shows:**
- **The PoC footprints are rectangles,** 5 vertices for every sheet once simplified at 15 m.
- **1 m footprints cut wrong pixels 4–8×,** and keep the bulk of the error under a metre.
- **0.3 m is finer per pixel but worse for tile lists.** Its outlines follow edges closely, so it produces more edge slivers: strips that add a sheet to a tile's list when it supplied nothing there.
- **No variant ever dropped a sheet that had real pixels in the tile.**
- **Build cost per sheet:**

  | footprints | time | vertices | size |
  |---|---|---|---|
  | 1 m | 0.14–1.2 s | ≤147 | ≤2.3 KB |
  | 0.3 m | 0.8–3.4 s | ≤714 | ≤11 KB |

  Footprints are built while the COG is still on local temp disk, so storage latency doesn't apply.

**Mechanisms, each checked against the data:**
- **The 3.86% miss on `19/292536/172686`** was a PoC rectangle claiming area its sheet doesn't have. The sheet's native alpha was 0 at all 51 sampled pixels, yet the rectangle claimed 100% of them; the 1 m footprint claims 0.8% and 0.3 m claims 0%.
  - It didn't reproduce when candidates came from bounding boxes, because the two 2025 0.05 m sheets **tie** on date, resolution and colour.
  - `rank` then keeps input order. The candidate query needs a final `id` tie-break, or the ETag and the winner along a shared edge depend on query order.
- **The alpha threshold is irrelevant.** `alpha > 0` and `alpha ≥ 128` gave byte-identical footprints. Alpha is binary at the overview levels read, which disproves a theory that AVERAGE overviews push outlines outward.
- **The remaining errors are a band of a few tenths of a metre along sheet edges.** At z20 that's ~5 px, which is where both the "extra" sheets in tile lists and the † cases come from. Every one of them was ≤171 px (0.26% of a tile), so a 0.5% minimum share removes them and still keeps a real 3.86% contributor.
- **Not covered:** B/W sheets (the PoC has none), and areas beyond this one.

### HTTP caching: what changes, and how much a render cache would save

**Change rate**, from the catalog by `dt_pzgik`, over the 157 weeks to 2026-09-19:
- 67 weeks had no new sheets at all.
- New RGB sheets per week: p50 74, p90 3,114, max 22,514.
- Their bounding-box area per week, as a share of Poland: p50 0.04%, p90 2.84%, max 35.6%, mean 1.43%.
- Registration lags acquisition by a p50 of 287 days (p90 364).
- One sheet touches 4,074 tiles from z12 to z21 for 0.05 m, or 50,033 for 0.25 m.

So a rendered tile stays valid for weeks to months. Revalidation is cheap: a `304` costs the candidate query and touches no COG.

**Render cache**, using OSM's [published tile logs](https://planet.openstreetmap.org/tile_logs/) as a stand-in for traffic:
- One day (2026-10-24), Poland bbox, z12–z19: **83.9 M requests**. The logs list only tiles with ≥10 requests that day, so real hit rates are lower than shown.
- Thinned to smaller scales, with a render cache keeping each tile for one day:

  | share of OSM's traffic | requests/day | hit rate | render CPU-h/day, no cache → cache |
  |---|---:|---:|---|
  | 1% | 838 k | 57.2% | 15.0 → 4.5 |
  | 0.1% | 84 k | 24.4% | 1.5 → 1.0 |
  | 0.01% | 8.3 k | 6.2% | 0.1 → 0.1 |

- **A render cache pays off only above roughly 1 req/s.**
- **The no-invalidation design for it** is nginx `proxy_cache` with `proxy_cache_revalidate`. Expired entries are revalidated against the ETag, so a tile re-renders only when its candidates actually changed.
- **Its value depends on traffic and storage,** both parked (D15).

### Low zoom: overviews make each read cheap, not each tile

National catalog, RGB, newest first, sampled tiles. "Shows" was sampled on a 128×128 grid per tile, so at z4–z6 those counts are lower bounds.

| zoom | candidate sheets per tile, p50 / max | sheets that show, p50 / max | tiles completely covered |
|---|---:|---:|---|
| z5 | 487,070 / 824,156 | ≥4,470 / ≥7,747 | 0 of 2 |
| z8 | 22,204 / 50,902 | 1,776 / 2,500 | 15 of 34 |
| z10 | 1,470 / 3,603 | 132 / 209 | 28 of 34 |
| z11 | 554 / 1,238 | 41 / 50 | 31 of 34 |
| z12 | 166 / 527 | 12 / 66 | 28 of 29 |

- **Partly covered tiles never fill,** so `FirstMethod`'s early exit never fires and every candidate is opened. A live z5 tile is hours of reads.
- **The live mosaic therefore starts at z12** (D12). Border tiles there should be rendered from the footprint walk's list of sheets that show, not from every candidate.

**For the deferred pyramid:**
- z4–z11 is 4,294 tiles over the Poland bbox. It can be built by downscaling from z12.
- **GUGiK's source GeoTIFFs** have internal overviews down to /516–/1045 and their server answers range requests (`206`). Reading a ~47 m version of a 0.25 m sheet remotely took 1 HEAD + 7 GETs, 128 KB, 0.6–1.3 s; a 0.05 m sheet took 22 requests, 536 KB, 3.1–4.1 s.
- That route was not chosen, because the whole country will be converted anyway.

### The overlay: how many labels a tile can carry

National catalog, `latest` ranking, a 32×32 grid of points per tile:
- **z12:** p50 4 dates per tile, with essentially nothing too small to label. **That is why the overlay starts at z12.**
- **z10:** year labels fit, but that means 18–27 labels per tile.
- **z9 and below:** a fifth to a third of the tile can't be labelled.

What the overlay should draw is deferred (D38).

## What this does not answer

- **WebP quality.** 85 is still carried over from
  `cogs_settings_investigation.md`'s crop benchmark; that document's open
  questions on 80/85/88/90 and alpha-vs-mask ([`D7`](architecture.md),
  [`D8`](architecture.md)) are untouched. The imagery *has* now been looked at —
  see the four defects, overview depth and the rankings above — but by
  graininess, transparency and PSNR, never by eye against a reference.
- **0.07 m and 0.08 m imagery.** Absent from this bbox, so unmeasured, and they
  are 110,481 RGB sheets and most of the ~10 TB gap between the band rule and
  `round()`. Sampling them is the cheapest open experiment in this document.
- **Whether the z21 cap is visually worth it.** The A/B layer exists and the
  numbers are in; nobody has given a verdict by eye.
- **Sharpness-based zoom selection.** Priced (within 0.5% of the hand-written
  rule) but not built. Its value would be robustness to future acquisitions
  whose nominal `piksel` overstates what they resolve — which the vintage spread
  above shows is already happening.
- **Real object storage.** Remote reads are simulated over loopback with a
  per-request delay, which models round trips but not bandwidth, HTTP/2
  multiplexing, or a provider's own tail latency.
- **HTTP.** Read and encode are measured; FastAPI/uvicorn request handling and
  the network are not, so no figure here is an end-to-end tile latency.
- **`true_orto`.** Excluded by the RGB filter and by this bbox; its sizes are
  still unmeasured, and `wlk_pliku_mb` is empty for every one of its rows.
- **Contention.** CPU times come from 6 workers sharing memory bandwidth on one
  box, so 0.39 s/MP includes a realistic amount of contention but is not a clean
  single-process figure.
- **Low-zoom serving.** The *quality* half is solved — deeper overviews removed
  the aliasing, and cheaply. The *cost* half is now measured nationally (see
  "Low zoom" under the serving API) and settled for now: live from z12, `400`
  below, with a z4–z11 pyramid deferred ([`D12`](architecture.md),
  [`D37`](architecture.md)).
- **End-to-end attribution at national scale.** Footprint accuracy is measured
  on this bbox only, with no B/W sheets.
- **Ranking at national scale.** The three rankings are measured on 65 sheets
  over 1.7 × 1.3 km, plus catalog-geometry sampling for the window size. The
  sampling uses sheet **bounding boxes**, not the real footprints the server
  uses, so it overstates how often sheets compete for the same pixels.

## How it was run

The scripts are no longer in the repo; these are the commands the numbers above
came from, kept for their parameters.

```bash
python poc/bbox_poc.py select                      # 65 sheets, 13.7 GB, per-year
python poc/bbox_poc.py run --jobs 6 --quality 85   # 25 min, writes timings.csv
python poc/bbox_poc.py report                      # the table above
python poc/tile_bench.py single --zooms 10,12,14,16,18,20          # per-asset
python poc/tile_bench.py single --zooms 14,18,20 --encode webp   # + render_func
python poc/tile_bench.py mosaic --zooms 12,14,16,18,20
python poc/zoom_tradeoff.py --godlo N-34-138-B-d-1-3 --year 2024 --zooms 19,18
python poc/latency_sim.py --latency 0,20,50 --zooms 14,18,20 --trace

python poc/deepen_overviews.py poc_data/cog poc_data/cog_z21 --jobs 6
python poc/serve_poc.py --port 8000 --format png

python poc/tilesize_bench.py single                # 256 vs 512, all five classes
python poc/tilesize_bench.py mosaic                # 256 vs 512, endpoint shape
python poc/footprint_bench.py                      # footprint precision vs the render
```

The other serving-API numbers came from short ad-hoc scripts: the per-format
encode, the endpoint cost split, the catalog change rate, the OSM-log cache
replay, the low-zoom and overlay counts, and the GUGiK remote reads. They are
not kept in the repo; each method is described beside its table.

`serve_poc.py` printed one XYZ template per ranking, and its viewer at `/` had a
ranking selector; `?as_of=YYYY-MM-DD` worked on every tile URL.

Outputs went to `poc_data/` (gitignored). Sources were deleted after each
conversion unless `--keep-source` was passed, which is what kept peak disk near the size of
the in-flight sheets rather than the 13.8 GB total: observed mid-run were 1.1 GB
of sources and 1.5 GB of GDAL scratch alongside the growing output. GDAL's temp
files went to `CPL_TMPDIR`, set to `poc_data/tmp`. The architecture doc's ~10 GB of
scratch per concurrent job did not appear in any sample taken during the run —
1.5 GB covered all six workers — though disk was sampled rather than watched, and
that figure came from `rio_cogeo`, which this PoC does not use.

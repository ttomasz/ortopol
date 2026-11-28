# GeoTIFF → Web-Mercator COG (WebP): settings test

Source: `83235_1485377_N-34-138-B-d-3-1.tif`: 43907×47440 px, RGB uint8, 5 cm, EPSG:2180,
JPEG/YCbCr q95 compressed, no nodata, no alpha channel (≈1.08 GB on disk, ≈6.2 GB uncompressed).

Tools: rio-cogeo 7.0.2, rasterio 1.5.1 (GDAL 3.12 from the wheel, WebP supported).

> **Read this with [`poc_bbox_results.md`](poc_bbox_results.md).** Everything
> below was benchmarked against `rio_cogeo` profiles, which go to the **GTiff**
> driver. [`D20`](architecture.md) then chose the **COG** driver, where some
> option names differ — and GDAL only *warns* about an option it does not
> recognise, so the mistakes are silent rather than loud. Three carry over:
>
> 1. **`WEBP_LEVEL` does nothing on the COG driver; use `QUALITY`.** The driver
>    rejects `WEBP_LEVEL` and the job succeeds at the default quality of 75.
>    Confusingly, a finished file then reports `WEBP_LEVEL: 85` in its
>    `Image Structure` metadata when built with `QUALITY=85`, so the name below
>    is right for *reading* a file and wrong for *writing* one.
> 2. **`ZOOM_LEVEL` is off by one at `BLOCKSIZE=512`**, so the full-sheet
>    outputs described below as z21 were produced by the setting that reads as
>    20.
> 3. **`OVERVIEW_COUNT` is accepted and ignored** unless `OVERVIEWS` is also set
>    to `IGNORE_EXISTING`. Without it the driver stops adding overview levels at
>    `BLOCKSIZE`, which leaves the coarsest level around z13 and every zoom below
>    that visibly aliased.
>
> The quality questions this document leaves open (80/85/88/90, alpha vs
> internal mask — [`D7`](architecture.md), [`D8`](architecture.md)) are still
> open; the PoC carried 85 forward without re-testing it.

Files:
- `cog_convert.py` holds all tested setting sets (`SETTINGS`) and the `convert()` function.
- `run_review.py` converts the sheet with sets B, D, K and J into `cog_review/`, one CPU per job, and writes `timings.csv`.

## Three problems with the default settings

1. **Black corners after reprojection.** The source has no nodata value and no alpha channel, so the
   rotated corners of the reprojected image come out as *opaque black* (about 11% of the test crop).
   `add_mask=True` does **not** fix this. What works is wrapping the source in `WarpedVRT(src, add_alpha=True)`
   and passing that to `cog_translate`.
2. **The `quality` key is ignored for WebP.** With `profile.update({"quality": 85})` you silently get the
   default (75). Use `WEBP_LEVEL` for WebP and `JPEG_QUALITY` for JPEG.
3. **`web_optimized=True` is deprecated.** Pass `tms=morecantile.tms.get("WebMercatorQuad")` instead.

## Recommended baseline (set B)

```python
profile = cog_profiles.get("webp")          # 512x512 blocks, pixel interleave
profile.update({"WEBP_LEVEL": 85})          # 80–90 still under review
# NB: on the GDAL COG driver this option is `QUALITY`; `WEBP_LEVEL` is silently
# ignored there and you get quality 75. See the note at the top.
with rasterio.open(src) as s, WarpedVRT(s, add_alpha=True) as vrt:
    cog_translate(vrt, dst, profile,
        tms=morecantile.tms.get("WebMercatorQuad"),
        zoom_level_strategy="auto",          # → z21: 7.5 cm Web-Mercator px ≈ 4.6 cm ground at 52°N
        resampling="bilinear",               # reprojection
        overview_resampling="average",
        in_memory=False,
        config={"GDAL_NUM_THREADS": "1",     # prod = single CPU
                "GDAL_TIFF_INTERNAL_MASK": "TRUE", "GDAL_CACHEMAX": 2048})
```

## Benchmark on an 8192×8192 crop (≈410×410 m)

Quality is measured against a lossless reprojection that uses the same resampling (PSNR on valid pixels,
SSIM on a 2048² window). Tile reads use rio-tiler with 256 px tiles on a warm local file. Conversion time
is left out because this run used multiple threads and the machine was busy. See the full-file timings below.

| Set | Settings | MB | PSNR dB | SSIM | Notes |
|---|---|---:|---:|---:|---|
| A_defaults | q75, nearest warp + nearest overviews | 13.6 | 35.9 | 0.954 | what the default `-p webp -w` gives |
| **D_q80_bilinear** | q80, bilinear + average | **13.2** | **38.2** | 0.966 | smaller *and* better than A |
| **B_q85_bilinear** | q85, bilinear + average | **16.3** | **39.7** | 0.972 | recommended baseline |
| **K_q88_bilinear** | q88, bilinear + average | **19.0** | **40.9** | 0.975 | |
| **J_q90_bilinear** | q90, bilinear + average | **21.4** | **41.7** | 0.978 | |
| C_q90_cubic | q90, cubic warp | 23.3 | 41.5 | 0.977 | cubic is about 9% bigger than J with no gain |
| E_q85_z20 | q85, max zoom 20 (≈9 cm ground) | 5.9 | 38.1* | 0.971 | ⅓ of B's size but half the resolution. *measured against a z20 reference |
| F_q85_256 | B with 256 px blocks | 16.6 | 39.8 | 0.972 | 2× slower to build. z19 tile read took about 440 ms (reproducible) vs about 2 ms |
| G_q85_mask | B with 3-band WebP + internal mask | 16.3 | 39.7 | 0.979 | same as B, slightly faster reads (1.1 vs 1.7 ms) |
| H_jpeg_q85 | JPEG YCbCr q85 + mask | 22.4 | 41.0 | 0.984 | WebP q88 matches its PSNR at 15% smaller size |
| I_webp_lossless | WebP lossless | 100.1 | ∞ | 1.0 | about 6× the size of B |

Takeaways:
- **Resampling matters more than the quality level.** Never use `nearest` for aerial imagery; use bilinear
  for the reprojection and average for the overviews.
- **WebP beats JPEG**, at about 15% smaller files for the same quality.
- **Keep 512 px blocks.**
- **Alpha band (B) vs internal mask (G)** give the same size and quality. Choose based on client compatibility
  (the alpha band is the safer choice for web viewers).
- **Zoom 20 vs 21** is a product decision (4.6 cm vs 9 cm ground pixels), not a tuning one.

## Full-sheet conversions for manual review (single CPU)

Run with `python run_review.py` (outputs go to `cog_review/`). Each job is pinned to one core with
`GDAL_NUM_THREADS=1`. The four jobs ran at the same time on separate cores, so they shared disk and memory bandwidth.

<!-- TIMINGS -->
| Output | Tool | Wall time | CPU time | Size | Status |
|---|---|---:|---:|---:|---|
| `GDAL_q80_bilinear.tif` (≈D) | GDAL COG driver, q80 | **16.3 min** | 14.8 min | **392 MB** | done |
| `GDAL_q85_bilinear.tif` (≈B) | GDAL COG driver, q85 | 23.9 min* | 21.0 min | **488 MB** | done |
| `GDAL_q88_bilinear.tif` (≈K) | GDAL COG driver, q88 | **16.6 min** | 15.2 min | **570 MB** | done |
| `GDAL_q90_bilinear.tif` (≈J) | GDAL COG driver, q90 | **16.3 min** | 15.2 min | **643 MB** | done |
| `B/D/K/J` | rio-cogeo | > 47 min (never finished) | n/a | n/a | stopped for low memory during the final write; not rerun |

\*q85 ran while the machine was heavily loaded (load average about 70 from other processes). Expect about 16 min, like the others.

All GDAL outputs: valid COG, 49664×53248 px at z21 (0.0746 m), RGBA with transparent corners,
512 px tiles, 7 overview levels, BigTIFF. Source sheet: 1.08 GB (JPEG q95).

What we know about rio-cogeo on one core: after 47 minutes all four jobs had only reached the final
WebP write. So rio-cogeo takes **about 2× longer or more than GDAL's COG driver** for the same output
(the test crop showed the same gap). Its temp file was about 10.5 GB per job, even with `allow_intermediate_compression`
(DEFLATE on imagery plus overviews saves little).

## Traps found while running full sheets

1. **4 GB TIFF limit on temp files.** With `allow_intermediate_compression=True` GDAL can't predict the
   temp size, so the default `BIGTIFF=IF_NEEDED` writes a classic TIFF and the job fails at 4 GB
   (`Maximum TIFF file size exceeded`). Fix: `profile["BIGTIFF"] = "IF_SAFER"`, which rio-cogeo passes on to its temp file.
2. **GDAL COG driver: same 4 GB problem** with its reprojected temp file. Fix: `BIGTIFF="IF_SAFER"` creation option.
   Its temp files are already ZSTD-compressed by default (config `COG_TMP_COMPRESSION`).
3. Disk space: plan for about 11 GB of temp space per concurrent rio-cogeo job (set `TMPDIR`), and about 10 GB for GDAL (set `CPL_TMPDIR`).

## rio-cogeo vs GDAL COG driver

Same quality and size on the test crop (PSNR 39.70 both, 16.3 MB). GDAL's driver took 29 s on 1 core vs
about 65 s for rio-cogeo on all cores, and it adds the alpha band itself (no `WarpedVRT` workaround needed). Its tile grid
is aligned to 512 px WebMercatorQuad tiles, so the extent carries up to 256 px more transparent padding.
Both run on the same GDAL (bundled with rasterio). **For a single-CPU production server, GDAL's COG
driver looks like the better choice**; call it through `rasterio.shutil.copy(..., driver="COG", ...)`
(see `convert_gdal()` in `cog_convert.py`).

## What to check in manual review

Compare D / B / K / J at z19–z21 on:
- roofs and road markings (sharp edges, WebP blurring)
- shadows and dark areas (WebP lossy is always 4:2:0 and can produce banding or blocking in dark gradients)
- vegetation texture
- the sheet edges (the transparent corners must not be black)
- z14–z16 (overview quality; the average resampling should not look aliased)

Open questions: pick one quality level (80/85/88/90), alpha vs mask (B vs G), and z21 vs z20.

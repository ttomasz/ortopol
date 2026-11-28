
`mosaic_reader` does no spatial filtering. It hands every asset you give it to your reader function in a thread pool and discards the ones that raise `TileOutsideBounds`. That discard happens *after* GDAL has opened the file — so every non-contributing candidate still costs at least one HTTP range request for the header/IFDs, plus a connection from your pool. With many dates over the same footprint, that's the dominant cost of your tile.

Filtering in your own index turns that into one ~1ms database query.

## Build the index on real footprints, not bboxes

Aerial orthos usually have nodata collars and irregular valid-data areas, especially per flight line. A bbox intersection will over-select badly. At ingest, derive the valid-data polygon from the mask (`gdal_footprint`, or `rasterio.features.dataset_features` on the mask band), simplify it, and store it in PostGIS with a GiST index alongside `acquired_at`, `updated_at`, resolution, and whatever else you want to expose.

```sql
SELECT id, url, acquired_at, updated_at
FROM ortho
WHERE geom && ST_Transform(ST_TileEnvelope(:z,:x,:y), 4326)
  AND ST_Intersects(geom, ST_Transform(ST_TileEnvelope(:z,:x,:y), 4326))
ORDER BY acquired_at DESC
LIMIT 20;
```

If your catalog is small and changes rarely, an in-process `shapely.STRtree` rebuilt on ingest avoids the round trip entirely.

## Order newest-first and let `FirstMethod` stop early

`mosaic_reader` checks `pixel_selection.is_done` between chunks and breaks out. Sorted newest-first, a fully-covered tile typically resolves after one or two reads even if twenty files intersect. Set `chunk_size` deliberately — it defaults to the thread count, and a large chunk means you read more assets than you need before the done-check fires. `chunk_size=1` with `threads=1` is often fastest for high-overlap orthos; larger chunks only help when coverage is patchy.

Combine that with the `LIMIT` above: fetch 10–20 candidates, and only re-query deeper in the rare case the tile still isn't full.

## Knowing which files *actually* contributed

`img, assets_used = mosaic_reader(...)` gives you the assets that returned data without erroring — which is not the same as assets whose pixels survived. An asset read in the same chunk as one that already filled the tile still shows up.

For true attribution, subclass the pixel selection method and record the mask delta:

```python
class TrackedFirst(FirstMethod):
    def __init__(self):
        super().__init__()
        self.contributions = []

    def feed(self, array):
        before = 0 if self.mosaic is None else (~self.mosaic.mask).sum()
        super().feed(array)
        after = (~self.mosaic.mask).sum()
        self.contributions.append(after - before)
```

Zip that against your candidate list in order and you have per-asset pixel counts.

For surfacing it: don't stuff twenty asset IDs into response headers — CDNs strip or truncate them and you'll hit size limits. Add a sibling endpoint (`/tiles/{z}/{x}/{y}/assets`) returning JSON with the contributing files and their metadata, plus a `/point` endpoint for click-to-identify in the UI. That's the pattern titiler-pgstac uses.

## ETag from the candidate set

The big win from self-filtering: the candidate set is deterministic and known *before you touch any COG*. Hash it and you can answer `If-None-Match` with a 304 without a single object-storage request.

```python
key = hashlib.sha256(json.dumps({
    "tile": [z, x, y],
    "assets": [(r.id, r.updated_at.isoformat()) for r in rows],
    "render": {"rescale": rescale, "format": fmt, "bidx": bidx},
    "v": PIPELINE_VERSION,
}, sort_keys=True).encode()).hexdigest()
```

Include `updated_at` so re-ingested files invalidate, and a pipeline version string so you can bust everything when rendering logic changes. Use the *candidate* set rather than the contributing set — the contributing set requires rendering first, defeating the purpose.

## The real performance cliff is low zoom

At z≤12 a single tile can intersect hundreds or thousands of files, and no ordering trick saves you — the early exit only helps once one file covers the tile. Two options: precompute a downsampled mosaicked COG pyramid for the overview zooms and serve those statically, or enforce `MOSAIC_STRICT_ZOOM` and refuse tiles below a threshold. Most production aerial services do the former.

## GDAL environment

Worth setting explicitly, these matter more than anything in your Python code:

```
GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR
GDAL_INGESTED_BYTES_AT_OPEN=32768
GDAL_HTTP_MULTIPLEX=YES
GDAL_HTTP_VERSION=2
VSI_CACHE=TRUE
VSI_CACHE_SIZE=5000000
CPL_VSIL_CURL_ALLOWED_EXTENSIONS=.tif
```

The first two are the big ones: no directory listing on open, and enough bytes in the initial GET to pull header plus IFDs in one round trip. Also make sure your COGs use 512px internal tiles with full overviews so each web tile maps to a single overview read.

## Worth looking at before you build

`titiler-pgstac` is essentially this architecture already — a pgstac search registered as a `searchId`, spatial + temporal filtering in Postgres, `orderby: datetime DESC`, per-tile asset endpoints. If your metadata maps reasonably onto STAC items, you'd be adapting rather than writing from scratch. If your rendering or metadata model doesn't fit STAC, the custom route above is straightforward — the filtering query and the tracked pixel-selection class are the only non-trivial pieces.
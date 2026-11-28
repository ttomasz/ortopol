"""The child's progress reporting: throttled fractions and the conversion's
passes, observed on a real conversion."""

import io
import json
import threading
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

from ortopol import zoom
from ortopol.config import Settings
from ortopol.processing import cog, run
from ortopol.processing.collar import write_collar_mask


def _lines(out: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_fractions_are_throttled_but_the_last_gets_through() -> None:
    out = io.StringIO()
    reporter = run.Reporter(out, min_interval=3600)
    reporter.start_phase("download")
    for done in range(1, 11):
        reporter.fraction(done, 10)
    reporter.fraction(5, None)  # no total: nothing to say
    assert _lines(out) == [
        {"phase": "download"},
        {"phase": "download", "done": 1, "total": 10},
        {"phase": "download", "done": 10, "total": 10},
    ]


def test_convert_step_is_the_latest_pass_that_grew() -> None:
    warp, ovr, out = "o.tif_1_1.warped.tif.tmp", "o.tif_1_2.ovr.tmp", "o.tif.partial"
    assert run._convert_step({"source.tif": 5, warp: 10}, {"source.tif": 5}) == "warp"
    # The warped file stops growing once the overviews start.
    assert run._convert_step({warp: 10, ovr: 3}, {warp: 10, ovr: 1}) == "overviews"
    assert run._convert_step({warp: 10, ovr: 3, out: 9}, {warp: 10, ovr: 3, out: 1}) == "write"
    assert run._convert_step({warp: 10}, {warp: 10}) is None  # nothing moved


def test_sampler_sees_gdals_three_passes_in_order(tmp_path: Path, monkeypatch) -> None:
    size, res = 4000, 0.05
    src = tmp_path / "source.tif"
    data = np.random.default_rng(3).integers(40, 200, (3, size, size), np.uint8)
    with rasterio.open(
        src, "w", driver="GTiff", width=size, height=size, count=3, dtype="uint8",
        crs="EPSG:2180", transform=from_origin(636000, 487000, res, res), tiled=True,
    ) as ds:  # fmt: skip
        ds.write(data)
    write_collar_mask(src)
    monkeypatch.setattr(run, "SAMPLE_S", 0.02)
    out = io.StringIO()
    reporter = run.Reporter(out)
    stop = threading.Event()
    reporter.start_phase("convert")
    sampler = threading.Thread(target=run._sample, args=(reporter, tmp_path, stop))
    sampler.start()
    try:
        cog.to_cog(src, tmp_path / "out.tif", Settings(), zoom_level=zoom.target_zoom(res))
    finally:
        stop.set()
        sampler.join()
    steps = [m["step"] for m in _lines(out) if "step" in m]
    seen = [s for i, s in enumerate(steps) if i == 0 or steps[i - 1] != s]
    assert seen == ["warp", "overviews", "write"]

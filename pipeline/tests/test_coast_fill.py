"""Nearshore fill (decision 0013): wave values carried over the model's land mask to the coast,
bounded in distance, clipped to a reference coastline in tiles, flagged in point series."""

import json
from datetime import timedelta

import numpy as np
import pytest

from weather_layers import coast, mercator
from weather_layers.build import SeaMask, build_run
from weather_layers.encoding import read_png
from weather_layers.grids import RegularGrid
from weather_layers.mercator import BBox
from weather_layers.sources.base import Run, Source, Subset
from weather_layers.storage import LocalStorage

from .fakes import LCC, t

AREA = BBox(7.5, 63.2, 10.0, 64.2)
# 2 km grid over the dev area; model sea west of column 90 (x < -320 km, ~8.6E), land east.
GRID = RegularGrid(LCC.to_wkt(), -500000.0, 2000.0, 150, -100000.0, 2000.0, 100, 2000.0)
MODEL_COAST_COL = 90


class FilledWaves(Source):
    name = "wam"
    label = "WW3"
    model_name = "fake waves"
    products = ("waves", "swell")
    nominal_resolution_m = 2000.0
    coast_fill = True


def _fields(grid: RegularGrid, swell_absent: slice | None = None):
    hs = np.full((grid.ny, grid.nx), 2.0, dtype=np.float32)
    hs[:, MODEL_COAST_COL:] = np.nan
    swell = hs * 0.5
    if swell_absent is not None:
        swell[:, swell_absent] = np.nan  # absent partition over sea: not land
    return {
        "wave_height": hs,
        "wave_period": hs * 0 + 9.0,
        "wave_from_direction": hs * 0 + 270.0,
        "swell_height": swell,
        "swell_period": swell * 0 + 12.0,
        "swell_from_direction": swell * 0 + 300.0,
    }


def test_fill_reaches_max_distance_and_records_it():
    land = np.zeros((5, 12), dtype=bool)
    land[:, 4:] = True
    a = np.where(land, np.nan, 3.0).astype(np.float32)
    out = coast.CoastFill(cell_km=1.0, max_km=2.5).apply({"hs": a}, land)
    assert np.allclose(out["hs"][:, :6], 3.0)  # two cells over the model coast
    assert np.isnan(out["hs"][:, 6:]).all()  # and no further
    fill = out[coast.FILL_KEY]
    assert np.allclose(fill[:, :4], 0.0) and np.allclose(fill[:, 4], 1.0)
    assert np.allclose(fill[:, 5], 2.0) and np.isnan(fill[:, 6:]).all()


def test_absent_partition_over_sea_is_not_filled():
    land = np.zeros((5, 12), dtype=bool)
    land[:, 8:] = True
    swell = np.where(land, np.nan, 1.0).astype(np.float32)
    swell[:, 2:4] = np.nan  # no swell there, but it is sea
    out = coast.CoastFill(cell_km=1.0, max_km=3.0).apply({"hs": swell}, land)
    assert np.isnan(out["hs"][:, 2:4]).all()
    assert np.allclose(out["hs"][:, 8:10], 1.0)


def _build(tmp_path, coast_mask: SeaMask | None, monkeypatch, km: str = "5"):
    monkeypatch.setenv("WEATHER_LAYERS_COAST_FILL_KM", km)
    times = [t(27, 6) + timedelta(hours=h) for h in range(2)]
    run = Run("wam", "20261127T06Z", times[0], "fake://", times)
    sub = Subset(
        GRID, times, iter([(i, _fields(GRID, swell_absent=slice(5, 8))) for i in range(2)])
    )
    st = LocalStorage(tmp_path / "out")
    meta = build_run(
        FilledWaves(), run, sub, "dev", AREA, st, tmp_path / "state", coast_mask=coast_mask
    )
    return meta


def _decoded_tiles(root, product="waves"):
    for f in root.rglob(f"{product}/*/*/*/*.png"):
        z, x, y = (int(v) for v in f.with_suffix("").parts[-3:])
        rgb = read_png(f.read_bytes())  # 258 x 258, like tile_pixel_lonlat
        lon, lat = mercator.tile_pixel_lonlat(z, x, y)
        lon2, lat2 = np.meshgrid(lon, lat)
        yield rgb, lon2, lat2


def _col_x(col: float) -> float:
    return GRID.x0 + col * GRID.dx


def _fraction_index(lon, lat):
    fi, _ = GRID.fractional_index(lon, lat)
    return fi


def test_tiles_are_clipped_to_the_reference_coast(tmp_path, monkeypatch):
    # reference coastline 3 cells (6 km) east of the model's: sea up to column 63
    sea = np.zeros((GRID.ny, GRID.nx), dtype=np.float32)
    sea[:, : MODEL_COAST_COL + 3] = 1.0
    meta = _build(tmp_path, SeaMask(GRID, sea), monkeypatch)
    assert meta["build_options"] == {"coast_fill_km": 5.0, "coast_dilate": 1}
    seen_filled = False
    for rgb, lon, lat in _decoded_tiles(tmp_path / "out"):
        fi = _fraction_index(lon, lat)
        valid = rgb[..., 0] != 255
        # nothing beyond the reference coast (+ half a pixel of interpolation)
        assert not valid[fi > MODEL_COAST_COL + 3 + 0.5].any()
        filled = valid & (fi > MODEL_COAST_COL + 0.5)
        seen_filled |= bool(filled.any())
        # filled values are the extrapolated sea values, direction kept (from west)
        assert np.allclose(rgb[..., 0][filled] * 0.1, 2.0, atol=0.06)
        assert np.allclose(rgb[..., 2][filled] * (360 / 255), 270.0, atol=1.5)
    assert seen_filled


def test_series_are_filled_and_carry_the_fill_distance(tmp_path, monkeypatch):
    _build(tmp_path, None, monkeypatch)  # no reference coastline: series are filled regardless
    # series state: 4 channels for waves (3 tile channels + fill distance)
    arr = np.load(tmp_path / "state/wam/20261127T06Z/waves.npy")
    meta = json.loads((tmp_path / "state/wam/20261127T06Z/series.json").read_text())
    assert arr.shape[1] == 4
    w = meta["window"]
    lat = -90.0 + (w["row0"] + np.arange(w["rows"]) + 0.5) * 0.025
    lon = -180.0 + (w["col0"] + np.arange(w["cols"]) + 0.5) * 0.05
    lon2, lat2 = np.meshgrid(lon, lat)
    fi = _fraction_index(lon2, lat2)
    _, fj = GRID.fractional_index(lon2, lat2)
    inside = np.asarray(AREA.contains(lon2, lat2)) & (fj > 1) & (fj < GRID.ny - 2)
    hs, dist = arr[0, 0], arr[0, 3]
    near = inside & (fi > MODEL_COAST_COL + 0.6) & (fi < MODEL_COAST_COL + 1.4)  # ~1 cell inland
    far = inside & (fi > MODEL_COAST_COL + 3.5)  # beyond 5 km (2.5 cells)
    assert near.any() and far.any()
    assert (hs[near] != 255).all() and np.allclose(hs[near] * 0.1, 2.0, atol=0.06)
    assert (dist[near] != 255).all() and (dist[near] * 0.1 > 1.0).all()
    assert (hs[far] == 255).all()
    offshore = inside & (fi < MODEL_COAST_COL - 2)
    assert (dist[offshore] == 0).all()


def test_without_reference_the_tile_coastline_is_unchanged(tmp_path, monkeypatch):
    """Modelled edge pixels are never removed: with no reference the coastline is as unfilled."""
    _build(tmp_path / "off", None, monkeypatch, km="0")
    _build(tmp_path / "on", None, monkeypatch, km="5")

    def masks(root):
        return {
            str(f.relative_to(root)): read_png(f.read_bytes())[..., 0] != 255
            for f in root.rglob("waves/*/*/*/*.png")
        }

    off, on = masks(tmp_path / "off/out"), masks(tmp_path / "on/out")
    assert off.keys() == on.keys() and off
    assert all((off[k] == on[k]).all() for k in off)


@pytest.mark.parametrize("km", ["0", "3"])
def test_build_options_follow_settings(monkeypatch, km):
    monkeypatch.setenv("WEATHER_LAYERS_COAST_FILL_KM", km)
    opts = FilledWaves().build_options()
    assert opts == ({} if km == "0" else {"coast_fill_km": 3.0, "coast_dilate": 1})
    assert Source().build_options() == {}


def test_changed_fill_setting_rebuilds_the_same_run(tmp_path, monkeypatch):
    from weather_layers import publish
    from weather_layers.config import Settings

    class FakeWaves(FilledWaves):
        fetches = 0

        def latest_complete_run(self, http, is_built=None):
            ref = t(27, 6)
            return Run(self.name, "20261127T06Z", ref, "fake://", [ref, ref + timedelta(hours=1)])

        def fetch(self, http, run, area):
            self.fetches += 1
            return Subset(GRID, run.valid_times, iter([(i, _fields(GRID)) for i in range(2)]))

    src = FakeWaves()
    monkeypatch.setattr(publish, "get_source", lambda name, cache=True: src)
    monkeypatch.setattr(publish, "coast_reference", lambda http, settings, area: None)
    settings = Settings(
        output_dir=tmp_path / "out",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        use_cache=False,
        area="dev",
        sources=("wam",),
    )
    monkeypatch.setenv("WEATHER_LAYERS_COAST_FILL_KM", "5")
    m = publish.run_pipeline(settings)
    names = [v["name"] for v in m["series"]["variables"]]
    assert "wave_fill_distance" in names and "swell_fill_distance" in names
    publish.run_pipeline(settings)
    assert src.fetches == 1
    monkeypatch.setenv("WEATHER_LAYERS_COAST_FILL_KM", "3")
    publish.run_pipeline(settings)
    assert src.fetches == 2

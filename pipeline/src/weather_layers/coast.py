"""Nearshore fill: carry wave model values to the coastline (decision 0013).

Wave models mark every cell that touches land as land, so their sea stops short of the real
coast: about 1 km for the 800 m grids, 3-4 km for MyWaveWAM 3 km and WW3 4 km. Harbour
approaches, sounds and skerries fall in that band and had no value at all.

For each wave grid we grow the field from its own sea cells into its land cells, ring by ring
with the mean of the valid neighbours, at most `fill_km()` from the nearest modelled sea cell.
Every filled cell records that distance (`FILL_KEY`, km; 0 = modelled), so the point series can
tell the user that a value was carried from the nearest sea point and how far it is.

Tiles keep filled values only where a finer reference coastline says sea: NorKyst v3's
static 800 m land mask, dilated by `dilate_cells()` cells so the colour reaches the drawn
coastline. A pixel that is mostly modelled (as valid as before the fill) is never removed, so
without that reference (fetch failed) tiles keep the models' own coastline. Point series are not
clipped (a click on a quay gets the nearest sea value), only limited by `fill_km()`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import asdict
from pathlib import Path

import numpy as np

from .dap import DapDataset
from .grids import RegularGrid
from .http import HttpClient
from .log import log
from .mercator import BBox

FILL_KEY = "__fill_km"
# 1 on modelled cells, 0 on filled ones: after interpolation, the modelled share of a pixel.
MODELLED_KEY = "__modelled"
# Products whose fields are filled (total sea and swell; both share the total-sea land mask).
PRODUCTS = ("waves", "swell")
LAND_FIELD = "wave_height"

NORKYST_URL = "https://thredds.met.no/thredds/dodsC/fou-hi/norkystv3_800m_m00_be"
# Read the mask from a step a week back: the newest steps of the aggregate may still be written.
NORKYST_MASK_STEPS_BACK = 7 * 24
MASK_FORMAT = 1


def fill_km() -> float:
    """How far (km) values are carried over model land; 0 switches the fill off."""
    return max(0.0, float(os.environ.get("WEATHER_LAYERS_COAST_FILL_KM", "5")))


def dilate_cells() -> int:
    """Cells the 800 m reference sea mask is grown by (reaches the drawn coastline)."""
    return max(0, int(os.environ.get("WEATHER_LAYERS_COAST_DILATE", "1")))


def options() -> dict:
    """Build options recorded in run.json; a change rebuilds the run."""
    km = fill_km()
    return {"coast_fill_km": km, "coast_dilate": dilate_cells()} if km > 0 else {}


def grow_into(arr: np.ndarray, target: np.ndarray, rings: int) -> np.ndarray:
    """Fill NaN cells inside `target`, one ring per iteration, with the mean of their valid
    3x3 neighbours. Cells outside `target` are never written."""
    from scipy.ndimage import convolve

    out = arr.astype(np.float32, copy=True)
    kernel = np.ones((3, 3), dtype=np.float32)
    for _ in range(rings):
        valid = np.isfinite(out)
        grow_candidates = target & ~valid
        if not grow_candidates.any():
            break
        num = convolve(np.where(valid, out, 0.0), kernel, mode="nearest")
        cnt = convolve(valid.astype(np.float32), kernel, mode="nearest")
        grow = grow_candidates & (cnt > 0)
        if not grow.any():
            break
        out[grow] = num[grow] / cnt[grow]
    return out


class CoastFill:
    """Nearshore fill for one grid. The land mask is static, so distances are computed once."""

    def __init__(self, cell_km: float, max_km: float) -> None:
        self.cell_km = cell_km
        self.max_km = max_km
        self._land: np.ndarray | None = None
        self._target: np.ndarray | None = None
        self._dist: np.ndarray | None = None
        self._rings = 0

    def _prepare(self, land: np.ndarray) -> None:
        from scipy.ndimage import distance_transform_edt

        self._land = land
        if land.all() or not land.any():
            self._dist = np.zeros(land.shape, dtype=np.float32)
            self._target = np.zeros(land.shape, dtype=bool)
            return
        dist = distance_transform_edt(land).astype(np.float32) * self.cell_km
        self._dist = dist
        self._target = land & (dist <= self.max_km + 1e-6)
        # 8-connected growth reaches Chebyshev distance d in d rings; Euclidean >= Chebyshev.
        self._rings = max(1, math.ceil(self.max_km / self.cell_km))

    def apply(self, inputs: dict[str, np.ndarray], land: np.ndarray) -> dict[str, np.ndarray]:
        """Product inputs on this grid -> filled inputs plus FILL_KEY (km, 0 = modelled)."""
        if self._land is None or self._land.shape != land.shape:
            self._prepare(land)
        assert self._target is not None and self._dist is not None
        out = {n: grow_into(a, self._target, self._rings) for n, a in inputs.items()}
        reached = np.all([np.isfinite(a) for a in out.values()], axis=0)
        fill = np.where(land, self._dist, 0.0).astype(np.float32)
        out[FILL_KEY] = np.where(reached | ~land, fill, np.nan).astype(np.float32)
        out[MODELLED_KEY] = np.where(land, np.where(reached, 0.0, np.nan), 1.0).astype(np.float32)
        return out


def land_of(fields: dict[str, np.ndarray]) -> np.ndarray:
    """Static land mask of a wave grid (absent swell partitions are NaN over sea too)."""
    return ~np.isfinite(fields[LAND_FIELD])


def _area_key(area: BBox) -> str:
    key = json.dumps({"box": area.as_list(), "polygon": area.polygon, "format": MASK_FORMAT})
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def reference_mask(
    http: HttpClient, state_dir: Path, area: BBox
) -> tuple[RegularGrid, np.ndarray] | None:
    """NorKyst v3 800 m sea mask for the area (1 = sea, 0 = land, NaN = outside), dilated by
    `dilate_cells()`. Fetched once by index over OPeNDAP and kept in the state directory."""
    from scipy.ndimage import binary_dilation

    path = Path(state_dir) / "coast" / f"norkyst800-{_area_key(area)}.npz"
    if path.exists():
        with np.load(path) as z:
            grid = RegularGrid(**json.loads(str(z["grid"])))
            raw = z["sea"]
    else:
        fetched = _fetch_norkyst_mask(http, area)
        if fetched is None:
            return None
        grid, raw = fetched
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.npz")
        np.savez_compressed(tmp, sea=raw, grid=json.dumps(asdict(grid)))
        os.replace(tmp, path)
    known = raw != 255
    sea = raw == 1
    n = dilate_cells()
    if n > 0:
        sea = binary_dilation(sea, structure=np.ones((3, 3), bool), iterations=n) & known
    out = np.where(known, sea.astype(np.float32), np.nan).astype(np.float32)
    return grid, out


def _fetch_norkyst_mask(http: HttpClient, area: BBox) -> tuple[RegularGrid, np.ndarray] | None:
    from .sources.projected import cf_crs, index_window, plan_bands, regular_axis

    # The aggregate behind this URL changes every day: never serve it from the raw cache.
    ds = DapDataset(http, NORKYST_URL, cache=False)
    axes = ds.fetch({"X": "", "Y": ""})
    x0, dx = regular_axis(axes["X"], "X")
    y0, dy = regular_axis(axes["Y"], "Y")
    crs = cf_crs(ds.attributes["projection_stere"])
    full = RegularGrid(crs.to_wkt(), x0, dx, len(axes["X"]), y0, dy, len(axes["Y"]), 800.0)
    try:
        j0, j1, i0, i1 = index_window(full, area)
    except ValueError:
        return None
    grid = full.subset(j0, j1, i0, i1)
    n = ds.variables["time"].shape[0]
    ti = max(0, n - 1 - NORKYST_MASK_STEPS_BACK)
    raw = np.full((grid.ny, grid.nx), 255, dtype=np.uint8)  # 255 = outside the fetched bands
    for b in plan_bands(grid, area, band_rows=48):
        sl = f"[{ti}][{j0 + b.r0}:{j0 + b.r1 - 1}][{i0 + b.c0}:{i0 + b.c1 - 1}]"
        z = ds.unpack("zeta", ds.fetch({"zeta": sl})["zeta"])[0]
        raw[b.r0 : b.r1, b.c0 : b.c1] = np.isfinite(z).astype(np.uint8)
    known = raw != 255
    frac = float((raw == 1).sum()) / max(1, int(known.sum()))
    if not 0.01 < frac < 0.999:
        # An unwritten step would read as all land: never keep such a mask.
        log("coast.mask_rejected", level="warning", sea_fraction=round(frac, 4))
        return None
    log("coast.mask_ready", cells=int(known.sum()), sea_fraction=round(frac, 3), time_index=ti)
    return grid, raw

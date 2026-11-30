# 0013 — Nearshore fill: wave values carried to the coastline, cut at the basemap's coast

**Status:** accepted (2026-11-30)

## Context
Wave models mark every cell that touches land as land, so their sea stops short of the real
coast: about 1 km for the MyWaveWAM 800 m grids (first ~66 h), 3–4 km for MyWaveWAM 3 km
(days 3–10) and WW3 4 km outside the 800 m domains. Harbour approaches, sounds and skerries lie
in that band, so the wave layers showed a grey strip along the whole coast and a click there gave
no value. A check of the 800 m overlay against our z6 tiles showed that the tiling loses almost
nothing (~2 % of native sea cells, single cells at fjord ends): the gap is the models' own land
mask. MET's THREDDS has no finer open wave product (the "Waves" catalogue holds WW3 4 km,
MyWaveWAM 3 km and 800 m only). Finer coastal forecasts exist elsewhere but need a registered
API client, which this project does not use.

## Decision
1. **Fill in the pipeline** (`coast.py`) for the `waves` and `swell` products of `wam` (WW3 and
   each 800 m overlay on its own grid) and `wam3`: every grid is grown from its own sea cells
   into its land cells, ring by ring with the mean of the valid neighbours, at most
   `WEATHER_LAYERS_COAST_FILL_KM` (default **5 km**) from the nearest modelled sea cell. Only
   land cells are filled (an absent swell partition over sea stays empty). Directions are filled
   as unit vectors.
2. **Tiles** keep filled values only where a reference coastline says sea: NorKyst v3's static
   800 m land mask (zeta `_FillValue`, read once by index from a step a week back and kept in
   `<state>/coast/`), dilated by `WEATHER_LAYERS_COAST_DILATE` cells (default 1) so the colour
   reaches the drawn coastline. A pixel that is at least half modelled (valid before the fill
   too) is never removed, so without the reference mask tiles keep the old coastline.
3. **Client clip.** Ocean layers (waves, swell, current) are cut at the basemap's own coastline:
   the basemap's `water` polygons (class `ocean`) of the rendered tiles are triangulated
   (`earcut`, ISC) and drawn into an offscreen mask every frame (from z6); field, particles and
   arrows are multiplied by it. An offscreen texture rather than the stencil buffer, because
   MapLibre reuses its stencil tile masks across layers. Option `clipToSea` (default true).
4. **Point series are filled but flagged:** not clipped (a click on a quay gets the nearest sea
   value), limited to the fill distance, and two new series variables `wave_fill_distance` and
   `swell_fill_distance` (km, 0 = modelled) tell how far the value was carried. The pin and the
   point panel mark such values with "≈" and say they come from the nearest sea point of the
   model, with the distance (from 0.3 km). Schema 1.1.0 (additive).
5. Fill settings are recorded in `run.json` (`build_options`); a run built with other settings
   is rebuilt under the same run id.

## Consequences
- Colour and values reach the coastline in the whole wave timeline; days 3–10 gain the most.
- Filled values are the nearest model values, not a nearshore forecast: sheltering, shoaling and
  refraction inside the band are not modelled; in sheltered sounds they tend to be too high. The
  pin and point panel mark them ("≈", distance, "local conditions may differ"). Beyond 5 km from model sea (inner fjords at days 3–10) there is still no value.
- Cost: one NorKyst mask fetch per area (≈ 0.4 MB for a 4° × 1.7° box at 68–69°N, ≈ 5.6 MB for the
  `norway` polygon), kept in the state directory. Wave builds take ≈ 50 % more CPU time and write
  ≈ 7–10 % more bytes (same box, measured: WW3 + 800 m 5.4 → 8.0 s, WAM3 1.6 → 2.1 s). The
  first pipeline run after this change rebuilds the current WW3 and WAM3 runs (one extra
  download of those runs). Rendering stays at 60 fps with particles, also while panning.
- Hosts whose basemap has no vector `water` layer get no client clip; filled values then reach
  up to about one 800 m cell over land.

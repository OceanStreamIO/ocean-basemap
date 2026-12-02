# 05b2 — Land Mask

Rasterises the coastline the map draws, for renderers outside it that colour the sea.

## Command

```bash
oceanbase run land-mask
```

Data drawn over the map from elsewhere, such as the globe's sea surface temperature,
comes from grids with land masks of their own: 5 km cells for OSTIA. Cut there, the
colour ends in steps short of the shore, or spills over it. This step publishes the
shore itself, so a tile server can cut its data where the map draws the coast without
decoding vector tiles.

| Archive | Grid | Zooms |
|---|---|---|
| `land_mask.pmtiles` | Web Mercator | 0–12 |
| `land_mask_geo.pmtiles` | Geographic (EPSG:4326), two tiles wide at z0 | 0–11 |

Each tile is a 256 px grayscale PNG. A pixel's value is the fraction of it that is land,
scaled to 0–255, from 64 samples a pixel. Up to z6 the land is Natural Earth's; from z7
it is the OSM land polygons the [sea mask](sea-mask.md) is cut from.

## Reading it

Only the tiles a reader needs are stored, which is what keeps a global z12 archive to a
couple of gigabytes. The metadata carries the three values the rule needs:
`complete_zoom`, `zoom_offset` and `encoding`.

1. Ask for the tile at `z + zoom_offset`, with the same `x` and `y`. The offset is 0 for
   Web Mercator and 1 for the geographic archive, which PMTiles can only hold a zoom down.
2. If it is stored, that is the answer.
3. If it is missing, the tile is all land or all sea. Walk up to the nearest stored
   ancestor, no higher than `complete_zoom`, and read the tile's quarter of it (or
   sixteenth, and so on): it is uniform there, and says which.
4. If no ancestor from `complete_zoom` down to the tile is stored, it is sea.

Up to `complete_zoom` (7) every tile with any land is stored, so below it a missing tile
is simply sea. Past the deepest zoom, enlarge the deepest tile.

`BASEMAP_LAND_MASK_ARCHIVES` builds one archive alone, and `BASEMAP_RENDER_BBOX` confines
a build to a box, for a preview.

## On EDITO

The global build is a few hours on eight CPUs, and runs as a Job:

```bash
./deploy/edito/land-mask/run.sh             # ships HEAD, starts the Job
./deploy/edito/land-mask/run.sh --dry-run   # validates only
```

It leaves both archives in the private build prefix. They become public with
`./deploy/edito/relief-build/promote.sh land_mask land_mask_geo` and
`./deploy/edito/publish-versions.sh`.

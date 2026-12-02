"""Pipeline step: the coastline as a raster, for renderers that colour the sea.

Data drawn over this map from elsewhere -- the globe's sea surface temperature,
rendered into tiles on its own server -- comes from grids with land masks of
their own, 5 km cells for OSTIA. Cut there, the colour ends in steps short of
the shore or spills over it; cut with Natural Earth, it still misses the shore
this map draws by up to a kilometre. A server could cut it with the vector land
itself, but that is a vector tile decoder and a rasteriser in every renderer
that wants the coast.

So the coast is published here, rasterised once: per tile, the fraction of each
pixel that is land, scaled to 0-255 in a lossless grayscale PNG. A renderer
reads the tile at the address it is drawing and multiplies its alpha by the
water that is left.

    land_mask.pmtiles       Web Mercator   z0-12   the flat map's grid
    land_mask_geo.pmtiles   geographic     z0-11   the globe's (stored a zoom
                                                   down; see storage_zxy)

Up to LOW_DETAIL_MAX_ZOOM the land is Natural Earth's, as in every raster mask
here; past it, the OSM land polygons the sea mask is cut from, so the edge is
the shoreline the map draws. Lagoons behind a barrier island are land, as they
are there.

Only the tiles a reader needs are stored. Up to COMPLETE_ZOOM every tile with
any land is; past it only tiles holding a shoreline, the rest being all land or
all sea. A tile that is missing past COMPLETE_ZOOM is therefore uniform, and
the nearest stored ancestor's pixels over it say which -- or, when no ancestor
at or past COMPLETE_ZOOM is stored, it is sea. Both are in the metadata
(``complete_zoom``, ``encoding``) for the reader. It is also what makes a
global pass affordable: each level only looks at the children of the shoreline
tiles above it, the quadtree prune coastal_water uses, instead of the sixteen
million tiles of z12.
"""

from __future__ import annotations

import io
import multiprocessing
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from rich.console import Console
from rich.progress import Progress

from basemap.config import RENDER_WORKERS, get_data_dir, get_tile_dir, get_work_dir, render_bbox
from basemap.processing.clip_land import require_ne_land, require_osm_land
from basemap.processing.raster_tiles import (
    GEOGRAPHIC,
    LOW_DETAIL_MAX_ZOOM,
    MERCATOR,
    PROJECTIONS,
    TILE,
    Bbox,
    Projection,
    finalize,
    land_fraction,
    land_in,
    metatile_side,
    stage_path,
)

console = Console()

# The deepest zoom the globe's data tiles are drawn at; a geographic tile at z
# has the pixels of a Mercator one at z+1, so its archive stops a zoom earlier.
MAX_ZOOM = {MERCATOR.name: 12, GEOGRAPHIC.name: 11}
ARCHIVES = {"land_mask": MERCATOR, "land_mask_geo": GEOGRAPHIC}
# The first zoom read from the OSM land, and the deepest that stores every tile
# with land in it.
COMPLETE_ZOOM = LOW_DETAIL_MAX_ZOOM + 1
# Sixty-four samples a pixel: the fraction comes in steps of 1/64, fine enough
# for the antialiased edge a renderer draws from it.
SUPERSAMPLE = 8
ENCODING = "land fraction of each pixel, 0-255"
ATTRIBUTION = "© OpenStreetMap contributors; Natural Earth"

SEA, LAND, SHORE = 0, 1, 2


def encode(frac: np.ndarray) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(np.rint(frac * 255).astype(np.uint8), "L").save(buf, "PNG", optimize=True)
    return buf.getvalue()


# One tile's bytes for every tile that is land throughout; PMTiles stores them once.
_ALL_LAND = encode(np.ones((TILE, TILE), dtype=np.float32))


def classify(land: list, proj: Projection, z: int, x: int, y: int) -> int:
    """SEA when no land reaches into the tile, LAND when land covers it.

    Judged on the polygons, not the pixels: an islet narrower than the samples
    of a z7 pixel -- 150 m -- reads as open sea there, and a pruned tile is
    never looked at again, though by z12 the islet is pixels across.
    """
    import shapely

    tile = shapely.box(*proj.tile_bounds(z, x, y))
    geoms = np.array(land, dtype=object)
    if not geoms.size:
        return SEA
    hits = geoms[shapely.intersects(geoms, tile) & ~shapely.touches(geoms, tile)]
    if not hits.size:
        return SEA
    return LAND if shapely.union_all(hits).covers(tile) else SHORE


def _render_group(job: tuple) -> list[tuple[int, int, int, bytes | None]]:
    """One metatile: (x, y, kind, tile) for each of its tiles.

    The land is read once for the metatile, a few pixels past its edge, as the
    raster renderer does: a polygon cut at the edge would read as shore.
    """
    land_path, proj_name, z, tiles = job
    proj = PROJECTIONS[proj_name]
    xs = [t[0] for t in tiles]
    ys = [t[1] for t in tiles]
    w, s, _, _ = proj.tile_lonlat_bounds(z, min(xs), max(ys))
    _, _, e, n = proj.tile_lonlat_bounds(z, max(xs), min(ys))
    margin = 4 * (360.0 / (proj.columns << z)) / TILE
    land = land_in(land_path, (w - margin, s - margin, e + margin, n + margin), proj)
    out = []
    for x, y in tiles:
        kind = classify(land, proj, z, x, y)
        if kind == SHORE:
            data = encode(land_fraction(land, z, x, y, proj=proj, supersample=SUPERSAMPLE))
        elif kind == LAND and z <= COMPLETE_ZOOM:
            data = _ALL_LAND
        else:
            data = None
        out.append((x, y, kind, data))
    return out


def _groups(z: int, tiles: list[tuple[int, int]]) -> list[tuple[int, ...]]:
    side = metatile_side(z)
    groups: dict[tuple[int, int], list] = {}
    for x, y in tiles:
        groups.setdefault((x // side, y // side), []).append((x, y))
    return [tuple(groups[k]) for k in sorted(groups)]


def _level_tiles(proj: Projection, z: int, bbox: Bbox | None) -> list[tuple[int, int]]:
    if bbox is None:
        return list(proj.world_tiles(z))
    return list(proj.tiles_in_bbox(bbox, z))


def build(
    dst: Path,
    proj: Projection,
    *,
    land: Path,
    low: Path,
    max_zoom: int,
    bbox: Bbox | None = None,
    workers: int = RENDER_WORKERS,
) -> Path | None:
    """Build one archive; None when the area holds no land at all."""
    stage = stage_path(dst)
    stage.unlink(missing_ok=True)
    db = sqlite3.connect(stage)
    db.executescript(
        "CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER,"
        " tile_row INTEGER, tile_data BLOB,"
        " PRIMARY KEY (zoom_level, tile_column, tile_row));"
    )

    written = 0
    shore: list[tuple[int, int]] = []
    ctx = multiprocessing.get_context("spawn")
    pool = ProcessPoolExecutor(workers, mp_context=ctx)
    with pool, Progress(console=console) as progress:
        for z in range(max_zoom + 1):
            # Every tile while the land is Natural Earth's and at the first OSM
            # level; past it, only the children of the shoreline tiles above.
            if z <= COMPLETE_ZOOM:
                candidates = _level_tiles(proj, z, bbox)
            else:
                candidates = sorted({(2 * x + dx, 2 * y + dy)
                                     for x, y in shore for dx in (0, 1) for dy in (0, 1)})
            if not candidates:
                break
            path = str(low if z <= LOW_DETAIL_MAX_ZOOM else land)
            groups = _groups(z, candidates)
            task = progress.add_task(f"  {dst.stem} z{z}", total=len(groups))
            shore = []
            counts = [0, 0, 0]
            for rows in pool.map(_render_group, ((path, proj.name, z, g) for g in groups)):
                progress.advance(task)
                for x, y, kind, data in rows:
                    counts[kind] += 1
                    if kind == SHORE:
                        shore.append((x, y))
                    if data is not None:
                        db.execute("INSERT OR REPLACE INTO tiles VALUES (?,?,?,?)",
                                   (z, x, (1 << z) - 1 - y, data))
                        written += 1
            db.commit()
            progress.remove_task(task)
            console.print(f"  {dst.stem} z{z}: {counts[SHORE]:,} shore, {counts[LAND]:,} land, "
                          f"{counts[SEA]:,} sea of {len(candidates):,}")
    db.close()

    if not written:
        stage.unlink(missing_ok=True)
        console.print(f"[yellow]{dst.stem}: no land in the area; not writing an archive.[/yellow]")
        return None
    return finalize(
        stage, dst, name=dst.stem, attribution=ATTRIBUTION, projection=proj,
        bounds=bbox, tile_format="png",
        metadata={"complete_zoom": str(COMPLETE_ZOOM), "encoding": ENCODING},
    )


def run(data_dir: Path | None = None) -> None:
    console.print("\n[bold]Step: Land mask for data renderers[/bold]\n")
    base = get_data_dir(data_dir)
    work = get_work_dir(base)
    land = require_osm_land(work)
    low = require_ne_land(work)
    tile_dir = get_tile_dir(base)
    tile_dir.mkdir(parents=True, exist_ok=True)
    bbox = render_bbox()
    if bbox is not None:
        console.print(f"  preview box {bbox}")
    # Naming a subset builds those archives alone, as the other raster steps
    # do. The build Job makes them one at a time, to store each as it is done.
    wanted = set(os.environ.get("BASEMAP_LAND_MASK_ARCHIVES", "").split()) or set(ARCHIVES)
    if wanted - set(ARCHIVES):
        console.print(f"[red bold]ERROR:[/] BASEMAP_LAND_MASK_ARCHIVES names "
                      f"{sorted(wanted - set(ARCHIVES))}; the archives are {list(ARCHIVES)}.")
        raise SystemExit(1)
    for name, proj in ARCHIVES.items():
        if name not in wanted:
            continue
        dst = build(tile_dir / f"{name}.pmtiles", proj, land=land, low=low,
                    max_zoom=MAX_ZOOM[proj.name], bbox=bbox)
        if dst is not None:
            console.print(f"[green]Done:[/green] {dst} ({dst.stat().st_size / 1e6:.1f} MB)")

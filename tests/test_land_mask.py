"""The land mask archives: what a renderer reads back is the land fraction itself."""

from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from pmtiles.reader import MmapSource, Reader

from basemap.pipeline import land_mask
from basemap.processing.raster_tiles import GEOGRAPHIC, MERCATOR, TILE, land_fraction, land_in

BOX = (-0.5, -0.5, 1.5, 1.5)
MAX_ZOOM = 9


@pytest.fixture(scope="module")
def land(tmp_path_factory) -> Path:
    """A coast along a diagonal, a bay cut into it, and an islet 50 m across offshore."""
    islet = 0.00045  # degrees: about 50 m, narrower than a z7 pixel's samples
    features = [
        [[[0.2, -1], [2, -1], [2, 2], [0.8, 2], [0.2, -1]]],
        [[[-0.3, 0.3], [-0.3 + islet, 0.3], [-0.3 + islet, 0.3 + islet],
          [-0.3, 0.3 + islet], [-0.3, 0.3]]],
    ]
    path = tmp_path_factory.mktemp("land") / "land.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": c}}
        for c in features
    ]}))
    return path


@pytest.fixture(scope="module")
def archives(land, tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("tiles")
    built = {}
    for name, proj in land_mask.ARCHIVES.items():
        built[name] = land_mask.build(out / f"{name}.pmtiles", proj, land=land, low=land,
                                      max_zoom=MAX_ZOOM, bbox=BOX, workers=2)
    return built


def read(path: Path, z: int, x: int, y: int) -> np.ndarray:
    """A tile's land fraction as a renderer reads it: the tile, or else the
    nearest stored ancestor's pixels over it, or else sea."""
    with open(path, "rb") as f:
        reader = Reader(MmapSource(f))
        meta = reader.metadata()
        offset, complete = int(meta["zoom_offset"]), int(meta["complete_zoom"])
        for up in range(z + 1):
            az = z - up
            if z >= complete > az:
                break
            data = reader.get(az + offset, x >> up, y >> up)
            if data is None:
                continue
            frac = np.asarray(Image.open(io.BytesIO(data)), dtype=np.float32) / 255
            side = TILE >> up
            ox, oy = (x - ((x >> up) << up)) * side, (y - ((y >> up) << up)) * side
            part = frac[oy:oy + side, ox:ox + side]
            return np.kron(part, np.ones((1 << up, 1 << up), dtype=np.float32))
    return np.zeros((TILE, TILE), dtype=np.float32)


@pytest.mark.parametrize("name", list(land_mask.ARCHIVES))
def test_every_tile_reads_back_as_its_land(land, archives, name):
    proj = land_mask.ARCHIVES[name]
    checked = 0
    # All of it, as the build reads it: a tile at the box's edge reaches past it
    geoms = land_in(str(land), (-180.0, -90.0, 180.0, 90.0), proj)
    for z in range(MAX_ZOOM + 1):
        for x, y in proj.tiles_in_bbox(BOX, z):
            want = land_fraction(geoms, z, x, y, proj=proj, supersample=land_mask.SUPERSAMPLE)
            got = read(archives[name], z, x, y)
            if want.any() and not (want >= 1).all():
                # A shoreline tile is stored itself, to the nearest 1/255. The build
                # clips the land to each metatile first, which can move a vertex by a
                # rounding error and flip a sample on the edge: one or two of a
                # pixel's 64, on a pixel here and there.
                diff = np.abs(got - want)
                assert diff.max() <= 2 / land_mask.SUPERSAMPLE ** 2 + 0.5 / 255, (z, x, y)
                assert diff.mean() < 1e-3, (z, x, y)
            else:
                # A uniform one comes from its ancestor, which is uniform over it
                assert np.abs(got - want).max() < 0.05, (z, x, y)
            checked += 1
    assert checked >= 50


def test_the_islet_survives_to_the_deepest_zoom(land, archives):
    proj = MERCATOR
    x, y = proj.lonlat_to_tile(-0.3 + 0.0002, 0.3 + 0.0002, MAX_ZOOM)
    assert read(archives["land_mask"], MAX_ZOOM, x, y).max() > 0


def test_metadata_tells_the_reader_how_to_read(archives):
    for name, proj in land_mask.ARCHIVES.items():
        with open(archives[name], "rb") as f:
            reader = Reader(MmapSource(f))
            meta = reader.metadata()
            assert meta["format"] == "png"
            assert meta["crs"] == proj.crs
            assert meta["complete_zoom"] == str(land_mask.COMPLETE_ZOOM)
            assert meta["zoom_offset"] == str(proj.zoom_offset)
            assert reader.header()["max_zoom"] == MAX_ZOOM + proj.zoom_offset


def test_only_shoreline_tiles_are_stored_past_the_complete_zoom(archives):
    with open(archives["land_mask"], "rb") as f:
        reader = Reader(MmapSource(f))
        z = MAX_ZOOM
        # Deep inland, east of the diagonal coast, and open sea west of it
        assert reader.get(z, *MERCATOR.lonlat_to_tile(1.4, -0.4, z)) is None
        assert reader.get(z, *MERCATOR.lonlat_to_tile(-0.45, 1.4, z)) is None


def test_geographic_tiles_are_stored_a_zoom_down(archives):
    with open(archives["land_mask_geo"], "rb") as f:
        reader = Reader(MmapSource(f))
        x, y = GEOGRAPHIC.lonlat_to_tile(0.5, 0.5, 4)
        assert reader.get(4 + GEOGRAPHIC.zoom_offset, x, y) is not None

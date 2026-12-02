#!/usr/bin/env bash
# =============================================================================
# job.sh — rasterise the coastline for the renderers that colour the sea
# =============================================================================
# Runs inside the basemap-land-mask Job: unpacks the code revision run.sh put in
# the ConfigMap beside this script, fetches the two land layers the mask is cut
# from, runs `oceanbase run land-mask` and leaves both archives in the private
# build prefix, where promote.sh finds them:
#
#     s3://oceanstream-bucket/basemap-build/out/tiles/land_mask.pmtiles
#     s3://oceanstream-bucket/basemap-build/out/tiles/land_mask_geo.pmtiles
#
# Only the land is fetched, not the whole of basemap-build/inputs/: the step
# reads nothing else, and the rest is hundreds of gigabytes.
# =============================================================================
set -euo pipefail

: "${CODE_REV:?CODE_REV must name the code revision in the ConfigMap}"
BUILD="s3://${BASEMAP_S3_BUCKET:-oceanstream-bucket}/basemap-build"
DATA=/tmp/basemap-data
LAND="$DATA/gebco${BASEMAP_GEBCO_RELEASE:-2026}/work/land"
TILES="$DATA/gebco${BASEMAP_GEBCO_RELEASE:-2026}/tiles"
S3=(aws --endpoint-url "${BASEMAP_S3_ENDPOINT:-https://s3.waw3-1.cloudferro.com}" s3)
export HOME=/tmp UV_CACHE_DIR=/tmp/uv-cache UV_TOOL_DIR=/tmp/uv-tools UV_TOOL_BIN_DIR=/tmp/uv-bin
export PATH="/tmp/uv-bin:$PATH" AWS_EC2_METADATA_DISABLED=true
export BASEMAP_DATA_DIR="$DATA"

echo "=== tools and code $CODE_REV ==="
# A new pod's resolver can take a few seconds to answer: the first run of this
# Job died here on a DNS error, forty seconds after it was created.
for attempt in 1 2 3 4 5 6; do
    uv tool install --quiet awscli && break
    if [ "$attempt" = 6 ]; then echo "pypi.org is not reachable from this pod" >&2; exit 1; fi
    echo "  pypi.org not reachable yet (attempt $attempt); waiting 15 s"
    sleep 15
done
mkdir -p /tmp/src "$LAND" "$TILES"
tar -xzf "/opt/land-mask/ocean-basemap-$CODE_REV.tar.gz" -C /tmp/src
cd /tmp/src/ocean-basemap
uv sync --frozen --no-dev --quiet
nproc_cg=$(awk '{print int($1/$2)}' /sys/fs/cgroup/cpu.max 2>/dev/null || echo "?")
echo "  cgroup CPUs: $nproc_cg · render workers: ${BASEMAP_RENDER_WORKERS:-8}"

echo "=== land ==="
# The OSM land is the coastline every mask in the map is cut from; without it
# there is nothing to build. Natural Earth, for the low zooms, is fetched from
# its source if the build inputs do not hold it.
"${S3[@]}" cp --only-show-errors "$BUILD/inputs/gebco2026/work/land/osm_land.fgb" "$LAND/osm_land.fgb"
if ! "${S3[@]}" cp --only-show-errors "$BUILD/inputs/gebco2026/work/land/land_10m.geojson" \
        "$LAND/land_10m.geojson" 2>/dev/null; then
    echo "  land_10m.geojson is not among the inputs; converting Natural Earth's own"
    uv run --frozen --no-dev python - "$LAND" <<'PY'
import sys, urllib.request, zipfile
from pathlib import Path

import fiona

from basemap.config import NE_SHAPEFILES

land = Path(sys.argv[1])
ne = land / "natural_earth"
ne.mkdir(parents=True, exist_ok=True)
zip_path = ne / "ne_10m_land.zip"
urllib.request.urlretrieve(NE_SHAPEFILES["ne_10m_land"], zip_path)
zipfile.ZipFile(zip_path).extractall(ne)
# The shapefile says Polygon and holds MultiPolygons as well
with fiona.open(ne / "ne_10m_land.shp") as src, fiona.open(
    land / "land_10m.geojson", "w", driver="GeoJSON", crs=src.crs,
    schema={**src.schema, "geometry": "Unknown"},
) as dst:
    dst.writerecords(src)
PY
fi
ls -l "$LAND"

# One archive at a time, each stored as soon as it is built: the second takes
# as long as the first, and a failure in it should not cost both.
for name in land_mask land_mask_geo; do
    echo "=== $name $(date -Is) ==="
    BASEMAP_LAND_MASK_ARCHIVES="$name" uv run --frozen --no-dev oceanbase run land-mask
    "${S3[@]}" cp --only-show-errors --content-type application/vnd.pmtiles \
        "$TILES/$name.pmtiles" "$BUILD/out/tiles/$name.pmtiles"
    echo "  → $BUILD/out/tiles/$name.pmtiles  $(stat -c %s "$TILES/$name.pmtiles") bytes  $(date -Is)"
done
echo "Not public yet. Check them, then:"
echo "  ./deploy/edito/relief-build/promote.sh land_mask land_mask_geo"
echo "  ./deploy/edito/publish-versions.sh"

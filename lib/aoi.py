"""
lib/aoi.py
==========
Area of Interest (AOI) ingestion for the NAIP Data Pipeline.

Reads a GeoJSON or Shapefile, reprojects to WGS84 (EPSG:4326) if needed,
and exposes the geometry both as a GeoJSON-compatible dict (for M2M spatial
filtering) and as a bounding box tuple (west, south, east, north).

Supports:
  - GeoJSON files (.geojson, .json) — all features unioned into one geometry
  - Shapefiles (.shp) — all features unioned into one geometry
"""

import json
from pathlib import Path
from typing import Any

import fiona
from pyproj import CRS, Transformer
from shapely.geometry import mapping, shape
from shapely.ops import unary_union, transform

from lib.logger import get_logger

log = get_logger(__name__)


def load_aoi(path: str) -> dict[str, Any]:
    """
    Load an AOI file and return a normalised result dict.

    Args:
        path: Path to a GeoJSON (.geojson / .json) or Shapefile (.shp).

    Returns:
        A dict with keys:
          - "geometry":  GeoJSON geometry dict (in WGS84) of the unioned AOI
          - "bbox":      (west, south, east, north) bounding box tuple
          - "geojson":   Full GeoJSON FeatureCollection for reference

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If no valid geometries are found.
    """
    aoi_path = Path(path)
    if not aoi_path.exists():
        raise FileNotFoundError(f"AOI file not found: {aoi_path}")

    suffix = aoi_path.suffix.lower()
    log.info("Loading AOI from: %s", aoi_path)

    if suffix in (".geojson", ".json"):
        geometry, crs = _load_geojson(aoi_path)
    elif suffix == ".shp":
        geometry, crs = _load_shapefile(aoi_path)
    else:
        raise ValueError(
            f"Unsupported AOI format: '{suffix}'. "
            "Use .geojson, .json, or .shp"
        )

    # Reproject to WGS84 if the source CRS differs
    geometry = _ensure_wgs84(geometry, crs, aoi_path)

    bounds = geometry.bounds  # (minx, miny, maxx, maxy)
    bbox = (bounds[0], bounds[1], bounds[2], bounds[3])  # W, S, E, N

    geom_dict = mapping(geometry)

    log.info(
        "AOI loaded — bbox: W=%.6f S=%.6f E=%.6f N=%.6f",
        *bbox,
    )

    return {
        "geometry": geom_dict,
        "bbox": bbox,
        "geojson": {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "geometry": geom_dict, "properties": {}}],
        },
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _load_geojson(path: Path):
    """Read a GeoJSON file, union all feature geometries, return (geometry, crs_wkt)."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    features = data.get("features") or ([data] if data.get("type") == "Feature" else [])
    if not features:
        # Maybe it's a bare geometry
        if data.get("type") in (
            "Point", "MultiPoint", "LineString", "MultiLineString",
            "Polygon", "MultiPolygon", "GeometryCollection"
        ):
            features = [{"type": "Feature", "geometry": data, "properties": {}}]

    shapes = [shape(f["geometry"]) for f in features if f.get("geometry")]
    if not shapes:
        raise ValueError(f"No valid geometries found in {path}")

    union = unary_union(shapes)
    # GeoJSON is always WGS84 per spec
    crs = "EPSG:4326"
    log.debug("GeoJSON: %d feature(s) unioned", len(shapes))
    return union, crs


def _load_shapefile(path: Path):
    """Read a Shapefile with fiona, union all features, return (geometry, pyproj.CRS)."""
    with fiona.open(str(path), "r") as src:
        # src.crs is a pyproj.CRS object in fiona 1.9+
        crs = CRS(src.crs)
        shapes = [shape(feat["geometry"]) for feat in src if feat.get("geometry")]

    if not shapes:
        raise ValueError(f"No valid geometries found in {path}")

    union = unary_union(shapes)
    log.debug("Shapefile: %d feature(s) unioned, CRS: %s", len(shapes), crs.to_epsg() or crs.name)
    return union, crs


def _ensure_wgs84(geometry, crs, source_path: Path):
    """
    Reproject geometry to WGS84 if the source CRS is not already EPSG:4326.

    Uses pyproj.CRS.equals() for reliable CRS comparison — string matching on
    WKT is unreliable because projected CRS WKT (e.g. EPSG:3857 Web Mercator)
    contains "WGS 84" as the name of its base geographic CRS, which causes
    false positives.
    """
    wgs84 = CRS("EPSG:4326")

    # Handle the case where crs came from a GeoJSON (passed as a string)
    if isinstance(crs, str):
        crs = CRS(crs)

    if crs.equals(wgs84):
        return geometry

    epsg = crs.to_epsg()
    label = f"EPSG:{epsg}" if epsg else crs.name
    log.info("Reprojecting AOI from %s → EPSG:4326", label)

    # Use pyproj Transformer directly — more reliable than fiona.transform.transform_geom
    # always_xy=True ensures consistent (x, y) / (lon, lat) axis order regardless of CRS
    transformer = Transformer.from_crs(crs, wgs84, always_xy=True)
    reprojected = transform(transformer.transform, geometry)
    return reprojected


def bbox_to_m2m_spatial_filter(bbox: tuple) -> dict:
    """
    Convert a (west, south, east, north) bbox to an M2M API spatialFilter dict.

    Args:
        bbox: (west, south, east, north) in WGS84 decimal degrees.

    Returns:
        M2M-compatible spatialFilter dict using a GeoJSON MBR approach.
    """
    west, south, east, north = bbox
    return {
        "filterType": "mbr",
        "lowerLeft":  {"latitude": south, "longitude": west},
        "upperRight": {"latitude": north, "longitude": east},
    }

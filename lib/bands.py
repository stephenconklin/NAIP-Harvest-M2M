"""
lib/bands.py
============
Optional post-download band extraction for NAIP GeoTIFFs.

NAIP 4-band GeoTIFFs contain bands in this order:
  Band 1 — Red (R)
  Band 2 — Green (G)
  Band 3 — Blue (B)
  Band 4 — Near-Infrared (NIR)

Supported extraction presets:
  "rgb" → bands 1, 2, 3 → <scene>_rgb.tif   (natural color)
  "nir" → band  4       → <scene>_nir.tif    (near-infrared, single band)
  "cir" → bands 4, 1, 2 → <scene>_cir.tif   (color infrared: NIR-R-G composite)

Extracted files are written as GeoTIFF with LZW compression, preserving
the source CRS, geotransform, and NoData value. The source 4-band file
is optionally deleted after extraction.

Requires GDAL (osgeo.gdal).
"""

from pathlib import Path
from typing import Sequence

from lib.logger import get_logger

log = get_logger(__name__)

# Band indices (1-based) for each preset
_BAND_PRESETS: dict[str, list[int]] = {
    "rgb": [1, 2, 3],
    "nir": [4],
    "cir": [4, 1, 2],
}

_VALID_PRESETS = set(_BAND_PRESETS.keys())


def extract_bands(
    source_file: Path,
    presets: Sequence[str],
    delete_source: bool = False,
) -> list[Path]:
    """
    Extract band subsets from a NAIP 4-band GeoTIFF.

    Args:
        source_file:   Path to the downloaded 4-band GeoTIFF.
        presets:       One or more of "rgb", "nir", "cir".
        delete_source: If True, delete the source file after all extractions.

    Returns:
        List of Paths to the created output files.

    Raises:
        ImportError: If GDAL (osgeo) is not installed.
        FileNotFoundError: If source_file does not exist.
        ValueError: If an unrecognised preset name is given.
        RuntimeError: If GDAL fails to open or process the file.
    """
    try:
        from osgeo import gdal
        gdal.UseExceptions()
    except ImportError as exc:
        raise ImportError(
            "GDAL (osgeo) is required for band extraction. "
            "Install it with: pip install GDAL  (must match your system GDAL version)"
        ) from exc

    if not source_file.exists():
        raise FileNotFoundError(f"Source file not found: {source_file}")

    unknown = set(presets) - _VALID_PRESETS
    if unknown:
        raise ValueError(
            f"Unknown band preset(s): {unknown}. "
            f"Valid options are: {sorted(_VALID_PRESETS)}"
        )

    outputs: list[Path] = []

    for preset in presets:
        out_path = _extract_preset(source_file, preset, gdal)
        if out_path:
            outputs.append(out_path)

    if delete_source and outputs:
        # Only delete if at least one extraction succeeded
        try:
            source_file.unlink()
            log.info("Deleted source file: %s", source_file.name)
        except OSError as exc:
            log.warning("Could not delete source file %s: %s", source_file.name, exc)

    return outputs


def extract_bands_batch(
    source_files: list[Path],
    presets: Sequence[str],
    delete_source: bool = False,
) -> dict[Path, list[Path]]:
    """
    Run extract_bands() over a list of downloaded files.

    Args:
        source_files:  List of 4-band GeoTIFF paths.
        presets:       Band preset names to extract.
        delete_source: Delete each source file after extraction.

    Returns:
        Dict mapping each source Path to a list of extracted output Paths.
    """
    if not presets:
        return {}

    results: dict[Path, list[Path]] = {}
    total = len(source_files)

    for i, src in enumerate(source_files, start=1):
        log.info("Band extraction [%d/%d]: %s", i, total, src.name)
        try:
            extracted = extract_bands(src, presets, delete_source)
            results[src] = extracted
        except Exception as exc:
            log.error("Band extraction failed for %s: %s", src.name, exc)
            results[src] = []

    return results


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _extract_preset(source_file: Path, preset: str, gdal) -> Path | None:
    """
    Extract a single preset from source_file and write it as a GeoTIFF.

    Returns the output Path on success, None on failure.
    """
    band_indices = _BAND_PRESETS[preset]
    out_path = source_file.with_name(f"{source_file.stem}_{preset}.tif")

    if out_path.exists():
        log.info("  Skipping %s (already extracted): %s", preset.upper(), out_path.name)
        return out_path

    log.debug("  Extracting %s → %s", preset.upper(), out_path.name)

    # GDAL has no standard color-interpretation enum for infrared, so only
    # "rgb" gets explicit tagging — nir/cir are left as GDAL's default
    # (undefined), same as gdal_translate would leave them.
    color_interp = (
        [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand]
        if preset == "rgb" else None
    )

    src_ds = gdal.Open(str(source_file), gdal.GA_ReadOnly)
    if src_ds is None:
        log.error("GDAL could not open: %s", source_file)
        return None

    try:
        driver = gdal.GetDriverByName("GTiff")
        src_band = src_ds.GetRasterBand(1)
        nodata = src_band.GetNoDataValue()
        dtype = src_band.DataType
        xsize = src_ds.RasterXSize
        ysize = src_ds.RasterYSize

        create_options = [
            "COMPRESS=LZW",
            "TILED=YES",
            "BLOCKXSIZE=512",
            "BLOCKYSIZE=512",
            "BIGTIFF=IF_SAFER",
        ]

        out_ds = driver.Create(
            str(out_path),
            xsize,
            ysize,
            len(band_indices),
            dtype,
            create_options,
        )
        if out_ds is None:
            log.error("GDAL could not create output: %s", out_path)
            return None

        out_ds.SetGeoTransform(src_ds.GetGeoTransform())
        out_ds.SetProjection(src_ds.GetProjection())

        for out_band_idx, src_band_idx in enumerate(band_indices, start=1):
            src_b = src_ds.GetRasterBand(src_band_idx)
            data = src_b.ReadAsArray()
            out_b = out_ds.GetRasterBand(out_band_idx)
            out_b.WriteArray(data)
            if nodata is not None:
                out_b.SetNoDataValue(nodata)
            if color_interp:
                out_b.SetColorInterpretation(color_interp[out_band_idx - 1])
            out_b.FlushCache()

        out_ds.FlushCache()
        out_ds = None  # close file

    finally:
        src_ds = None  # close source

    log.info("  Extracted %s: %s", preset.upper(), out_path.name)
    return out_path

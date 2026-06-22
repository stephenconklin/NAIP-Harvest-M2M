#!/usr/bin/env python3
"""
naip_download.py
================
NAIP Data Pipeline — main entry point.

Downloads USDA National Agriculture Imagery Program (NAIP) imagery via the
USGS Machine-to-Machine (M2M) API for a user-defined area of interest and
date range(s). Supports parallel downloading via aria2c, checkpoint-based
resume, pre-download size estimation, and optional GDAL band extraction.

Usage
-----
    python naip_download.py --help
    python naip_download.py --config config.yaml --aoi my_area.geojson
    python naip_download.py --config config.yaml --aoi area.shp --start 2021-01-01 --end 2021-12-31
    python naip_download.py --config config.yaml --aoi area.geojson --dry-run

Configuration
-------------
All settings can be placed in config.yaml (copied from config.example.yaml).
CLI flags override values in the config file. Run with --help for all options.

Authentication
--------------
Generate your M2M application token at: https://ers.cr.usgs.gov/profile/access
Store it in config.yaml under credentials.token.

Dependencies
------------
See requirements.txt. Install with: pip install -r requirements.txt
aria2c is required for parallel downloads: brew install aria2 (macOS)
"""

import argparse
import sys
from pathlib import Path

import yaml

from lib.logger import setup_logging, get_logger
from lib.aoi import load_aoi, bbox_to_m2m_spatial_filter
from lib.m2m import M2MClient, M2MError
from lib.estimator import estimate_and_confirm
from lib.downloader import download_all
from lib.unzipper import unzip_downloads
from lib.bands import extract_bands_batch


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """
    Run the NAIP download pipeline.

    Returns:
        0 on success, 1 on error.
    """
    args = parse_args()
    cfg = load_config(args.config)
    apply_cli_overrides(cfg, args)

    # Logging must be set up before anything else emits records
    setup_logging(
        log_dir=cfg["logging"]["log_dir"],
        level=cfg["logging"]["level"],
    )
    log = get_logger(__name__)

    log.info("=" * 60)
    log.info("NAIP Data Pipeline")
    log.info("=" * 60)

    # ------------------------------------------------------------------
    # Extract-only mode — skip M2M and download, process existing files
    # ------------------------------------------------------------------
    if cfg.get("_extract_only"):
        return _run_extract_only(cfg, log)

    # ------------------------------------------------------------------
    # 1. Load AOI
    # ------------------------------------------------------------------
    aoi_path = cfg.get("aoi", {}).get("path", "")
    if not aoi_path:
        log.error("No AOI specified. Use --aoi or set aoi.path in config.yaml.")
        return 1

    try:
        aoi = load_aoi(aoi_path)
    except (FileNotFoundError, ValueError) as exc:
        log.error("AOI error: %s", exc)
        return 1

    spatial_filter = bbox_to_m2m_spatial_filter(aoi["bbox"])

    # ------------------------------------------------------------------
    # 2. Resolve date ranges
    # ------------------------------------------------------------------
    date_ranges = cfg.get("dates", {}).get("ranges", [])
    if not date_ranges:
        log.error(
            "No date ranges configured. "
            "Use --start/--end or set dates.ranges in config.yaml."
        )
        return 1

    log.info("Date range(s):")
    for dr in date_ranges:
        log.info("  %s → %s", dr["start"], dr["end"])

    # ------------------------------------------------------------------
    # 3. M2M API — search, options, URLs
    # ------------------------------------------------------------------
    creds = cfg.get("credentials", {})
    username = creds.get("username", "")
    token = creds.get("token", "")

    if not username:
        log.error(
            "M2M username not configured. "
            "Set credentials.username in config.yaml."
        )
        return 1
    if not token or token.startswith("YOUR_"):
        log.error(
            "M2M token not configured. "
            "Set credentials.token in config.yaml. "
            "Generate your token at: https://ers.cr.usgs.gov/profile/access"
        )
        return 1

    max_results = cfg.get("product", {}).get("max_results", 50000)

    try:
        with M2MClient(username=username, token=token) as client:
            # Scene search
            scenes = client.search_naip(
                spatial_filter=spatial_filter,
                date_ranges=date_ranges,
                max_results=max_results,
            )

            if not scenes:
                log.warning(
                    "No NAIP scenes found for the specified AOI and date range(s). "
                    "Try expanding the date range or AOI."
                )
                return 0

            # Download options (filter to GeoTIFF)
            download_options = client.get_download_options(scenes)

            if not download_options:
                log.warning(
                    "NAIP scenes were found but no GeoTIFF download options are "
                    "available. The scenes may not yet be staged on USGS servers."
                )
                return 0

            # Dry run: sizes are already in download_options — skip URL staging
            dry_run = cfg.get("_dry_run", False)
            if dry_run:
                estimate_and_confirm(download_options, dry_run=True)
                log.info("Exiting without downloading.")
                return 0

            # Request download URLs
            download_urls = client.get_download_urls(download_options)

    except M2MError as exc:
        log.error("M2M API error: %s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("Interrupted by user.")
        return 1

    # ------------------------------------------------------------------
    # 4. Pre-download size estimate + confirmation
    # ------------------------------------------------------------------
    confirmed = estimate_and_confirm(download_urls, dry_run=False)

    if not confirmed:
        log.info("Exiting without downloading.")
        return 0

    # ------------------------------------------------------------------
    # 5. Download
    # ------------------------------------------------------------------
    dl_cfg = cfg.get("download", {})
    output_dir = str(Path(cfg.get("output", {}).get("dir", ".")) / "output")

    try:
        completed_files = download_all(
            download_urls=download_urls,
            output_dir=output_dir,
            checkpoint_dir=dl_cfg.get("checkpoint_dir", "./checkpoints"),
            max_concurrent=dl_cfg.get("max_concurrent", 5),
            connections_per_file=dl_cfg.get("connections_per_file", 4),
            force_redownload=dl_cfg.get("force_redownload", False),
        )
    except KeyboardInterrupt:
        log.info("Download interrupted by user. Progress has been checkpointed.")
        return 1

    # ------------------------------------------------------------------
    # 6. Optional ZIP extraction
    # ------------------------------------------------------------------
    dl_cfg_unzip = cfg.get("download", {})
    if dl_cfg_unzip.get("unzip", True) and completed_files:
        log.info("Checking downloaded files for ZIP archives...")
        completed_files = unzip_downloads(
            files=completed_files,
            output_dir=Path(output_dir),
            keep_zip=dl_cfg_unzip.get("keep_zip", True),
            checkpoint_dir=Path(dl_cfg.get("checkpoint_dir", "./checkpoints")),
        )

    # ------------------------------------------------------------------
    # 7. Optional band extraction
    # ------------------------------------------------------------------
    band_cfg = cfg.get("bands", {})
    extract_presets = band_cfg.get("extract_bands", [])

    tif_files = [f for f in completed_files if f.suffix.lower() == ".tif"]

    if extract_presets and tif_files:
        log.info(
            "Running band extraction for preset(s): %s",
            ", ".join(extract_presets),
        )
        extract_bands_batch(
            source_files=tif_files,
            presets=extract_presets,
            delete_source=band_cfg.get("delete_source_after_extract", False),
        )

    log.info("=" * 60)
    log.info("Pipeline complete.")
    log.info("=" * 60)
    return 0


# ---------------------------------------------------------------------------
# Extract-only mode
# ---------------------------------------------------------------------------

def _run_extract_only(cfg: dict, log) -> int:
    """
    Standalone band extraction — no M2M API calls, no downloading.

    Scans the configured output directory for existing 4-band source GeoTIFFs
    (excludes files already ending in _rgb.tif, _nir.tif, _cir.tif) and runs
    the requested band extraction presets on each one.

    Args:
        cfg: Loaded and CLI-overridden config dict.
        log: Logger instance.

    Returns:
        0 on success, 1 on error.
    """
    output_dir = Path(cfg.get("output", {}).get("dir", ".")) / "output"
    extract_presets = cfg.get("bands", {}).get("extract_bands", [])
    delete_source = cfg.get("bands", {}).get("delete_source_after_extract", False)

    if not extract_presets:
        log.error(
            "--extract-only requires --extract-bands. "
            "Specify one or more of: rgb, nir, cir."
        )
        return 1

    if not output_dir.exists():
        log.error("Output directory does not exist: %s", output_dir)
        return 1

    # Glob for *.tif, exclude already-extracted band files
    extracted_suffixes = ("_rgb.tif", "_nir.tif", "_cir.tif")
    source_files = [
        p for p in sorted(output_dir.glob("*.tif"))
        if not any(p.name.endswith(s) for s in extracted_suffixes)
    ]

    if not source_files:
        log.warning(
            "No source GeoTIFFs found in: %s  "
            "(files ending in _rgb.tif/_nir.tif/_cir.tif are excluded as already extracted)",
            output_dir,
        )
        return 0

    log.info("Found %d source GeoTIFF(s) in: %s", len(source_files), output_dir)
    log.info("Extracting preset(s): %s", ", ".join(extract_presets))
    if delete_source:
        log.info("Source files will be deleted after extraction.")

    extract_bands_batch(
        source_files=source_files,
        presets=extract_presets,
        delete_source=delete_source,
    )

    log.info("=" * 60)
    log.info("Band extraction complete.")
    log.info("=" * 60)
    return 0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def load_config(config_path: str) -> dict:
    """
    Load YAML config file and return as a dict.

    Applies default values for any missing keys so callers can always
    safely access nested config fields.
    """
    path = Path(config_path)
    if not path.exists():
        print(
            f"Error: Config file not found: {path}\n"
            "Copy config.example.yaml to config.yaml and fill in your settings.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    # Ensure expected top-level keys exist with sane defaults
    cfg.setdefault("credentials", {})
    cfg.setdefault("aoi", {})
    cfg.setdefault("dates", {"ranges": []})
    cfg.setdefault("product", {"max_results": 50000})
    cfg.setdefault("bands", {"extract_bands": [], "delete_source_after_extract": False})
    cfg.setdefault("output", {"dir": "."})

    # output.dir is the run root; TIFFs land in <dir>/output/<state>/<year>/,
    # logs in <dir>/logs/, and checkpoints in <dir>/checkpoints/.
    output_base = Path(cfg["output"].get("dir", "."))

    dl = cfg.setdefault("download", {})
    dl.setdefault("max_concurrent", 5)
    dl.setdefault("connections_per_file", 4)
    dl.setdefault("checkpoint_dir", str(output_base / "checkpoints"))
    dl.setdefault("force_redownload", False)
    dl.setdefault("unzip", True)
    dl.setdefault("keep_zip", True)

    log_cfg = cfg.setdefault("logging", {})
    log_cfg.setdefault("log_dir", str(output_base / "logs"))
    log_cfg.setdefault("level", "INFO")

    return cfg


def apply_cli_overrides(cfg: dict, args: argparse.Namespace) -> None:
    """
    Apply CLI argument values over the loaded config dict (in place).

    CLI flags always win over config file values.
    """
    if args.aoi:
        cfg["aoi"]["path"] = args.aoi

    if args.token:
        cfg["credentials"]["token"] = args.token

    if args.output:
        cfg["output"]["dir"] = args.output

    if args.start and args.end:
        # Replace config date ranges with the single CLI-supplied range
        cfg["dates"]["ranges"] = [{"start": args.start, "end": args.end}]
    elif args.start or args.end:
        print(
            "Error: --start and --end must be used together.", file=sys.stderr
        )
        sys.exit(1)

    if args.max_concurrent is not None:
        cfg["download"]["max_concurrent"] = args.max_concurrent

    if args.extract_bands:
        cfg["bands"]["extract_bands"] = args.extract_bands

    if args.delete_source:
        cfg["bands"]["delete_source_after_extract"] = True

    if args.force_redownload:
        cfg["download"]["force_redownload"] = True

    if args.no_unzip:
        cfg["download"]["unzip"] = False

    if args.no_keep_zip:
        cfg["download"]["keep_zip"] = False

    if args.log_level:
        cfg["logging"]["level"] = args.log_level.upper()

    cfg["_dry_run"] = args.dry_run
    cfg["_extract_only"] = args.extract_only


# ---------------------------------------------------------------------------
# CLI argument parser
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="naip_download.py",
        description=(
            "Download USDA NAIP imagery via the USGS M2M API.\n"
            "All settings can be placed in config.yaml; "
            "CLI flags override config values."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
examples:
  # Basic run using config.yaml
  python naip_download.py --config config.yaml --aoi my_area.geojson

  # Override date range from CLI
  python naip_download.py --config config.yaml --aoi area.geojson \\
      --start 2021-01-01 --end 2021-12-31

  # Dry run — estimate size without downloading
  python naip_download.py --config config.yaml --aoi area.geojson --dry-run

  # Download and extract RGB + NIR bands
  python naip_download.py --config config.yaml --aoi area.geojson \\
      --extract-bands rgb nir
        """,
    )

    # --- Config ---
    parser.add_argument(
        "--config", "-c",
        default="config.yaml",
        metavar="FILE",
        help="Path to YAML config file (default: config.yaml)",
    )

    # --- AOI ---
    parser.add_argument(
        "--aoi",
        metavar="FILE",
        help="Path to AOI file (.geojson, .json, or .shp). Overrides config.",
    )

    # --- Dates ---
    parser.add_argument(
        "--start",
        metavar="YYYY-MM-DD",
        help="Start date (inclusive). Must be paired with --end.",
    )
    parser.add_argument(
        "--end",
        metavar="YYYY-MM-DD",
        help="End date (inclusive). Must be paired with --start.",
    )

    # --- Credentials ---
    parser.add_argument(
        "--token",
        metavar="TOKEN",
        help="USGS M2M application token. Overrides config (avoid using in scripts — prefer config.yaml).",
    )

    # --- Output ---
    parser.add_argument(
        "--output", "-o",
        metavar="DIR",
        help=(
            "Run base directory. TIFFs are saved to <DIR>/output/<state>/<year>/; "
            "logs and checkpoints go to <DIR>/logs/ and <DIR>/checkpoints/. "
            "Overrides config."
        ),
    )

    # --- Download options ---
    parser.add_argument(
        "--max-concurrent",
        type=int,
        metavar="N",
        help="Number of simultaneous downloads (default: 5).",
    )
    parser.add_argument(
        "--force-redownload",
        action="store_true",
        help="Re-download files even if already present in the checkpoint.",
    )

    # --- Band extraction ---
    parser.add_argument(
        "--extract-bands",
        nargs="+",
        choices=["rgb", "nir", "cir"],
        metavar="PRESET",
        help=(
            "Band presets to extract after download. "
            "Choices: rgb, nir, cir. Multiple allowed."
        ),
    )
    parser.add_argument(
        "--delete-source",
        action="store_true",
        help="Delete the 4-band source GeoTIFF after band extraction.",
    )

    # --- ZIP handling ---
    parser.add_argument(
        "--no-unzip",
        action="store_true",
        help=(
            "Skip automatic ZIP extraction after download. "
            "By default, ZIP archives delivered by M2M are extracted and "
            "renamed to their canonical DOQQ filenames."
        ),
    )
    parser.add_argument(
        "--no-keep-zip",
        action="store_true",
        help=(
            "Delete the ZIP archive after extraction (default: keep it). "
            "Has no effect if --no-unzip is set."
        ),
    )

    # --- Extract only ---
    parser.add_argument(
        "--extract-only",
        action="store_true",
        help=(
            "Skip download. Scan <output.dir>/output/ for existing 4-band GeoTIFFs "
            "and run band extraction only. Requires --extract-bands."
        ),
    )

    # --- Dry run ---
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Search and estimate download size without downloading anything.",
    )

    # --- Logging ---
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        metavar="LEVEL",
        help="Log verbosity level (default: INFO).",
    )

    return parser.parse_args()


# ---------------------------------------------------------------------------
# Script entry
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    sys.exit(main())

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

NAIP-Harvest-M2M is a CLI pipeline for downloading USDA National Agriculture Imagery Program (NAIP) imagery via the USGS Machine-to-Machine (M2M) API. It targets GIS professionals who need bulk, resumable, parallel downloads with optional GDAL band extraction. Code is intended to be clean, well-documented, and shared publicly on GitHub.

## Environment Setup

```bash
conda env create -f environment.yaml
conda activate naip-pipeline
```

This installs Python 3.11, GDAL, Fiona, Shapely, pyproj, requests, pyyaml, tqdm, and aria2c via conda-forge. No `pip install` or `requirements.txt` step needed.

## Running the Pipeline

```bash
# Setup (once)
cp config.example.yaml config.yaml
# Then edit config.yaml with USGS credentials and AOI path

# Basic run
python naip_download.py --config config.yaml --aoi my_area.geojson

# Dry run (estimate only, no download)
python naip_download.py --config config.yaml --aoi my_area.geojson --dry-run

# Override date range from CLI
python naip_download.py --config config.yaml --aoi area.geojson --start 2021-01-01 --end 2021-12-31

# Download with band extraction
python naip_download.py --config config.yaml --aoi area.geojson --extract-bands rgb nir

# Extract bands from already-downloaded files (no API calls)
python naip_download.py --config config.yaml --extract-only --extract-bands rgb --output ./my-run

# Resume interrupted download (just re-run the same command — checkpoint handles it)
python naip_download.py --config config.yaml --aoi my_area.geojson

# Force re-download
python naip_download.py --config config.yaml --aoi my_area.geojson --force-redownload

# Skip ZIP extraction after download
python naip_download.py --config config.yaml --aoi my_area.geojson --no-unzip

# Extract ZIPs but delete the archive afterward
python naip_download.py --config config.yaml --aoi my_area.geojson --no-keep-zip

# Debug logging
python naip_download.py --config config.yaml --aoi my_area.geojson --log-level DEBUG
```

There are no automated tests in this project. Manual testing uses `--dry-run` and `--log-level DEBUG`.

## Architecture

### Pipeline Flow (naip_download.py)

`main()` runs seven sequential steps; each step feeds directly into the next:

1. **AOI** (`lib/aoi.py`) — Loads GeoJSON or Shapefile, unions all features, reprojects to WGS84, returns `{geometry, bbox, geojson}`. Only the bbox is passed to M2M (as an MBR spatial filter).

2. **Date ranges** — Read from `config.yaml` as a list of `{start, end}` dicts. CLI `--start`/`--end` replaces the entire list (not append). `product.resolution` optionally filters to a specific GSD ("30cm", "50cm", etc.); `product.max_results` caps the scene-search page size (default 50,000; M2M hard cap is also 50,000).

3. **M2M API** (`lib/m2m.py`) — `M2MClient` is a context manager that logs in on enter and logs out on exit. Three-step API flow:
   - `search_naip()` → `scene-search` endpoint (one call per date range; deduplicates by `entityId`)
   - `get_download_options()` → `download-options` endpoint (chunked at 5,000 entity IDs); filters to `available=True` + `downloadSystem="dds"`, then `_prefer_geotiff()` selects one product per scene (preference: "Full Resolution" > "geotiff/tif" in name > first available)
   - `get_download_urls()` → `download-request` then polls `download-retrieve` until all URLs are staged (30s interval, 60 attempts = 30 min max). When M2M marks requests as `duplicateProducts` it returns the original label; the poller uses that label because DDS tracks the queue under the first label, not the current one. DDS staging from cold storage typically takes several minutes; `available: []` with `queueSize: N` means files are queued but not yet staged.

4. **Estimation** (`lib/estimator.py`) — Sums M2M-reported file sizes; falls back to 150 MB/scene average when sizes are 0. Prompts `[y/N]` unless `--dry-run`. `--dry-run` exits here using sizes from `download-options` (step 3) — it does **not** call `get_download_urls()`, so no URL staging occurs.

5. **Download** (`lib/downloader.py`) — Prefers `aria2c` (multi-connection parallel); falls back to sequential `requests` if `aria2c` is not on PATH. aria2c runs in batches (4× `max_concurrent`, min 20 files); checkpoint is written after each file completes. Checkpoint is a JSON dict keyed by `entityId` stored at `checkpoints/completed_downloads.json`. The skip check uses the checkpointed path (not the computed dest) so files renamed by the unzipper are correctly skipped on re-runs. Files are saved flat under `<output.dir>/output/<scene>.tif` — there is no `<state>/<year>/` subdirectory structure.

6. **ZIP extraction** (`lib/unzipper.py`) — M2M sometimes delivers NAIP scenes as ZIP archives even when a GeoTIFF product is selected. After download, each file is inspected by magic bytes; ZIPs are extracted to the output directory using the canonical DOQQ filename from inside the archive (e.g. `m_3807905_ne_17_060_20200703.tif`). The original archive is renamed to `.zip` (`keep_zip: true`) or deleted. The checkpoint is updated to point at the extracted TIF so future runs skip correctly. Controlled by `download.unzip` and `download.keep_zip` in config, or `--no-unzip` / `--no-keep-zip` CLI flags.

7. **Band extraction** (`lib/bands.py`) — Uses the GDAL Python API (`osgeo.gdal`, not the `gdal_translate` CLI) to extract RGB (bands 1,2,3), NIR (band 4), or CIR (bands 4,1,2) subsets. Output files use `_rgb.tif`, `_nir.tif`, `_cir.tif` suffixes. `--extract-only` flag skips steps 1–6 entirely and scans the output directory for source TIFFs. `bands.delete_source_after_extract: true` removes the original 4-band TIF after extraction to save disk space.

### Config / CLI Override Pattern

`load_config()` builds a dict with all defaults applied. `apply_cli_overrides()` mutates that dict in-place — CLI always wins. Two private keys are injected: `_dry_run` and `_extract_only`. All downstream modules receive the merged `cfg` dict; they do not read config files themselves.

### Authentication

Password-based M2M login was deprecated February 2025. This pipeline uses the `login-token` endpoint with a 64-character application token (not the ERS password). Token is stored in `config.yaml` (gitignored). Credentials needed: `credentials.username` + `credentials.token`.

## Key Files

| File | Role |
|------|------|
| `naip_download.py` | Entry point; orchestrates all steps |
| `lib/m2m.py` | USGS M2M API client (auth, search, download URLs) |
| `lib/aoi.py` | AOI ingestion and reprojection |
| `lib/downloader.py` | aria2c parallel download + checkpoint |
| `lib/unzipper.py` | ZIP detection, extraction, checkpoint update |
| `lib/estimator.py` | Pre-download size estimate + confirmation prompt |
| `lib/bands.py` | GDAL band extraction |
| `lib/logger.py` | Logging setup (file + terminal mirror) |
| `config.example.yaml` | Fully documented config template |

## Conventions

- Code quality and documentation are a priority — this is a public portfolio project.
- All modules use `lib/logger.py`'s `get_logger(__name__)` pattern; never `print()` for pipeline status (only `estimator.py` uses `print()` for the interactive prompt).
- `config.yaml` is gitignored. Never commit credentials. `config.example.yaml` is the committed template.
- `shapefiles/` contains sample AOIs (Dolly Sods, West Virginia) for testing.
- `output.dir` is the run base directory. The pipeline creates three subdirectories within it: `output/` for TIFFs (flat, no `<state>/<year>/` breakdown), `logs/` for log files, and `checkpoints/` for resume state (e.g. if `output.dir` is `/data/run1`, TIFFs go to `/data/run1/output/`, logs to `/data/run1/logs/`). Override log or checkpoint paths individually with `logging.log_dir` or `download.checkpoint_dir` in config.

## Working with Claude Code

- **Do not assume the user's intent.** If the goal or approach is unclear, ask before proceeding.
- **Claude is not an author or contributor.** Do not add Claude to commit messages, file headers, changelogs, or any attribution. Commits are the user's work.
- **Prep commits for review.** Draft a commit message and present it to the user for approval before running `git commit`. Never commit autonomously.
- **Keep CLAUDE.md and memory up to date.** When project decisions, conventions, or context change, update this file and the memory files under `.claude/` so future sessions stay accurate.
- **Branch strategy.** All work happens on `main` unless otherwise indicated for a specific task.
- **README updates.** Update `README.md` alongside any feature change — they ship together.
- **Refactoring and scope.** Do not refactor surrounding code or add features beyond what was asked. If a suggestion seems worthwhile, raise it — but don't act on it without discussion.
- **New dependencies.** Always ask before adding a package to `environment.yaml`.
- **Destructive operations.** Always confirm before deleting files, resetting git state, or overwriting checkpoints or output data.
- **License compliance.** If any external code is referenced or adapted, flag it and handle attribution per this project's MIT license. Conceptual references don't require credit, but reproduction does.

# NAIP Data Pipeline

A fast, configurable command-line pipeline for downloading [USDA National Agriculture Imagery Program (NAIP)](https://www.fsa.usda.gov/programs-and-services/aerial-photography/imagery-programs/naip-imagery/) imagery using the [USGS Machine-to-Machine (M2M) API](https://m2m.cr.usgs.gov/).

Define your area of interest with a GeoJSON or Shapefile, set your date range(s), and the pipeline handles everything — scene discovery, pre-download size estimation, parallel downloading, checkpoint-based resume, and optional band extraction.

---

## Features

- **AOI-based search** — accepts GeoJSON or Shapefile as the download boundary
- **Flexible date ranges** — single or multiple start/end date pairs
- **Pre-download estimate** — reports scene count and estimated size before any transfer begins; prompts to confirm or abort
- **Fast parallel downloads** — uses [aria2c](https://aria2.github.io/) for multi-connection, multi-file concurrent downloading
- **Checkpoint & resume** — tracks completed downloads; interrupted runs pick up where they left off without re-downloading
- **Band extraction** — optional GDAL-based extraction of RGB, NIR, or CIR subsets from the 4-band GeoTIFF source
- **Full logging** — timestamped log file per run plus mirrored terminal output
- **Config + CLI** — YAML config file for defaults; all settings overridable via CLI flags

---

## Requirements

### Dependencies

| Tool | Purpose |
|------|---------|
| Python 3.11 | Runtime |
| GDAL 3.6+ | AOI reprojection, band extraction |
| aria2c | Parallel downloads |
| conda (conda-forge) | Recommended package manager |

All dependencies — including GDAL and aria2c — are installed automatically via the conda environment (see [Installation](#installation)).

> aria2c is strongly recommended. Without it the pipeline falls back to sequential Python downloads, which is significantly slower.

---

## USGS Account Setup

NAIP data is downloaded free of charge via the USGS M2M API. A one-time account setup is required:

1. **Create a free USGS EROS account** at [ers.cr.usgs.gov](https://ers.cr.usgs.gov/register)

2. **Request M2M access** — log in, go to **Profile → Access** (`ers.cr.usgs.gov/profile/access`), click **Request Access**, and select **MACHINE**. Fill out the short usage survey. Approval typically takes 1–2 business days.

3. **Generate an application token** — once approved, generate your 64-character token at the same profile page. See the [M2M Token Documentation](https://www.usgs.gov/media/files/m2m-application-token-documentation) for details.

> **Note:** The legacy password-based M2M login was deprecated in February 2025. This pipeline uses the current token-based authentication (`login-token` endpoint).

---

## Installation

```bash
git clone https://github.com/YOUR_USERNAME/NAIP-Harvest-M2M.git
cd NAIP-Harvest-M2M
conda env create -f environment.yaml
conda activate naip-pipeline
```

---

## Configuration

Copy the example config and fill in your settings:

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml`:

```yaml
credentials:
  username: "your_usgs_username"
  token: "YOUR_64_CHARACTER_APPLICATION_TOKEN_HERE"

aoi:
  path: "/path/to/my_area.geojson"

dates:
  ranges:
    - start: "2020-01-01"
      end:   "2020-12-31"

output:
  dir: "./output"
```

`config.yaml` is gitignored and will never be committed. See [config.example.yaml](config.example.yaml) for all available options with documentation.

---

## Usage

### Basic download

```bash
python naip_download.py --config config.yaml --aoi my_area.geojson
```

### Override date range from the command line

```bash
python naip_download.py --config config.yaml \
    --aoi my_area.geojson \
    --start 2021-01-01 \
    --end 2021-12-31
```

### Dry run — estimate without downloading

```bash
python naip_download.py --config config.yaml --aoi my_area.geojson --dry-run
```

### Download and extract RGB + NIR bands

```bash
python naip_download.py --config config.yaml \
    --aoi my_area.geojson \
    --extract-bands rgb nir
```

### Resume an interrupted download

Simply re-run the same command. The checkpoint file tracks completed scenes; only missing files are downloaded.

```bash
python naip_download.py --config config.yaml --aoi my_area.geojson
```

### Force re-download everything

```bash
python naip_download.py --config config.yaml --aoi my_area.geojson --force-redownload
```

### All CLI options

```
python naip_download.py --help
```

| Flag | Description |
|------|-------------|
| `--config FILE` | YAML config file (default: `config.yaml`) |
| `--aoi FILE` | AOI file (.geojson, .json, .shp) |
| `--start YYYY-MM-DD` | Start date (use with `--end`) |
| `--end YYYY-MM-DD` | End date (use with `--start`) |
| `--token TOKEN` | M2M application token |
| `--output DIR` | Output directory |
| `--max-concurrent N` | Simultaneous downloads (default: 5) |
| `--extract-bands PRESET` | Band presets: `rgb`, `nir`, `cir` (multiple allowed) |
| `--delete-source` | Delete 4-band source after band extraction |
| `--force-redownload` | Re-download files already in checkpoint |
| `--no-unzip` | Skip automatic ZIP extraction after download |
| `--no-keep-zip` | Delete ZIP archive after extraction (default: keep) |
| `--extract-only` | Skip download; extract bands from existing files in output dir |
| `--dry-run` | Search and estimate only; no download |
| `--log-level LEVEL` | DEBUG, INFO, WARNING, ERROR |

---

## Output

Downloaded files are written to the configured output directory:

```
output/
  m_3807708_ne_18_060_20210815.tif      # 4-band RGBI GeoTIFF
  m_3807708_ne_18_060_20210815.xml      # USGS metadata sidecar
  m_3807708_ne_18_060_20210815.zip      # Original archive (if keep_zip: true)
  m_3807708_ne_18_060_20210815_rgb.tif  # RGB extract (if --extract-bands rgb)
  m_3807708_ne_18_060_20210815_nir.tif  # NIR extract (if --extract-bands nir)
```

Filenames follow the standard USGS DOQQ naming convention:
`m_{quadrangle}_{corner}_{utm_zone}_{resolution}_{date}.tif`

> **Note on ZIP delivery:** M2M sometimes delivers NAIP scenes as ZIP archives even when a GeoTIFF product is selected. The pipeline automatically detects and extracts these, renaming files to the canonical DOQQ filename found inside the archive. The original archive is kept as a `.zip` by default (`keep_zip: true` in config).

Log files and checkpoint files are written alongside the output directory — to `<output_dir>/../logs/` and `<output_dir>/../checkpoints/` respectively. Setting `output.dir` in config is all that's needed; the sibling directories are created automatically.

---

## NAIP Data Overview

NAIP imagery is collected on a state-by-state cycle, typically every 2–3 years. Key specs:

| Parameter | Details |
|-----------|---------|
| Bands | 4-band (Red, Green, Blue, Near-Infrared) |
| Resolution | 30 cm, 50 cm, 60 cm, or 100 cm (varies by year/state) |
| Tile unit | 3.75-minute quarter-quad (~10 × 10 km at mid-latitudes) |
| Coverage | Conterminous US + Hawaii (Hawaii added 2021) |
| Availability | 2002–present; programmatic access from ~2010 |
| Format | GeoTIFF |
| Coordinate system | UTM (zone varies by location) |

---

## Band Extraction Presets

When `--extract-bands` is used, the pipeline calls GDAL to extract band subsets from each downloaded 4-band GeoTIFF:

| Preset | Bands extracted | Output suffix | Use case |
|--------|----------------|---------------|----------|
| `rgb`  | 1 (R), 2 (G), 3 (B) | `_rgb.tif` | Natural color visualization |
| `nir`  | 4 (NIR) | `_nir.tif` | Vegetation analysis, single-band NIR |
| `cir`  | 4 (NIR), 1 (R), 2 (G) | `_cir.tif` | Color infrared composite |

Extracted files are LZW-compressed, tiled GeoTIFFs with the same CRS and geotransform as the source.

---

## Project Structure

```
NAIP-Harvest-M2M/
├── naip_download.py        # Main entry point
├── config.example.yaml     # Documented config template
├── environment.yaml        # Conda environment (Python 3.11, GDAL, aria2c, …)
├── lib/
│   ├── m2m.py              # USGS M2M API client
│   ├── aoi.py              # AOI loading and reprojection
│   ├── estimator.py        # Pre-download size estimation
│   ├── downloader.py       # aria2c parallel download + checkpoint
│   ├── unzipper.py         # ZIP detection, extraction, and checkpoint update
│   ├── bands.py            # GDAL band extraction
│   └── logger.py           # Logging setup
└── shapefiles/             # Sample AOIs for testing (Dolly Sods, WV)

# Runtime directories — created automatically under output.dir's parent:
#   <output_dir>/../logs/           log files (gitignored)
#   <output_dir>/../checkpoints/    checkpoint files (gitignored)
```

---

## Acknowledgements

The following open-source projects were consulted during the development of this pipeline as conceptual references for working with NAIP data:

- [nst-guide/naip](https://github.com/nst-guide/naip) — NAIP tile downloading and web map tile generation via USGS National Map API (MIT License)
- [DakotaHester/nrcs_naip_scraper](https://github.com/DakotaHester/nrcs_naip_scraper) — NAIP county mosaic downloading via USDA NRCS (MIT License)

No code from these projects was reproduced in this pipeline.

---

## License

MIT License — see [LICENSE](LICENSE) for details.

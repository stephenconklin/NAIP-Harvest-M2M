"""
lib/downloader.py
=================
Parallel download engine for the NAIP Data Pipeline.

Uses aria2c for maximum throughput — it opens multiple connections per file
and downloads multiple files concurrently. A JSON checkpoint file tracks
every completed download so interrupted runs resume cleanly without
re-downloading files already on disk.

aria2c must be installed on the system:
  macOS:  brew install aria2
  Ubuntu: sudo apt install aria2

Fallback: If aria2c is not found, the downloader falls back to a sequential
Python requests-based download so the pipeline still functions, at the cost
of speed.
"""

import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import requests
from tqdm import tqdm

from lib.logger import get_logger

log = get_logger(__name__)

# Checkpoint filename written to the checkpoint directory
_CHECKPOINT_FILENAME = "completed_downloads.json"


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def download_all(
    download_urls: list[dict],
    output_dir: str,
    checkpoint_dir: str,
    max_concurrent: int = 5,
    connections_per_file: int = 4,
    force_redownload: bool = False,
) -> list[Path]:
    """
    Download all scenes to output_dir using aria2c (or requests fallback).

    Skips files already recorded in the checkpoint and already present on disk.
    Writes a checkpoint entry for each successfully completed download.

    Args:
        download_urls:        List of dicts with "url", "displayId", "filesize".
        output_dir:           Root directory for downloaded files.
        checkpoint_dir:       Directory for the checkpoint JSON file.
        max_concurrent:       aria2c --max-concurrent-downloads.
        connections_per_file: aria2c --split / --max-connection-per-server.
        force_redownload:     If True, ignore checkpoint and re-download everything.

    Returns:
        List of Paths to successfully downloaded files.
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    ckpt_path = Path(checkpoint_dir)
    ckpt_path.mkdir(parents=True, exist_ok=True)

    checkpoint = _load_checkpoint(ckpt_path) if not force_redownload else {}

    # Separate already-done from pending.
    # Use the checkpointed path (not the computed dest) for the existence check —
    # the file may have been renamed by the unzipper after a previous run.
    pending = []
    skipped_files: list[Path] = []
    for dl in download_urls:
        dest = _destination_path(out_path, dl)
        eid = dl.get("entityId", "")
        if not force_redownload and eid in checkpoint:
            ckpt_file = Path(checkpoint[eid])
            if ckpt_file.exists():
                log.debug("Skipping (already downloaded): %s", ckpt_file.name)
                skipped_files.append(ckpt_file)
                continue
        pending.append((dl, dest))

    if skipped_files:
        log.info("Skipping %d already-downloaded scene(s).", len(skipped_files))

    if not pending:
        log.info("All scenes already downloaded. Nothing to do.")
        return skipped_files

    log.info("Downloading %d scene(s) to: %s", len(pending), out_path)

    if shutil.which("aria2c"):
        completed = _download_aria2c(
            pending, ckpt_path, checkpoint, max_concurrent, connections_per_file
        )
    else:
        log.warning(
            "aria2c not found — falling back to sequential Python download. "
            "Install aria2c for much faster parallel downloads: brew install aria2"
        )
        completed = _download_requests_fallback(pending, ckpt_path, checkpoint)

    log.info(
        "Download complete: %d succeeded, %d skipped, %d failed.",
        len(completed),
        len(skipped_files),
        len(pending) - len(completed),
    )
    return completed + skipped_files


# ---------------------------------------------------------------------------
# aria2c download
# ---------------------------------------------------------------------------

def _download_aria2c(
    pending: list[tuple[dict, Path]],
    ckpt_path: Path,
    checkpoint: dict,
    max_concurrent: int,
    connections_per_file: int,
) -> list[Path]:
    """
    Build an aria2c input file and run the download in one call.

    aria2c's input file format:
        <URL>
          dir=<output_directory>
          out=<filename>

    We download in batches to update the checkpoint progressively rather than
    waiting for the entire queue to finish before recording any progress.
    """
    completed: list[Path] = []
    batch_size = max(max_concurrent * 4, 20)  # process N files per aria2c call

    for batch_start in range(0, len(pending), batch_size):
        batch = pending[batch_start : batch_start + batch_size]
        log.info(
            "Batch %d–%d of %d",
            batch_start + 1,
            min(batch_start + batch_size, len(pending)),
            len(pending),
        )

        # Write aria2c input file for this batch
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as tmp:
            for dl_dict, dest in batch:
                tmp.write(f"{dl_dict['url']}\n")
                tmp.write(f"  dir={dest.parent}\n")
                tmp.write(f"  out={dest.name}\n")
            input_file = tmp.name

        cmd = [
            "aria2c",
            f"--input-file={input_file}",
            f"--max-concurrent-downloads={max_concurrent}",
            f"--split={connections_per_file}",
            f"--max-connection-per-server={connections_per_file}",
            "--continue=true",          # resume partial downloads
            "--auto-file-renaming=false",
            "--allow-overwrite=true",
            "--summary-interval=30",    # progress summary every 30s
            "--console-log-level=warn",
        ]

        log.debug("Running: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=False)

        Path(input_file).unlink(missing_ok=True)

        if result.returncode not in (0, 1):
            # aria2c exit code 1 means some downloads failed — we check individually
            log.error("aria2c exited with code %d", result.returncode)

        # Verify each file in the batch and update checkpoint
        for dl_dict, dest in batch:
            if dest.exists() and dest.stat().st_size > 0:
                completed.append(dest)
                eid = dl_dict.get("entityId", _url_hash(dl_dict["url"]))
                checkpoint[eid] = str(dest)
                _save_checkpoint(ckpt_path, checkpoint)
                log.debug("Downloaded: %s", dest.name)
            else:
                log.warning("Failed or incomplete: %s", dest.name)

    return completed


# ---------------------------------------------------------------------------
# Requests fallback (sequential)
# ---------------------------------------------------------------------------

def _download_requests_fallback(
    pending: list[tuple[dict, Path]],
    ckpt_path: Path,
    checkpoint: dict,
) -> list[Path]:
    """Sequential download using requests with a tqdm progress bar per file."""
    completed: list[Path] = []

    for dl_dict, dest in pending:
        url = dl_dict["url"]
        display = dl_dict.get("displayId", dest.name)
        log.info("Downloading: %s", display)

        dest.parent.mkdir(parents=True, exist_ok=True)

        try:
            with requests.get(url, stream=True, timeout=120) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                with (
                    open(dest, "wb") as f,
                    tqdm(
                        total=total,
                        unit="B",
                        unit_scale=True,
                        desc=display[:40],
                        leave=False,
                    ) as pbar,
                ):
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        f.write(chunk)
                        pbar.update(len(chunk))

            completed.append(dest)
            eid = dl_dict.get("entityId", _url_hash(url))
            checkpoint[eid] = str(dest)
            _save_checkpoint(ckpt_path, checkpoint)

        except Exception as exc:
            log.error("Error downloading %s: %s", display, exc)
            if dest.exists():
                dest.unlink()  # remove partial file

    return completed


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def _load_checkpoint(ckpt_path: Path) -> dict:
    """Load the checkpoint JSON, returning an empty dict if it doesn't exist."""
    ckpt_file = ckpt_path / _CHECKPOINT_FILENAME
    if ckpt_file.exists():
        try:
            with open(ckpt_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            log.info("Checkpoint loaded: %d previously completed download(s).", len(data))
            return data
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Could not read checkpoint file (%s) — starting fresh.", exc)
    return {}


def _save_checkpoint(ckpt_path: Path, checkpoint: dict) -> None:
    """Atomically write the checkpoint dict to disk."""
    ckpt_file = ckpt_path / _CHECKPOINT_FILENAME
    tmp_file = ckpt_file.with_suffix(".tmp")
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(checkpoint, f, indent=2)
        tmp_file.replace(ckpt_file)
    except OSError as exc:
        log.warning("Could not write checkpoint: %s", exc)


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _destination_path(output_dir: Path, dl_dict: dict) -> Path:
    """
    Derive the local destination path for a download.

    Uses the displayId to construct a meaningful filename. Falls back to
    deriving a name from the URL if displayId is unavailable.
    """
    display_id = dl_dict.get("displayId", "").strip()
    if display_id:
        filename = display_id if "." in display_id else f"{display_id}.tif"
    else:
        # Last path segment of the URL
        url_path = dl_dict.get("url", "unknown")
        filename = url_path.split("/")[-1].split("?")[0] or "scene.tif"

    return output_dir / filename


def _url_hash(url: str) -> str:
    """Short hash of a URL, used as a fallback checkpoint key."""
    return hashlib.md5(url.encode()).hexdigest()[:12]

"""
lib/unzipper.py
===============
Post-download ZIP detection and extraction for the NAIP Data Pipeline.

M2M sometimes delivers NAIP scenes as ZIP archives even when the download
option is selected as a GeoTIFF product. The archive contains the true
DOQQ-named .tif (and a sidecar .xml). This module:

  1. Detects whether a downloaded file is a ZIP (by magic bytes, not extension).
  2. Extracts all .tif and .xml members to the output directory using the
     canonical DOQQ filename from inside the archive.
  3. Renames or deletes the original archive according to the keep_zip setting.
  4. Updates the checkpoint so future runs skip already-extracted scenes.

Non-ZIP files pass through unchanged.
"""

import json
import zipfile
from pathlib import Path

from lib.logger import get_logger

log = get_logger(__name__)

# ZIP magic bytes (PK signature)
_ZIP_MAGIC = b"PK\x03\x04"

# Checkpoint filename (must match downloader.py)
_CHECKPOINT_FILENAME = "completed_downloads.json"


def unzip_downloads(
    files: list[Path],
    output_dir: Path,
    keep_zip: bool = True,
    checkpoint_dir: Path | None = None,
) -> list[Path]:
    """
    Inspect each downloaded file; extract any that are ZIP archives.

    Args:
        files:          List of downloaded file Paths (may be a mix of real
                        GeoTIFFs and ZIP archives named as .tif).
        output_dir:     Directory to write extracted files into.
        keep_zip:       If True, rename the original archive to .zip after
                        extraction. If False, delete it.
        checkpoint_dir: If provided, the checkpoint JSON is updated so that
                        future runs recognise extracted files as completed.

    Returns:
        List of Paths ready for downstream processing (band extraction, etc.).
        ZIP inputs are replaced by their extracted .tif path(s); non-ZIP
        inputs are returned unchanged.
    """
    checkpoint, ckpt_file = _load_checkpoint(checkpoint_dir)

    result: list[Path] = []
    zip_count = 0

    for src in files:
        if not _is_zip(src):
            result.append(src)
            continue

        zip_count += 1
        extracted = _extract_zip(src, output_dir, keep_zip)
        result.extend(extracted)

        # Update checkpoint: point the entity key at the extracted TIF
        if checkpoint is not None and extracted:
            tif_paths = [p for p in extracted if p.suffix.lower() == ".tif"]
            if tif_paths:
                # Find which checkpoint entry pointed at this source file
                src_str = str(src)
                for eid, ckpt_path in list(checkpoint.items()):
                    if Path(ckpt_path).name == src.name or ckpt_path == src_str:
                        checkpoint[eid] = str(tif_paths[0])
                        break

    if zip_count:
        log.info(
            "Unzipped %d archive(s); %d file(s) ready for processing.",
            zip_count,
            len(result),
        )
        if checkpoint is not None and ckpt_file is not None:
            _save_checkpoint(ckpt_file, checkpoint)

    return result


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_zip(path: Path) -> bool:
    """Return True if the file begins with the ZIP magic bytes."""
    try:
        with open(path, "rb") as f:
            return f.read(4) == _ZIP_MAGIC
    except OSError:
        return False


def _extract_zip(src: Path, output_dir: Path, keep_zip: bool) -> list[Path]:
    """
    Extract all .tif and .xml members from a ZIP archive.

    Args:
        src:        Path to the ZIP file (may have a .tif extension).
        output_dir: Destination directory for extracted files.
        keep_zip:   If True, rename src to .zip; if False, delete it.

    Returns:
        List of Paths to extracted files (all members extracted, regardless
        of extension, so callers can filter as needed).
    """
    extracted: list[Path] = []

    # Rename the source to .zip before extraction. On case-insensitive
    # filesystems (macOS HFS+), the archive name and the member name it
    # contains can be identical under case-folding (e.g. M_xxx.tif vs
    # m_xxx.tif). Renaming first prevents opening the destination for
    # writing from truncating the still-open source archive.
    zip_src = src.with_suffix(".zip")
    src.rename(zip_src)

    try:
        with zipfile.ZipFile(zip_src, "r") as zf:
            members = zf.namelist()
            log.info(
                "Extracting %s  (%d member(s): %s)",
                src.name,
                len(members),
                ", ".join(members),
            )
            for member in members:
                dest = output_dir / Path(member).name
                with zf.open(member) as member_f, open(dest, "wb") as out_f:
                    out_f.write(member_f.read())
                extracted.append(dest)
                log.debug("  Extracted: %s", dest.name)

    except (zipfile.BadZipFile, EOFError) as exc:
        log.error(
            "Archive %s is corrupt or truncated (%s). "
            "Delete the file and re-run to trigger a fresh download.",
            zip_src.name, exc,
        )
        return []

    # Handle the renamed archive
    if keep_zip:
        log.info("Archive kept: %s", zip_src.name)
    else:
        zip_src.unlink()
        log.info("Archive deleted: %s", zip_src.name)

    return extracted


def _load_checkpoint(checkpoint_dir: Path | None) -> tuple[dict | None, Path | None]:
    """Load checkpoint JSON; return (dict, path) or (None, None) if not available."""
    if checkpoint_dir is None:
        return None, None

    ckpt_file = checkpoint_dir / _CHECKPOINT_FILENAME
    if not ckpt_file.exists():
        return {}, ckpt_file

    try:
        with open(ckpt_file, "r", encoding="utf-8") as f:
            return json.load(f), ckpt_file
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read checkpoint for update (%s) — skipping update.", exc)
        return None, None


def _save_checkpoint(ckpt_file: Path, checkpoint: dict) -> None:
    """Atomically write the checkpoint dict to disk."""
    tmp = ckpt_file.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(checkpoint, f, indent=2)
        tmp.replace(ckpt_file)
    except OSError as exc:
        log.warning("Could not update checkpoint: %s", exc)

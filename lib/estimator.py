"""
lib/estimator.py
================
Pre-download size estimation and user confirmation prompt.

Calculates a best-effort total download size from M2M-reported file sizes,
presents a formatted summary to the user, and asks for confirmation before
any data transfer begins.

M2M sometimes reports filesize=0 for scenes not yet staged. In that case,
we fall back to a per-scene average derived from whatever sizes are known,
and flag the estimate as approximate.
"""

import sys

from lib.logger import get_logger

log = get_logger(__name__)

# Fallback average NAIP GeoTIFF size (bytes) used when M2M reports 0.
# Based on typical 60cm RGBI quarter-quad tiles (~150 MB each).
_FALLBACK_SCENE_SIZE_BYTES = 150 * 1024 * 1024  # 150 MB


def estimate_and_confirm(
    download_urls: list[dict],
    dry_run: bool = False,
) -> bool:
    """
    Display a download summary and prompt the user to confirm.

    Args:
        download_urls: List of URL dicts from M2MClient.get_download_urls().
                       Each dict must have "filesize" and "displayId" keys.
        dry_run:       If True, skip the prompt and return False (no download).

    Returns:
        True  — user confirmed, proceed with download.
        False — user aborted, or dry_run is True.
    """
    scene_count = len(download_urls)

    if scene_count == 0:
        log.warning("No scenes to download.")
        return False

    total_bytes, is_approximate = _calculate_total_size(download_urls)
    size_str = _format_bytes(total_bytes)
    approx_flag = " (approximate — some file sizes not reported by M2M)" if is_approximate else ""

    # Build summary lines for log + terminal
    summary_lines = [
        "",
        "=" * 60,
        "  DOWNLOAD SUMMARY",
        "=" * 60,
        f"  Scenes found     : {scene_count:,}",
        f"  Estimated size   : {size_str}{approx_flag}",
        "=" * 60,
    ]

    if dry_run:
        summary_lines.append("  DRY RUN — no files will be downloaded.")
        summary_lines.append("=" * 60)
        for line in summary_lines:
            log.info(line)
        return False

    for line in summary_lines:
        log.info(line)

    return _prompt_user(scene_count, size_str, approx_flag)


def _calculate_total_size(download_urls: list[dict]) -> tuple[int, bool]:
    """
    Sum reported file sizes. Fall back to average-based estimate when needed.

    Returns:
        (total_bytes, is_approximate)
    """
    known_sizes = [d["filesize"] for d in download_urls if d.get("filesize", 0) > 0]
    unknown_count = len(download_urls) - len(known_sizes)

    known_total = sum(known_sizes)
    is_approximate = unknown_count > 0

    if unknown_count > 0:
        # Use average of known sizes, or the fallback if nothing is known
        avg = (known_total // len(known_sizes)) if known_sizes else _FALLBACK_SCENE_SIZE_BYTES
        estimated_unknown = avg * unknown_count
        log.debug(
            "  %d scene(s) have unknown size; estimated at %s each",
            unknown_count,
            _format_bytes(avg),
        )
        total = known_total + estimated_unknown
    else:
        total = known_total

    return total, is_approximate


def _prompt_user(scene_count: int, size_str: str, approx_flag: str) -> bool:
    """
    Interactively prompt the user to confirm or abort the download.

    Returns True if the user confirms, False if they abort.
    """
    print(
        f"\n  Ready to download {scene_count:,} scene(s) "
        f"(~{size_str}{approx_flag}).\n"
    )
    while True:
        try:
            answer = input("  Proceed with download? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            log.info("Download aborted by user (keyboard interrupt).")
            return False

        if answer in ("y", "yes"):
            log.info("User confirmed download.")
            return True
        elif answer in ("n", "no", ""):
            log.info("Download aborted by user.")
            return False
        else:
            print("  Please enter 'y' to proceed or 'n' to abort.")


def _format_bytes(num_bytes: int) -> str:
    """Return a human-readable byte count string."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} PB"

"""
lib/logger.py
=============
Logging setup for the NAIP Data Pipeline.

Creates a logger that writes to both the terminal (stdout) and a timestamped
log file in the configured log directory. All modules import `get_logger()`
and call it with their own module name so log records identify their source.
"""

import logging
import sys
from datetime import datetime
from pathlib import Path


def setup_logging(log_dir: str, level: str = "INFO") -> None:
    """
    Configure the root logger for the pipeline.

    Call this once at startup (in naip_download.py) before any other module
    emits log records.

    Args:
        log_dir: Directory where the timestamped log file will be written.
                 Created if it does not exist.
        level:   Log level string for both handlers (DEBUG, INFO, WARNING, ERROR).
    """
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    numeric_level = getattr(logging, level.upper(), logging.INFO)

    # Timestamped log file for this run
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = log_path / f"naip_{timestamp}.log"

    # Format: time | level | module | message
    fmt = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt, datefmt=datefmt)

    # File handler — full verbosity to log file
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(numeric_level)
    file_handler.setFormatter(formatter)

    # Stream handler — same level to terminal
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(numeric_level)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)

    root.info("Log file: %s", log_file)


def get_logger(name: str) -> logging.Logger:
    """
    Return a named child logger.

    Args:
        name: Typically __name__ of the calling module.

    Returns:
        A Logger instance. setup_logging() must be called first.
    """
    return logging.getLogger(name)

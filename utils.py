"""Shared utility helpers."""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import sys
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator, Optional

LOGGER_NAME = "egocentric_uploader"


def setup_logging(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Configure the application logger to write to file and stderr.

    Two files are produced: ``upload.log`` for everything, ``errors.log`` for
    warnings and above. The console handler is set to ``INFO`` by default and
    mirrors the upload log so the user sees the same lines.
    """
    log_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    # Reset handlers in case setup_logging is called more than once in a test
    # harness or interactive session.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    upload_handler = logging.FileHandler(log_dir / "upload.log", encoding="utf-8")
    upload_handler.setLevel(logging.DEBUG)
    upload_handler.setFormatter(fmt)
    logger.addHandler(upload_handler)

    error_handler = logging.FileHandler(log_dir / "errors.log", encoding="utf-8")
    error_handler.setLevel(logging.WARNING)
    error_handler.setFormatter(fmt)
    logger.addHandler(error_handler)

    console = logging.StreamHandler(stream=sys.stderr)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logger.addHandler(console)

    return logger


def get_logger() -> logging.Logger:
    """Return the module-level logger, initialising with sane defaults."""
    logger = logging.getLogger(LOGGER_NAME)
    if not logger.handlers:
        return setup_logging(Path("logs"))
    return logger


def now_iso() -> str:
    """Return the current UTC time in ISO 8601 with a ``Z`` suffix."""
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def now_local() -> str:
    """Return the current local time in ISO 8601 (no timezone)."""
    return datetime.now().replace(microsecond=0).isoformat()


def format_bytes(n: int) -> str:
    """Render a byte count as a human-readable string (e.g. ``1.23 GiB``)."""
    if n < 0:
        return "?"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    value = float(n)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} PiB"


def format_seconds(s: float) -> str:
    """Render a duration in seconds as ``H:MM:SS`` or ``M:SS``."""
    if s is None or s < 0 or s != s:  # NaN guard
        return "?"
    total = int(s)
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def safe_dirname(name: str) -> str:
    """Sanitise a folder name to be safe across filesystems and Azure.

    Strips control characters, normalises Unicode, replaces path separators.
    """
    cleaned = unicodedata.normalize("NFKC", name)
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", cleaned)
    cleaned = cleaned.strip().rstrip(".")
    if not cleaned:
        return "_"
    return cleaned


@contextmanager
def cd(path: Path) -> Iterator[None]:
    """Temporarily ``chdir`` into ``path`` for the duration of the block.

    Used so that AzCopy relative paths resolve against the dataset root.
    """
    prev = Path.cwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(prev)


def which(executable: str) -> Optional[Path]:
    """Cross-platform ``which`` replacement that returns a ``Path``."""
    return shutil.which(executable)


def ensure_executable(path: Path) -> None:
    """Best-effort ``chmod +x`` so AzCopy can be run on macOS/Linux."""
    try:
        mode = path.stat().st_mode
        path.chmod(mode | 0o111)
    except OSError:
        pass


def is_hidden(path: Path) -> bool:
    """Return True if a path or any of its parents is hidden (starts with ``.``)."""
    return any(part.startswith(".") and part not in (".", "..") for part in path.parts)


def iter_with_progress(items: Iterable, label: str) -> Iterator:
    """Tee through an iterable, periodically logging progress.

    Yields each item unchanged. Used by the scanner to log scan progress
    without forcing the caller to use tqdm directly.
    """
    last = time.monotonic()
    count = 0
    for i, item in enumerate(items, start=1):
        count = i
        yield item
        if i % 500 == 0:
            now = time.monotonic()
            elapsed = max(now - last, 1e-6)
            get_logger().info(
                "%s progress: %d items in %.1fs (%.0f items/s)",
                label, i, elapsed, i / elapsed,
            )
            last = now
    if count:
        get_logger().info("%s complete: %d items", label, count)


class InterruptHandler:
    """Convert SIGINT/SIGTERM into a Python exception so we can shut down.

    Installs a handler the first time it is entered and restores the previous
    handler on exit. Use ``raise_if_triggered()`` to throw a ``KeyboardInterrupt``
    when the flag is set, otherwise continue normally.
    """

    def __init__(self) -> None:
        self._triggered = False
        self._previous: Optional[signal._HANDLER] = None

    def _handler(self, signum, frame) -> None:  # noqa: ANN001
        self._triggered = True
        # Print a single notice; the caller will detect the flag.
        sys.stderr.write("\n[interrupt] Graceful shutdown requested...\n")
        sys.stderr.flush()

    def __enter__(self) -> "InterruptHandler":
        self._previous = signal.signal(signal.SIGINT, self._handler)
        try:
            signal.signal(signal.SIGTERM, self._handler)
        except (ValueError, OSError):
            # SIGTERM may not be installable on some platforms (e.g. threads).
            pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._previous is not None:
            signal.signal(signal.SIGINT, self._previous)

    def raise_if_triggered(self) -> None:
        """Raise ``KeyboardInterrupt`` if the user pressed Ctrl+C."""
        if self._triggered:
            raise KeyboardInterrupt("User requested shutdown.")

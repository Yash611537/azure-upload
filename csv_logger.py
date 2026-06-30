"""CSV writers for the upload and rename reports.

The CSVs are append-only. The writers are thread-safe: multiple AzCopy
subprocesses may complete in parallel, and the orchestrator serialises the
resulting record writes through a lock. The CSVs themselves are flushed and
fsync'd after every record so a hard kill mid-run does not lose data.
"""

from __future__ import annotations

import csv
import os
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from models import RenameRecord, UploadRecord
from utils import get_logger

LOG = get_logger()

UPLOAD_COLUMNS: list[str] = [
    "Timestamp",
    "Top Folder",
    "Company",
    "Card Folder",
    "Card Serial",
    "Clip Number",
    "Original MP4",
    "Original AAC",
    "Original TXT",
    "Renamed Base Name",
    "MP4 Path",
    "AAC Path",
    "TXT Path",
    "Azure Blob Path",
    "File Count",
    "Total Size (Bytes)",
    "Total Size (GB)",
    "Upload Status",
    "Upload Timestamp",
    "Elapsed Seconds",
]

RENAME_COLUMNS: list[str] = [
    "Timestamp",
    "Original Filename",
    "New Filename",
    "Original Path",
    "New Path",
]

VIDEO_SPEED_COLUMNS: list[str] = [
    "Timestamp",
    "Person Folder",
    "Card Name",
    "Filename",
    "Extension",
    "Size (Bytes)",
    "Size (MB)",
    "Blob Path",
    "Upload Speed (MB/s)",
    "Card Elapsed (s)",
    "Status",
]


class CSVLogger:
    """Append-only writer for the upload and rename CSVs.

    The constructor takes the directory where the CSVs live. The actual file
    paths are fixed (``upload_report.csv`` and ``rename_history.csv``) and
    are created on first write. The writer keeps both files open for the
    lifetime of the process to avoid the cost of re-opening them per record,
    and locks around writes to make the class safe to share between threads.
    """

    def __init__(self, csv_dir: Path) -> None:
        self.csv_dir = Path(csv_dir)
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        self.upload_path = self.csv_dir / "upload_report.csv"
        self.rename_path = self.csv_dir / "rename_history.csv"
        self.speed_path = self.csv_dir / "video_speed_log.csv"

        self._upload_lock = threading.Lock()
        self._rename_lock = threading.Lock()
        self._speed_lock = threading.Lock()

        self._upload_fp: Optional[Any] = None
        self._rename_fp: Optional[Any] = None
        self._speed_fp: Optional[Any] = None
        self._upload_writer: Optional[csv.DictWriter] = None
        self._rename_writer: Optional[csv.DictWriter] = None
        self._speed_writer: Optional[csv.DictWriter] = None

        # Lazily opened; the application can construct a CSVLogger before the
        # filesystem is ready and the files will be created on first write.

    # --- Lifecycle -------------------------------------------------------

    def _ensure_upload(self) -> None:
        if self._upload_fp is not None:
            return
        exists = self.upload_path.exists() and self.upload_path.stat().st_size > 0
        self._upload_fp = open(self.upload_path, "a", newline="", encoding="utf-8")
        self._upload_writer = csv.DictWriter(self._upload_fp, fieldnames=UPLOAD_COLUMNS)
        if not exists:
            self._upload_writer.writeheader()
            self._upload_fp.flush()

    def _ensure_rename(self) -> None:
        if self._rename_fp is not None:
            return
        exists = self.rename_path.exists() and self.rename_path.stat().st_size > 0
        self._rename_fp = open(self.rename_path, "a", newline="", encoding="utf-8")
        self._rename_writer = csv.DictWriter(self._rename_fp, fieldnames=RENAME_COLUMNS)
        if not exists:
            self._rename_writer.writeheader()
            self._rename_fp.flush()

    def _ensure_speed(self) -> None:
        if self._speed_fp is not None:
            return
        exists = self.speed_path.exists() and self.speed_path.stat().st_size > 0
        self._speed_fp = open(self.speed_path, "a", newline="", encoding="utf-8")
        self._speed_writer = csv.DictWriter(self._speed_fp, fieldnames=VIDEO_SPEED_COLUMNS)
        if not exists:
            self._speed_writer.writeheader()
            self._speed_fp.flush()

    def close(self) -> None:
        """Flush and close all files. Safe to call multiple times."""
        with self._upload_lock:
            if self._upload_fp is not None:
                try:
                    self._upload_fp.flush()
                    os.fsync(self._upload_fp.fileno())
                except OSError:
                    pass
                self._upload_fp.close()
                self._upload_fp = None
                self._upload_writer = None
        with self._rename_lock:
            if self._rename_fp is not None:
                try:
                    self._rename_fp.flush()
                    os.fsync(self._rename_fp.fileno())
                except OSError:
                    pass
                self._rename_fp.close()
                self._rename_fp = None
                self._rename_writer = None
        with self._speed_lock:
            if self._speed_fp is not None:
                try:
                    self._speed_fp.flush()
                    os.fsync(self._speed_fp.fileno())
                except OSError:
                    pass
                self._speed_fp.close()
                self._speed_fp = None
                self._speed_writer = None

    # --- Public API ------------------------------------------------------

    def append_upload(self, record: Mapping[str, Any]) -> None:
        """Append a single upload-report row.

        ``record`` is a dict whose keys are a subset of ``UPLOAD_COLUMNS``;
        missing keys are written as empty strings.
        """
        row = {col: "" for col in UPLOAD_COLUMNS}
        row.update({k: v for k, v in record.items() if k in UPLOAD_COLUMNS})
        with self._upload_lock:
            self._ensure_upload()
            assert self._upload_writer is not None
            self._upload_writer.writerow(row)
            self._upload_fp.flush()
            try:
                os.fsync(self._upload_fp.fileno())
            except OSError:
                pass

    def append_upload_record(self, record: UploadRecord) -> None:
        """Append a typed ``UploadRecord``."""
        self.append_upload(record.__dict__)

    def append_rename(self, record: Mapping[str, Any]) -> None:
        """Append a single rename-history row."""
        row = {col: "" for col in RENAME_COLUMNS}
        row.update({k: v for k, v in record.items() if k in RENAME_COLUMNS})
        with self._rename_lock:
            self._ensure_rename()
            assert self._rename_writer is not None
            self._rename_writer.writerow(row)
            self._rename_fp.flush()
            try:
                os.fsync(self._rename_fp.fileno())
            except OSError:
                pass

    def append_rename_record(self, record: RenameRecord) -> None:
        """Append a typed ``RenameRecord``."""
        self.append_rename(record.__dict__)

    def append_video_speed(self, record: Mapping[str, Any]) -> None:
        """Append a per-video upload speed row."""
        row = {col: "" for col in VIDEO_SPEED_COLUMNS}
        row.update({k: v for k, v in record.items() if k in VIDEO_SPEED_COLUMNS})
        with self._speed_lock:
            self._ensure_speed()
            assert self._speed_writer is not None
            self._speed_writer.writerow(row)
            self._speed_fp.flush()
            try:
                os.fsync(self._speed_fp.fileno())
            except OSError:
                pass

    # --- Introspection ---------------------------------------------------

    def count_upload_rows(self) -> int:
        """Return the number of data rows currently in the upload CSV.

        Excludes the header row. Returns 0 if the file does not exist.
        """
        if not self.upload_path.exists():
            return 0
        with self.upload_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            try:
                next(reader)  # header
            except StopIteration:
                return 0
            return sum(1 for _ in reader)

    def count_rename_rows(self) -> int:
        if not self.rename_path.exists():
            return 0
        with self.rename_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            try:
                next(reader)
            except StopIteration:
                return 0
            return sum(1 for _ in reader)

    def __enter__(self) -> "CSVLogger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

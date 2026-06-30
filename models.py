"""Data models for the egocentric uploader.

This module defines the dataclasses used across the application to represent
files, cards, companies, and the overall scan/rename/upload report state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class MediaFile:
    """A single media file (mp4/aac/txt) discovered on disk.

    Attributes:
        path: Absolute path to the file on local disk.
        extension: Lowercase extension including the leading dot (e.g. ``.mp4``).
        size_bytes: File size in bytes at the time of discovery.
    """

    path: Path
    extension: str
    size_bytes: int


@dataclass
class CardFiles:
    """A grouping of media files that share a base name (one clip).

    The DVR/VIDEO folders contain files with identical stem and different
    extensions (mp4, aac, txt). This dataclass groups them so a rename or
    upload operation can act on the whole triple atomically.

    Attributes:
        card_path: Path to the CARD_NNN directory that owns the files.
        base_name: The shared stem of the clip (e.g. ``000000``).
        files: Mapping of extension (e.g. ``.mp4``) to the file on disk.
            Extensions that are missing on disk are simply absent from the dict.
    """

    card_path: Path
    base_name: str
    files: dict[str, MediaFile] = field(default_factory=dict)

    def total_size(self) -> int:
        """Return the total size in bytes of the files that exist."""
        return sum(f.size_bytes for f in self.files.values())

    def has_required(self) -> bool:
        """Return True if at least one media file exists for the clip.

        A "required" clip is considered present if any of the .mp4/.aac/.txt
        files are on disk. Skipping a clip that is missing one of the three is
        a deliberate choice: a card with no video cannot be uploaded anyway,
        and partial clips are recorded in the upload report as skipped.
        """
        return bool(self.files)

    def all_paths(self) -> list[Path]:
        """Return the list of files (any extension) that exist on disk."""
        return [f.path for f in self.files.values()]


@dataclass
class Card:
    """A CARD_NNN directory and the clips it contains.

    Attributes:
        card_path: Absolute path to the CARD directory on disk.
        card_name: Directory name (e.g. ``CARD_001``).
        card_serial: Integer serial derived from the directory name, used for
            the global renaming scheme. ``None`` if the name does not parse.
        clips: Mapping of original base name to the ``CardFiles`` for that clip.
    """

    card_path: Path
    card_name: str
    card_serial: Optional[int]
    clips: dict[str, CardFiles] = field(default_factory=dict)


@dataclass
class Company:
    """A company folder inside Apparel/ (e.g. ``Mytron - 1``).

    Attributes:
        company_path: Absolute path to the company folder.
        company_name: Directory name.
        cards: Mapping of card name to ``Card`` object.
    """

    company_path: Path
    company_name: str
    cards: dict[str, Card] = field(default_factory=dict)


@dataclass
class TopFolder:
    """A top-level date folder (e.g. ``2026-05-10``).

    Attributes:
        folder_path: Absolute path to the top folder.
        folder_name: Directory name.
        companies: Mapping of company name to ``Company`` object.
    """

    folder_path: Path
    folder_name: str
    companies: dict[str, Company] = field(default_factory=dict)


@dataclass
class ScanResult:
    """Aggregate result of a full scan of the dataset.

    Attributes:
        top_folders: All top-level folders that passed the ``apparel`` filter.
        skipped_top_folders: Folders that were skipped because they ended with
            ``apparel`` (case-insensitive).
    """

    top_folders: list[TopFolder] = field(default_factory=list)
    skipped_top_folders: list[Path] = field(default_factory=list)


@dataclass
class UploadRecord:
    """A single row in the upload-report CSV.

    Each card that has at least one renamed file uploaded produces one record.
    The dataclass is kept flat to map cleanly to a pandas DataFrame row.
    """

    timestamp: str
    top_folder: str
    company: str
    card_folder: str
    card_serial: int
    clip_number: int
    original_mp4: str
    original_aac: str
    original_txt: str
    renamed_base_name: str
    mp4_path: str
    aac_path: str
    txt_path: str
    azure_blob_path: str
    file_count: int
    total_size_bytes: int
    total_size_gb: float
    upload_status: str
    upload_timestamp: str
    elapsed_seconds: float


@dataclass
class RenameRecord:
    """A single row in the rename-history CSV.

    One record per file actually renamed on disk.
    """

    timestamp: str
    original_filename: str
    new_filename: str
    original_path: str
    new_path: str


@dataclass
class Checkpoint:
    """Persistent state that lets a crashed run pick up where it left off.

    Attributes:
        cards_completed: Set of ``(top_folder, company, card_name)`` tuples
            whose clips have all been successfully uploaded and recorded.
        next_card_serial: The next serial number to use for renaming. The
            serial only increases; it is never reset between sessions.
        files_renamed: Count of files renamed so far in this dataset.
        files_uploaded: Count of files successfully uploaded so far.
        bytes_uploaded: Total bytes successfully uploaded so far.
        last_updated: ISO-8601 timestamp of the last checkpoint write.
    """

    cards_completed: set[tuple[str, str, str]] = field(default_factory=set)
    next_card_serial: int = 1
    files_renamed: int = 0
    files_uploaded: int = 0
    bytes_uploaded: int = 0
    last_updated: str = field(default_factory=lambda: datetime.utcnow().isoformat())


@dataclass
class UploadProgress:
    """Per-card live progress data shown in the Rich UI.

    This is a mutable container that the UI reads on every refresh.
    """

    current_top_folder: str = ""
    current_company: str = ""
    current_card: str = ""
    current_file: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    files_done: int = 0
    files_total: int = 0
    started_at: Optional[datetime] = None

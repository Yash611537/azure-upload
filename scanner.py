"""Filesystem scanner for the egocentric dataset.

Walks the local root, applies the dataset's filtering rules, and produces a
``ScanResult`` that the rest of the pipeline consumes.

Filtering rules (encoded in ``Scanner``):
  * Top-level folders ending in ``apparel`` (case-insensitive) are skipped.
  * Inside each remaining top folder, exactly one ``Apparel``/``apparel`` folder
    is required to proceed; if it is missing the folder is reported as empty.
  * Inside Apparel, each sub-folder is treated as a company.
  * Inside each company, ``CARD_xxx`` directories hold the clips.
  * Inside each card, ``DVR/VIDEO`` is the location of the .mp4/.aac/.txt files.
  * Anything outside that structure is ignored.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

from config import card_serial_from_name, is_already_renamed
from models import (
    Card,
    CardFiles,
    Company,
    MediaFile,
    ScanResult,
    TopFolder,
)
from utils import get_logger, is_hidden

LOG = get_logger()

# Extensions we care about. We match case-insensitively but normalise to lower
# case for downstream use.
MEDIA_EXTENSIONS: tuple[str, ...] = (".mp4", ".aac", ".txt")


def _is_apparel_dir(name: str) -> bool:
    """Return True if a directory name is the Apparel marker (case-insensitive)."""
    return name.strip().lower() == "apparel"


def _is_card_dir(name: str) -> bool:
    """Return True if a directory name looks like ``CARD_NNN``."""
    return card_serial_from_name(name) is not None


def _safe_size(path: Path) -> int:
    """Return file size, or 0 if the file is unreadable (broken symlink, etc.)."""
    try:
        return path.stat().st_size
    except OSError as exc:
        LOG.warning("Could not stat %s: %s", path, exc)
        return 0


def _build_card_files(card_path: Path) -> list[CardFiles]:
    """Discover clips inside a CARD_NNN directory.

    The expected layout is::

        CARD_NNN/
            DVR/
                VIDEO/
                    000000.mp4
                    000000.aac
                    000000.txt
                    000001.mp4
                    ...

    Clips are grouped by stem. A clip is considered valid if any of the three
    files is present. The function tolerates the case where ``DVR`` or
    ``VIDEO`` is missing: in that case the card is reported as empty.
    """
    video_dir = card_path / "DVR" / "VIDEO"
    if not video_dir.is_dir():
        return []

    clips: dict[str, CardFiles] = {}
    for entry in video_dir.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        ext = entry.suffix.lower()
        if ext not in MEDIA_EXTENSIONS:
            continue
        if is_hidden(entry):
            continue
        stem = entry.stem
        bucket = clips.setdefault(stem, CardFiles(card_path=card_path, base_name=stem))
        bucket.files[ext] = MediaFile(
            path=entry,
            extension=ext,
            size_bytes=_safe_size(entry),
        )
    return list(clips.values())


def _build_card(card_path: Path) -> Card:
    """Build a ``Card`` from its directory, including all discovered clips."""
    card_name = card_path.name
    card = Card(
        card_path=card_path,
        card_name=card_name,
        card_serial=card_serial_from_name(card_name),
        clips={},
    )
    for clip in _build_card_files(card_path):
        card.clips[clip.base_name] = clip
    return card


def _build_company(company_path: Path) -> Company:
    """Build a ``Company`` from its directory, including all cards."""
    company = Company(company_path=company_path, company_name=company_path.name)
    try:
        entries = sorted(company_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        LOG.error("Cannot list %s: %s", company_path, exc)
        return company

    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if not _is_card_dir(entry.name):
            # Other folders inside a company are ignored. We log at debug
            # level to avoid noise on real datasets that may include a
            # README or calibration data.
            LOG.debug("Skipping non-card directory %s", entry)
            continue
        card = _build_card(entry)
        if not card.clips:
            LOG.debug("Card %s has no clips, skipping", entry)
            continue
        company.cards[card.card_name] = card
    return company


def _build_top_folder(top_path: Path) -> Optional[TopFolder]:
    """Build a ``TopFolder`` from a top-level date directory.

    The function looks for a single ``Apparel``/``apparel`` child. If multiple
    are present, all of them are scanned; the typical dataset only has one.
    """
    top = TopFolder(folder_path=top_path, folder_name=top_path.name)
    try:
        entries = sorted(top_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        LOG.error("Cannot list %s: %s", top_path, exc)
        return None

    apparel_dirs: list[Path] = []
    for entry in entries:
        if entry.is_dir() and not entry.name.startswith(".") and _is_apparel_dir(entry.name):
            apparel_dirs.append(entry)

    if not apparel_dirs:
        LOG.warning("No Apparel/ directory found in %s, skipping", top_path)
        return None

    for apparel_dir in apparel_dirs:
        try:
            company_entries = sorted(
                (p for p in apparel_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=lambda p: p.name.lower(),
            )
        except OSError as exc:
            LOG.error("Cannot list %s: %s", apparel_dir, exc)
            continue
        for company_path in company_entries:
            company = _build_company(company_path)
            if not company.cards:
                LOG.debug("Company %s has no cards, skipping", company_path)
                continue
            # Multiple Apparel roots may legitimately contain companies with
            # the same name; key by the Apparel folder + company to keep
            # them distinct.
            key = f"{apparel_dir.name}/{company.company_name}"
            top.companies[key] = company

    if not top.companies:
        LOG.warning("No companies found in %s, skipping", top_path)
        return None
    return top


class Scanner:
    """Walks the dataset and produces a ``ScanResult``.

    The scanner is intentionally side-effect free. It only reads the
    filesystem; renaming happens later in ``Renamer`` and uploading later in
    ``Uploader``. This makes it safe to call ``Scanner`` multiple times
    against the same root.
    """

    def __init__(self, local_root: Path) -> None:
        if not local_root.exists():
            raise FileNotFoundError(f"Local root does not exist: {local_root}")
        if not local_root.is_dir():
            raise NotADirectoryError(f"Local root is not a directory: {local_root}")
        self.local_root = local_root.resolve()

    def scan(self) -> ScanResult:
        """Perform a full scan of ``self.local_root``.

        The local root is treated as the date-level folder itself (e.g.
        ``/Volumes/HDD-220/2025-05-10``). The scanner looks for ``Apparel/``
        directly inside it.
        """
        LOG.info("Starting scan of %s", self.local_root)
        result = ScanResult()
        built = _build_top_folder(self.local_root)
        if built is not None:
            result.top_folders.append(built)
        LOG.info(
            "Scan complete: %d top folders, %d companies, %d cards",
            len(result.top_folders),
            sum(len(t.companies) for t in result.top_folders),
            sum(len(c.cards) for t in result.top_folders for c in t.companies.values()),
        )
        return result

    # --- Convenience accessors used by the rest of the pipeline. --------

    @staticmethod
    def count_companies(result: ScanResult) -> int:
        return sum(len(t.companies) for t in result.top_folders)

    @staticmethod
    def count_cards(result: ScanResult) -> int:
        return sum(
            len(company.cards)
            for top in result.top_folders
            for company in top.companies.values()
        )

    @staticmethod
    def count_clips(result: ScanResult) -> int:
        return sum(
            len(card.clips)
            for top in result.top_folders
            for company in top.companies.values()
            for card in company.cards.values()
        )

    @staticmethod
    def count_files(result: ScanResult) -> int:
        return sum(
            sum(len(clip.files) for clip in card.clips.values())
            for top in result.top_folders
            for company in top.companies.values()
            for card in company.cards.values()
        )

    @staticmethod
    def iter_cards(result: ScanResult) -> Iterable[tuple[TopFolder, Company, Card]]:
        """Iterate over every (top, company, card) in the scan result.

        Iteration order is stable: alphabetical by top folder, then company,
        then card name. This is the order the uploader follows.
        """
        for top in sorted(result.top_folders, key=lambda t: t.folder_name.lower()):
            for company in sorted(top.companies.values(), key=lambda c: c.company_name.lower()):
                for card in sorted(
                    company.cards.values(),
                    key=lambda c: (c.card_serial if c.card_serial is not None else 1_000_000_000, c.card_name.lower()),
                ):
                    yield top, company, card

    @staticmethod
    def is_card_renamed(card: Card) -> bool:
        """Return True if every clip in the card already follows the new scheme.

        This is the signal the uploader uses to skip cards that have already
        been processed in a previous run.
        """
        if not card.clips:
            return False
        for clip in card.clips.values():
            if not is_already_renamed(clip.base_name):
                return False
        return True

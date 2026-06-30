"""In-place local renamer.

The renamer walks the scan result and renames every media file (mp4/aac/txt)
to ``mytronlabs-NNNNNN-NNN.ext`` where ``NNNNNN`` is the global card serial
and ``NNN`` is the clip number within the card.

Important behaviours:

  * Renames happen on disk; no copies are made.
  * The card serial is global across the entire dataset and never resets,
    even across restarts. The next serial is loaded from the checkpoint and
    persisted on every successful rename.
  * Clips are numbered in the order they appear in the card's DVR/VIDEO folder
    (sorted alphabetically), starting at 1.
  * Each rename is logged to the rename history CSV.
  * The function is idempotent: re-running it on an already-renamed card is a
    no-op (and is detected via ``is_already_renamed``).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional

from config import is_already_renamed
from csv_logger import CSVLogger
from models import Card, CardFiles, ScanResult
from utils import format_bytes, get_logger, now_local

LOG = get_logger()

# The name stem produced for a given (card_serial, clip_number).
def _renamed_stem(card_serial: int, clip_number: int) -> str:
    return f"mytronlabs-{card_serial:06d}-{clip_number:03d}"


class Renamer:
    """Renames media files in place to the project naming scheme.

    The renamer is single-threaded by design: filesystem renames are
    effectively free and serialising them keeps the rename history CSV in a
    deterministic order that matches the upload order.
    """

    def __init__(
        self,
        rename_csv: CSVLogger,
        next_card_serial: int = 1,
        dry_run: bool = False,
    ) -> None:
        self._rename_csv = rename_csv
        self._next_card_serial = max(1, int(next_card_serial))
        self._dry_run = dry_run
        self._lock = threading.Lock()
        self._files_renamed = 0
        self._bytes_renamed = 0

    # --- Accessors -------------------------------------------------------

    @property
    def next_card_serial(self) -> int:
        return self._next_card_serial

    @property
    def files_renamed(self) -> int:
        return self._files_renamed

    @property
    def bytes_renamed(self) -> int:
        return self._bytes_renamed

    # --- Core ------------------------------------------------------------

    def rename_card(self, card: Card, start_serial: Optional[int] = None) -> int:
        """Rename every clip in ``card`` in place.

        Args:
            card: The card to process. Mutated in place: the ``CardFiles`` dict
                is updated so the ``base_name`` reflects the new stem.
            start_serial: Override for the global card serial. If ``None`` the
                renamer's internal counter is used and advanced by one.

        Returns:
            The card serial assigned to this card. If the card was already
            renamed, its existing serial is returned and the internal counter
            is left untouched.
        """
        if not card.clips:
            return 0

        # Detect the already-renamed case. If every clip in the card already
        # uses the new scheme we infer the serial from any one of them and
        # don't bump the counter.
        existing_serial = self._detect_existing_serial(card)
        if existing_serial is not None:
            LOG.debug(
                "Card %s already renamed with serial %06d, leaving as-is",
                card.card_name,
                existing_serial,
            )
            return existing_serial

        with self._lock:
            card_serial = start_serial if start_serial is not None else self._next_card_serial

        # Number clips in deterministic alphabetical order.
        sorted_stems = sorted(card.clips.keys(), key=lambda s: s.lower())
        renamed_buckets: dict[str, CardFiles] = {}

        for clip_index, original_stem in enumerate(sorted_stems, start=1):
            clip = card.clips[original_stem]
            new_stem = _renamed_stem(card_serial, clip_index)
            renamed_buckets[new_stem] = self._rename_clip(clip, new_stem)
            # If a clip with that new name already existed in the dict (very
            # unlikely, but possible after partial failures), replace it.

        # Replace the clips dict atomically.
        card.clips.clear()
        card.clips.update(renamed_buckets)

        with self._lock:
            if start_serial is None:
                # Only advance when we used the internal counter. This means a
                # restart that re-runs an already-allocated card doesn't burn
                # an extra serial.
                self._next_card_serial = max(self._next_card_serial, card_serial + 1)
        return card_serial

    def rename_scan_result(self, result: ScanResult) -> None:
        """Rename every card in a scan result in iteration order."""
        from scanner import Scanner  # local import to avoid a cycle

        total_cards = Scanner.count_cards(result)
        LOG.info("Beginning rename pass over %d cards", total_cards)
        for top, company, card in Scanner.iter_cards(result):
            serial = self.rename_card(card)
            LOG.info(
                "Renamed card %s/%s/%s as %06d (cumulative %d files renamed)",
                top.folder_name,
                company.company_name,
                card.card_name,
                serial,
                self._files_renamed,
            )
        LOG.info(
            "Rename pass complete: %d files renamed, %s moved",
            self._files_renamed,
            format_bytes(self._bytes_renamed),
        )

    # --- Internals -------------------------------------------------------

    @staticmethod
    def _detect_existing_serial(card: Card) -> Optional[int]:
        """If every clip in ``card`` already follows the rename scheme, return
        the shared card serial. Otherwise return ``None``.
        """
        if not card.clips:
            return None
        serials: set[int] = set()
        for clip in card.clips.values():
            if not is_already_renamed(clip.base_name):
                return None
            # Parse "mytronlabs-NNNNNN-NNN"
            try:
                serial = int(clip.base_name.split("-")[1])
            except (IndexError, ValueError):
                return None
            serials.add(serial)
        if len(serials) == 1:
            return next(iter(serials))
        # Mixed serials in a single card is a data error; treat as not
        # renamed so the operator can decide what to do.
        LOG.warning(
            "Card %s has mixed serials %s; treating as not renamed",
            card.card_name,
            sorted(serials),
        )
        return None

    def _rename_clip(self, clip: CardFiles, new_stem: str) -> CardFiles:
        """Rename every file in ``clip`` so its stem becomes ``new_stem``.

        Returns a new ``CardFiles`` with the renamed paths. The original
        ``CardFiles`` object is not modified, which keeps the call site clean.
        """
        new_files: dict[str, object] = {}
        for ext, media in clip.files.items():
            new_path = media.path.with_name(f"{new_stem}{ext}")
            if new_path == media.path:
                # Already at the target name (possible if this clip was
                # processed in a previous run but the rest of the card was
                # not); leave it alone.
                new_files[ext] = media
                continue
            if new_path.exists():
                # A target file already exists from a previous partial run.
                # Overwriting would risk destroying data; instead we skip and
                # log loudly.
                LOG.error(
                    "Cannot rename %s -> %s: target already exists",
                    media.path,
                    new_path,
                )
                raise FileExistsError(
                    f"Refusing to overwrite existing file: {new_path}"
                )

            if self._dry_run:
                LOG.info("[dry-run] would rename %s -> %s", media.path, new_path)
            else:
                try:
                    media.path.rename(new_path)
                except OSError as exc:
                    LOG.exception(
                        "Failed to rename %s -> %s: %s", media.path, new_path, exc
                    )
                    raise
                LOG.debug("Renamed %s -> %s", media.path, new_path)
                self._record_rename(media.path, new_path)
                with self._lock:
                    self._files_renamed += 1
                    self._bytes_renamed += media.size_bytes
            new_files[ext] = type(media)(
                path=new_path,
                extension=media.extension,
                size_bytes=media.size_bytes,
            )
        # Build a new CardFiles preserving type/structure.
        from models import MediaFile  # local import to avoid a cycle at import time
        rebuilt = CardFiles(card_path=clip.card_path, base_name=new_stem)
        for ext, m in new_files.items():  # type: ignore[assignment]
            rebuilt.files[ext] = m  # type: ignore[assignment]
        return rebuilt

    def _record_rename(self, original: Path, new: Path) -> None:
        """Append a row to the rename history CSV."""
        self._rename_csv.append_rename(
            {
                "Timestamp": now_local(),
                "Original Filename": original.name,
                "New Filename": new.name,
                "Original Path": str(original),
                "New Path": str(new),
            }
        )

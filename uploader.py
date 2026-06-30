"""Main orchestration: scan -> rename -> upload.

This module ties the rest of the package together. It owns the checkpoint
state that lets a run be interrupted at any time and resumed from the same
place, and it renders the Rich progress UI.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table
from rich.text import Text

from azure import AzCopyUploader
from config import Config, CHECKPOINT_FLUSH_EVERY
from csv_logger import CSVLogger
from models import Checkpoint, ScanResult, UploadRecord
from person_map import PersonMap
from renamer import Renamer
from scanner import Scanner
from utils import (
    InterruptHandler,
    format_bytes,
    format_seconds,
    get_logger,
    now_iso,
    now_local,
    setup_logging,
)

LOG = get_logger()


# --- Checkpoint persistence ------------------------------------------------


class CheckpointStore:
    """Reads and writes the application checkpoint JSON.

    The on-disk format is a JSON object; the class takes care of atomic
    writes (write to a temp file, then rename) so a crash mid-write does not
    leave a corrupt file behind.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def load(self) -> Checkpoint:
        """Load the checkpoint from disk, returning an empty one if absent."""
        if not self.path.exists():
            return Checkpoint()
        try:
            with self.path.open("r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("Could not read checkpoint %s: %s; starting fresh", self.path, exc)
            return Checkpoint()
        cards = {tuple(k.split("|")) for k in payload.get("cards_completed", [])}
        return Checkpoint(
            cards_completed=cards,
            next_card_serial=int(payload.get("next_card_serial", 1) or 1),
            files_renamed=int(payload.get("files_renamed", 0) or 0),
            files_uploaded=int(payload.get("files_uploaded", 0) or 0),
            bytes_uploaded=int(payload.get("bytes_uploaded", 0) or 0),
            last_updated=payload.get("last_updated", now_iso()),
        )

    def save(self, state: Checkpoint) -> None:
        """Atomically write ``state`` to disk."""
        with self._lock:
            payload = {
                "cards_completed": ["|".join(t) for t in sorted(state.cards_completed)],
                "next_card_serial": state.next_card_serial,
                "files_renamed": state.files_renamed,
                "files_uploaded": state.files_uploaded,
                "bytes_uploaded": state.bytes_uploaded,
                "last_updated": now_iso(),
            }
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, self.path)

    def mark(self, state: Checkpoint, top: str, company: str, card: str) -> None:
        """Add a card to the completed set and persist."""
        state.cards_completed.add((top, company, card))
        self.save(state)


# --- Rich progress UI ------------------------------------------------------


class ProgressUI:
    """Rich-powered live display for the upload pass.

    The UI shows the global progress, the current card being uploaded, the
    current AzCopy file (parsed from log), and a few derived metrics like
    speed and ETA.
    """

    def __init__(self) -> None:
        self.console = Console()
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold]Upload progress[/bold]"),
            BarColumn(bar_width=40),
            TextColumn("{task.completed}/{task.total} cards"),
            TransferSpeedColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            console=self.console,
            transient=False,
        )
        self._task_id = self.progress.add_task("upload", total=0)
        self._info_table = Table.grid(padding=(0, 1))
        self._info_table.add_column(style="cyan", justify="right")
        self._info_table.add_column(style="white")
        self._live: Optional[Live] = None
        self._lock = threading.Lock()

        # Mutable display state, updated by the uploader thread.
        self.current_top = "-"
        self.current_company = "-"
        self.current_card = "-"
        self.current_file = "-"
        self.bytes_done = 0
        self.bytes_total = 0
        self.started_at: Optional[float] = None

    def start(self, total_cards: int, total_bytes: int) -> None:
        """Open the live display."""
        with self._lock:
            self.progress.update(self._task_id, total=total_cards or 1, completed=0)
            self.bytes_total = total_bytes
            self.started_at = time.monotonic()
            self._live = Live(
                self._render(),
                console=self.console,
                refresh_per_second=4,
                transient=False,
            )
            self._live.start()

    def stop(self) -> None:
        """Close the live display."""
        with self._lock:
            if self._live is not None:
                self._live.stop()
                self._live = None

    def update(
        self,
        *,
        current_top: Optional[str] = None,
        current_company: Optional[str] = None,
        current_card: Optional[str] = None,
        current_file: Optional[str] = None,
        bytes_done_delta: int = 0,
        advance_card: bool = False,
    ) -> None:
        """Update the UI from any thread."""
        with self._lock:
            if current_top is not None:
                self.current_top = current_top
            if current_company is not None:
                self.current_company = current_company
            if current_card is not None:
                self.current_card = current_card
            if current_file is not None:
                self.current_file = current_file
            if bytes_done_delta:
                self.bytes_done += bytes_done_delta
            if advance_card:
                self.progress.advance(self._task_id, 1)
            if self._live is not None:
                self._live.update(self._render())

    def _render(self):
        """Build the renderable shown in the live display."""
        elapsed = time.monotonic() - (self.started_at or time.monotonic())
        bps = self.bytes_done / elapsed if elapsed > 0 else 0.0
        if self.bytes_total:
            remaining_bytes = max(self.bytes_total - self.bytes_done, 0)
            eta_seconds = remaining_bytes / bps if bps > 0 else 0.0
        else:
            eta_seconds = 0.0

        info = Table.grid(padding=(0, 2))
        info.add_column(style="cyan", justify="right")
        info.add_column(style="white")
        info.add_row("Top folder", self.current_top)
        info.add_row("Company", self.current_company)
        info.add_row("Card", self.current_card)
        info.add_row("Current file", self.current_file)
        info.add_row("Uploaded", f"{format_bytes(self.bytes_done)} / {format_bytes(self.bytes_total)}")
        info.add_row("Speed", f"{format_bytes(int(bps))}/s")
        info.add_row("ETA", format_seconds(eta_seconds))
        info.add_row("Elapsed", format_seconds(elapsed))

        return Panel(
            Group(self.progress, info),
            title="[bold]Egocentric Uploader[/bold]",
            border_style="blue",
        )


# --- The uploader ----------------------------------------------------------


class Uploader:
    """Coordinates the full scan -> rename -> upload pipeline."""

    def __init__(self, config: Config, console: Optional[Console] = None) -> None:
        self.config = config
        self.console = console or Console()
        self.csv = CSVLogger(config.csv_dir)
        self.store = CheckpointStore(config.checkpoint_file)
        self.azcopy = None if config.dry_run else AzCopyUploader(config)
        self.person_map = PersonMap(config.checkpoint_file.parent / "person_map.json")
        self.scanner = Scanner(config.local_root)
        self.ui = ProgressUI()
        self.interrupt = InterruptHandler()
        self._state: Optional[Checkpoint] = None
        self._stats_lock = threading.Lock()
        self._stats = {
            "files_uploaded": 0,
            "files_skipped": 0,
            "files_failed": 0,
            "bytes_uploaded": 0,
            "cards_uploaded": 0,
            "cards_skipped": 0,
            "cards_failed": 0,
        }

    # --- Public API ------------------------------------------------------

    def run(self) -> dict:
        """Run the full pipeline and return a summary dict for printing."""
        errors = self.config.validate()
        if errors:
            for e in errors:
                self.console.print(f"[red]Configuration error:[/red] {e}")
            return {"ok": False, "errors": errors}

        with self.interrupt:
            state = self.store.load()
            self._state = state
            self.console.print(
                f"[dim]Resuming with {len(state.cards_completed)} cards already "
                f"complete, next serial {state.next_card_serial:06d}.[/dim]"
            )

            result = self.scanner.scan()
            self.console.print(
                f"[green]Scanned[/green] {len(result.top_folders)} top folders "
                f"({Scanner.count_companies(result)} companies, "
                f"{Scanner.count_cards(result)} cards, "
                f"{Scanner.count_clips(result)} clips)."
            )

            if not result.top_folders:
                self.console.print("[yellow]Nothing to upload; exiting.[/yellow]")
                return {"ok": True, "stats": self._stats, "empty": True}

            self._rename_pass(result, state)
            self.interrupt.raise_if_triggered()
            summary = self._upload_pass(result, state)
            summary["ok"] = True
            return summary

    # --- Internals -------------------------------------------------------

    def _rename_pass(self, result: ScanResult, state: Checkpoint) -> None:
        """Run the rename pass and persist the next serial to the checkpoint."""
        if self.config.dry_run:
            self.console.print("[yellow]Dry run: skipping rename and upload.[/yellow]")
            return
        renamer = Renamer(
            rename_csv=self.csv,
            next_card_serial=state.next_card_serial,
            dry_run=False,
        )
        renamer.rename_scan_result(result)
        state.next_card_serial = renamer.next_card_serial
        state.files_renamed = renamer.files_renamed
        self.store.save(state)
        self.console.print(
            f"[green]Renamed[/green] {renamer.files_renamed} files. "
            f"Next card serial is {state.next_card_serial:06d}."
        )

    def _upload_pass(self, result: ScanResult, state: Checkpoint) -> dict:
        """Run the AzCopy upload pass with a live UI."""
        cards = list(Scanner.iter_cards(result))
        total_cards = len(cards)
        total_bytes = sum(
            clip.total_size()
            for top, company, card in cards
            for clip in card.clips.values()
        )
        for top, company, card in cards:
            card_key = (top.folder_name, company.company_name, card.card_name)
            if card_key in state.cards_completed:
                total_cards -= 1

        if self.config.dry_run:
            from rich.table import Table as RichTable
            self.console.print(
                f"[yellow]Dry run: would upload {total_cards} cards "
                f"({format_bytes(total_bytes)}).[/yellow]\n"
            )
            tbl = RichTable(show_header=True, header_style="bold cyan")
            tbl.add_column("Card", style="white")
            tbl.add_column("Clips", justify="right")
            tbl.add_column("Size", justify="right")
            tbl.add_column("Blob destination", style="dim")
            for top, company, card in cards:
                if (top.folder_name, company.company_name, card.card_name) in state.cards_completed:
                    continue
                key = PersonMap.card_key(top.folder_name, company.company_name, card.card_name)
                person_number = self.person_map.get_or_assign(key)
                prefix = self.config.destination_prefix.strip("/")
                dest = f"{prefix}/person_{person_number:03d}/" if prefix else f"person_{person_number:03d}/"
                clip_count = len(card.clips)
                card_bytes = sum(clip.total_size() for clip in card.clips.values())
                tbl.add_row(
                    card.card_name,
                    str(clip_count),
                    format_bytes(card_bytes),
                    dest,
                )
            self.console.print(tbl)
            return {"stats": self._stats, "dry_run": True}

        started_at = time.monotonic()
        for top, company, card in cards:
            self.interrupt.raise_if_triggered()
            self._upload_one_card(top, company, card, state)
        with self._stats_lock:
            self._stats["elapsed_seconds"] = time.monotonic() - started_at
        return {"stats": self._stats}

    def _upload_one_card(
        self, top, company, card, state: Checkpoint
    ) -> None:
        """Upload a single card, record the result, and update the checkpoint."""
        card_key = (top.folder_name, company.company_name, card.card_name)
        if card_key in state.cards_completed:
            LOG.info("Skipping already-completed card %s/%s/%s", *card_key)
            with self._stats_lock:
                self._stats["cards_skipped"] += 1
            return

        # Assign (or recall) the person number for this card path.
        person_key = PersonMap.card_key(top.folder_name, company.company_name, card.card_name)
        person_number = self.person_map.get_or_assign(person_key)
        person_folder = f"person_{person_number:03d}"

        card_serial = self._card_serial_from_name(card)
        card_bytes = sum(clip.total_size() for clip in card.clips.values())

        upload_started = time.monotonic()
        azure_base = self.azcopy.azure_destination_for_card(person_number)
        result = self.azcopy.upload_card(top, company, card, azure_base)

        elapsed = time.monotonic() - upload_started
        ok = result.success
        if not ok:
            with self._stats_lock:
                self._stats["cards_failed"] += 1
        else:
            with self._stats_lock:
                self._stats["cards_uploaded"] += 1
            self.store.mark(state, *card_key)

        bytes_uploaded = result.bytes_transferred if result.bytes_transferred is not None else card_bytes
        per_ext = {".mp4": 0, ".aac": 0, ".txt": 0}
        for clip in card.clips.values():
            for ext in per_ext:
                if ext in clip.files:
                    per_ext[ext] += 1
        files_uploaded = sum(per_ext.values())
        with self._stats_lock:
            self._stats["files_uploaded"] += files_uploaded
            self._stats["bytes_uploaded"] += bytes_uploaded

        speed_mbps = (bytes_uploaded / elapsed / (1024 * 1024)) if elapsed > 0 else 0.0

        # Record one row per clip in the upload report.
        for clip_number, (clip_name, clip) in enumerate(
            sorted(card.clips.items(), key=lambda kv: kv[0].lower()), start=1
        ):
            mp4 = clip.files.get(".mp4")
            aac = clip.files.get(".aac")
            txt = clip.files.get(".txt")
            record = UploadRecord(
                timestamp=now_local(),
                top_folder=top.folder_name,
                company=company.company_name,
                card_folder=card.card_name,
                card_serial=card_serial,
                clip_number=clip_number,
                original_mp4=str(mp4.path) if mp4 else "",
                original_aac=str(aac.path) if aac else "",
                original_txt=str(txt.path) if txt else "",
                renamed_base_name=clip.base_name,
                mp4_path=str(mp4.path) if mp4 else "",
                aac_path=str(aac.path) if aac else "",
                txt_path=str(txt.path) if txt else "",
                azure_blob_path=f"{azure_base}{clip.base_name}.mp4",
                file_count=len(clip.files),
                total_size_bytes=clip.total_size(),
                total_size_gb=round(clip.total_size() / (1024 ** 3), 6),
                upload_status="OK" if ok else "FAILED",
                upload_timestamp=now_iso() if ok else "",
                elapsed_seconds=round(elapsed, 3),
            )
            self.csv.append_upload_record(record)

            # Log per-file speed for every individual file in the clip.
            for ext, media in clip.files.items():
                self.csv.append_video_speed({
                    "Timestamp": now_local(),
                    "Person Folder": person_folder,
                    "Card Name": card.card_name,
                    "Filename": media.path.name,
                    "Extension": ext,
                    "Size (Bytes)": media.size_bytes,
                    "Size (MB)": round(media.size_bytes / (1024 * 1024), 3),
                    "Blob Path": f"{azure_base}{media.path.name}",
                    "Upload Speed (MB/s)": round(speed_mbps, 3),
                    "Card Elapsed (s)": round(elapsed, 3),
                    "Status": "OK" if ok else "FAILED",
                })

        # Periodically checkpoint.
        if (self._stats["cards_uploaded"] + self._stats["cards_failed"]) % CHECKPOINT_FLUSH_EVERY == 0:
            state.files_uploaded = self._stats["files_uploaded"]
            state.bytes_uploaded = self._stats["bytes_uploaded"]
            self.store.save(state)

        status_color = "green" if ok else "red"
        self.console.print(
            f"[{status_color}]{'OK' if ok else 'FAIL'}[/{status_color}] "
            f"{card.card_name} → {person_folder} "
            f"({format_bytes(card_bytes)} in {elapsed:.1f}s, "
            f"{speed_mbps:.1f} MB/s)"
        )

    def _tail_azcopy_log(
        self, log_path: Path, stop: threading.Event, card_name: str
    ) -> None:
        """Background thread that surfaces the file AzCopy is currently uploading."""
        last_size = 0
        last_emit = 0.0
        while not stop.wait(0.25):
            try:
                if not log_path.exists():
                    continue
                size = log_path.stat().st_size
                if size <= last_size:
                    continue
                with log_path.open("r", encoding="utf-8", errors="replace") as f:
                    f.seek(last_size)
                    data = f.read()
                last_size = size
                if not data:
                    continue
                now = time.monotonic()
                if now - last_emit < 0.5:
                    continue
                last_emit = now
                # Pick the most recent non-empty "Uploading" or filename line.
                lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
                if not lines:
                    continue
                # Prefer lines that contain 'Uploading' or look like file paths.
                interesting = [
                    ln for ln in lines
                    if "Uploading" in ln or ".mp4" in ln or ".aac" in ln or ".txt" in ln
                ]
                if interesting:
                    self.ui.update(current_file=interesting[-1][:200])
            except OSError:
                continue

    @staticmethod
    def _card_serial_from_name(card) -> int:
        """Best-effort card serial from the folder name; 0 if it cannot be parsed."""
        import re
        match = re.match(r"^CARD[_\-\s]?(\d+)$", card.card_name, re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return 0
        return 0

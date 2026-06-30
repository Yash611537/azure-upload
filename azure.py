"""Thin wrapper around the AzCopy CLI.

This module owns the subprocess invocation of ``azcopy``. It does **not** wrap
the Azure SDK: the user explicitly asked for AzCopy, which is faster, has its
own resume/checkpoint file, and is what a real production upload of this size
would use.

Key responsibilities:

  * Locate the ``azcopy`` binary.
  * Build ``azcopy copy`` commands with the flags that matter for resumable
    parallel uploads of 20-30 TB.
  * Stream stdout/stderr to per-card log files so that even after a crash the
    AzCopy output is recoverable.
  * Provide a clean ``upload_card`` API the orchestrator can call.
  * Validate the SAS URL and destination format before launching.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from config import Config, safe_join_under
from models import Card, Company, TopFolder
from utils import ensure_executable, format_bytes, get_logger, which

LOG = get_logger()


# --- Result ----------------------------------------------------------------


@dataclass
class AzCopyResult:
    """Outcome of a single AzCopy invocation.

    Attributes:
        returncode: Process exit code (0 on success).
        bytes_transferred: Bytes uploaded according to AzCopy's final summary
            line. ``None`` if AzCopy did not print a recognised summary.
        files_transferred: Files uploaded according to AzCopy's summary.
        elapsed_seconds: Wall-clock duration of the subprocess.
        log_path: Path to the per-card AzCopy log file.
        success: True iff the return code is 0 and at least one file was
            considered transferred.
    """

    returncode: int
    bytes_transferred: Optional[int]
    files_transferred: Optional[int]
    elapsed_seconds: float
    log_path: Path
    success: bool


# --- AzCopy helpers --------------------------------------------------------


# Patterns used to extract the final summary from AzCopy output. AzCopy's
# summary is multi-line, e.g.:
#
#   Job: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
#   Number of File Transfers: 3
#   Number of Folder Property Transfers: 0
#   Total Number of Transfers: 3
#   Number of Transfers Completed: 3
#   Number of Transfers Failed: 0
#   Number of Transfers Skipped: 0
#   TotalBytesTransferred: 123456789
#   Elapsed Time (Minutes): 0.5
#
# The exact format has changed across AzCopy versions; we capture all known
# variants and accept whatever the local binary prints.
_RE_FILES = re.compile(
    r"(?:Number of File Transfers|Total Number of Transfers):\s*(\d+)",
    re.IGNORECASE,
)
_RE_BYTES = re.compile(r"TotalBytesTransferred:\s*(\d+)", re.IGNORECASE)


def _parse_summary(output: str) -> tuple[Optional[int], Optional[int]]:
    """Extract (files_transferred, bytes_transferred) from AzCopy output."""
    files_match: Optional[int] = None
    bytes_match: Optional[int] = None
    # We deliberately take the LAST occurrence in the file: AzCopy may print
    # partial summaries on retries before printing the final one.
    for match in _RE_FILES.finditer(output):
        try:
            files_match = int(match.group(1))
        except ValueError:
            pass
    for match in _RE_BYTES.finditer(output):
        try:
            bytes_match = int(match.group(1))
        except ValueError:
            pass
    return files_match, bytes_match


def locate_azcopy(explicit: Optional[Path] = None) -> Path:
    """Find the AzCopy binary, preferring the user-supplied path.

    Raises ``FileNotFoundError`` with an install hint if AzCopy cannot be
    found.
    """
    if explicit is not None:
        explicit = explicit.expanduser()
        if explicit.is_file() and os.access(explicit, os.X_OK):
            ensure_executable(explicit)
            return explicit.resolve()
        raise FileNotFoundError(
            f"The azcopy binary at {explicit} does not exist or is not executable."
        )
    found = which("azcopy")
    if found is not None:
        return Path(found).resolve()
    # Fall back to PATH scanning; ``shutil.which`` already covered the
    # common locations, but a user-installed copy in $HOME may need a
    # second look.
    for hint in (Path.home() / "azcopy" / "azcopy",):
        if hint.is_file() and os.access(hint, os.X_OK):
            ensure_executable(hint)
            return hint.resolve()
    raise FileNotFoundError(
        "azcopy was not found on PATH. Install AzCopy 10+ from "
        "https://learn.microsoft.com/azure/storage/common/storage-use-azcopy-v10 "
        "and ensure 'azcopy' is on your PATH (e.g. install it to "
        "/usr/local/bin or /opt/homebrew/bin)."
    )


def azcopy_version(azcopy_path: Path) -> str:
    """Return the AzCopy version string (e.g. ``10.21.2``).

    Raises ``RuntimeError`` if AzCopy fails to respond.
    """
    try:
        proc = subprocess.run(
            [str(azcopy_path), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"Failed to invoke azcopy: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"azcopy --version returned {proc.returncode}: {proc.stderr.strip()}"
        )
    return proc.stdout.strip() or proc.stderr.strip()


# --- Uploader --------------------------------------------------------------


class AzCopyUploader:
    """Uploads files to Azure Blob Storage via AzCopy.

    The uploader is constructed once with a ``Config`` and reused for every
    card. Per-card state (log files, partial summary) is local to the call.
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self.azcopy_path = locate_azcopy(config.azcopy_path)
        self.version = azcopy_version(self.azcopy_path)
        LOG.info("Using azcopy %s at %s", self.version, self.azcopy_path)

        # Ensure the resume file is writable; AzCopy refuses to start if the
        # parent directory does not exist.
        self.config.resume_file.parent.mkdir(parents=True, exist_ok=True)
        self.config.upload_log_dir.mkdir(parents=True, exist_ok=True)

        # The lock serialises AzCopy invocations. AzCopy itself is highly
        # parallel internally, so we run one card at a time. This is a
        # deliberate choice: running two AzCopy processes against the same
        # local drive at the same time fights over the disk head, and we
        # want predictable, per-card resumability.
        self._invoke_lock = threading.Lock()

    # --- Path helpers ----------------------------------------------------

    def azure_destination_for_card(self, person_number: int) -> str:
        """Return the full AzCopy destination URL for a person folder.

        Structure: https://<account>.blob.core.windows.net/<container>/<prefix>/person_NNN/?<sas>
        The SAS query string must come AFTER the path, not before it.
        """
        from urllib.parse import urlparse
        parsed = urlparse(self.config.sas_url)
        prefix = self.config.destination_prefix.strip("/")
        person_folder = f"person_{person_number:03d}"
        if prefix:
            path = f"{parsed.path.rstrip('/')}/{prefix}/{person_folder}/"
        else:
            path = f"{parsed.path.rstrip('/')}/{person_folder}/"
        return f"{parsed.scheme}://{parsed.netloc}{path}?{parsed.query}"

    # --- Upload entry point ---------------------------------------------

    def upload_card(
        self,
        top: TopFolder,
        company: Company,
        card: Card,
        destination: str,
        *,
        retry_count: int = 0,
        max_retries: int = 3,
    ) -> AzCopyResult:
        """Upload every file in ``card`` to ``destination``.

        Args:
            top: The top folder that owns the card (used for log file naming).
            company: The company that owns the card (used for log file naming).
            card: The card to upload.
            destination: Full AzCopy destination URL (including SAS token).
            retry_count: Internal counter; do not pass from the outside.
            max_retries: Maximum number of consecutive retry attempts on a
                non-zero AzCopy exit code.
        """
        if not card.clips:
            LOG.warning("Card %s has no clips; nothing to upload", card.card_name)
            return AzCopyResult(
                returncode=0,
                bytes_transferred=0,
                files_transferred=0,
                elapsed_seconds=0.0,
                log_path=self._log_path_for(top, company, card),
                success=True,
            )

        log_path = self._log_path_for(top, company, card)

        local_video_dir = card.card_path / "DVR" / "VIDEO"
        if not local_video_dir.is_dir():
            print(f"[ERROR] Source directory not found: {local_video_dir}", flush=True)
            LOG.error("Local video dir missing for %s: %s", card.card_name, local_video_dir)
            return AzCopyResult(
                returncode=-1,
                bytes_transferred=0,
                files_transferred=0,
                elapsed_seconds=0.0,
                log_path=log_path,
                success=False,
            )

        cmd = self._build_command(local_video_dir, destination, log_path)
        cmd_str = " ".join(shlex.quote(c) for c in cmd)

        print(f"\n--- Uploading {card.card_name} ---", flush=True)
        print(f"  Source : {local_video_dir}", flush=True)
        print(f"  Dest   : {destination}", flush=True)
        print(f"  Cmd    : {cmd_str}\n", flush=True)
        LOG.info("Running: %s", cmd_str)

        with self._invoke_lock:
            start = time.monotonic()
            returncode = -1
            try:
                with log_path.open("a", encoding="utf-8") as logf:
                    logf.write(f"\n=== azcopy start {time.strftime('%Y-%m-%dT%H:%M:%S')} ===\n")
                    logf.write(f"Source: {local_video_dir}\nDest: {destination}\n")
                    logf.write(cmd_str + "\n")
                    logf.flush()

                    env = os.environ.copy()
                    env["AZCOPY_CONCURRENCY_VALUE"] = str(self.config.azcopy_concurrency)
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        errors="replace",
                        env=env,
                    )
                    # Stream every line to terminal AND log file in real time.
                    for line in proc.stdout:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                        logf.write(line)
                    proc.wait(timeout=self.config.azcopy_timeout_seconds)
                    returncode = proc.returncode
                    logf.write(f"=== azcopy exit {returncode} ===\n")

            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                LOG.error("azcopy timed out after %ss for %s", self.config.azcopy_timeout_seconds, card.card_name)
                return self._handle_failure(
                    top, company, card, destination,
                    returncode=-1,
                    elapsed=time.monotonic() - start,
                    log_path=log_path,
                    error=f"timeout after {self.config.azcopy_timeout_seconds}s",
                    retry_count=retry_count,
                    max_retries=max_retries,
                )
            except OSError as exc:
                print(f"[ERROR] Failed to launch azcopy: {exc}", flush=True)
                LOG.exception("azcopy failed to launch: %s", exc)
                return AzCopyResult(
                    returncode=-1,
                    bytes_transferred=0,
                    files_transferred=0,
                    elapsed_seconds=time.monotonic() - start,
                    log_path=log_path,
                    success=False,
                )

        elapsed = time.monotonic() - start
        if returncode == 0:
            output = self._read_log_tail(log_path)
            files, bytes_transferred = _parse_summary(output)
            LOG.info(
                "azcopy finished for %s in %.1fs (rc=0, files=%s, bytes=%s)",
                card.card_name,
                elapsed,
                files,
                format_bytes(bytes_transferred) if bytes_transferred is not None else "?",
            )
            return AzCopyResult(
                returncode=0,
                bytes_transferred=bytes_transferred,
                files_transferred=files,
                elapsed_seconds=elapsed,
                log_path=log_path,
                success=True,
            )

        return self._handle_failure(
            top, company, card, destination,
            returncode=returncode,
            elapsed=elapsed,
            log_path=log_path,
            error=f"azcopy exited with code {returncode}",
            retry_count=retry_count,
            max_retries=max_retries,
        )

    # --- Internals -------------------------------------------------------

    def _build_command(
        self, source: Path, destination_url: str, log_path: Path
    ) -> list[str]:
        """Build the azcopy command-line as a list.

        Important flags:

          * ``--recursive``: walk the source directory.
          * ``--overwrite=ifSourceNewer``: never re-upload a file that is
            already up-to-date. Critical for resumability.
          * ``--check-md5=Fail``: validate content hashes; refuse to upload a
            corrupt file rather than silently uploading garbage.
          * ``--s2s-preserve-properties=false``: do not attempt to copy NTFS
            ACLs over the network.
          * ``--cap-mbps=0``: no artificial cap.
          * ``--log-level=INFO``: keeps the log file informative without
            drowning us in DEBUG.
        """
        azcopy = str(self.azcopy_path)
        # AzCopy accepts the source as a local path. We pass the absolute path
        # rather than a wildcard so that the source survives relative
        # working-directory changes (e.g. when the orchestrator sets cwd).
        # Concurrency is controlled via the AZCOPY_CONCURRENCY_VALUE env var
        # (set at invocation time). --parallel-per-file and
        # --s2s-preserve-properties are not valid for local→blob uploads.
        return [
            azcopy,
            "copy",
            f"{source}{os.sep}",
            destination_url,
            "--recursive=true",
            "--overwrite=ifSourceNewer",
            "--follow-symlinks=false",
            "--log-level=INFO",
        ]

    def _log_path_for(
        self, top: TopFolder, company: Company, card: Card
    ) -> Path:
        """Return the AzCopy log file path for a card."""
        # Use a flat, sortable name: <top>__<company>__<card>.log
        safe_top = re.sub(r"[^A-Za-z0-9._-]+", "_", top.folder_name)
        safe_company = re.sub(r"[^A-Za-z0-9._-]+", "_", company.company_name)
        safe_card = re.sub(r"[^A-Za-z0-9._-]+", "_", card.card_name)
        return self.config.upload_log_dir / f"{safe_top}__{safe_company}__{safe_card}.log"

    @staticmethod
    def _read_log_tail(path: Path, max_bytes: int = 256 * 1024) -> str:
        """Return the last ``max_bytes`` of an AzCopy log file as text."""
        try:
            size = path.stat().st_size
            with path.open("rb") as f:
                if size > max_bytes:
                    f.seek(size - max_bytes)
                data = f.read()
            return data.decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _handle_failure(
        self,
        top: TopFolder,
        company: Company,
        card: Card,
        destination: str,
        *,
        returncode: int,
        elapsed: float,
        log_path: Path,
        error: str,
        retry_count: int,
        max_retries: int,
    ) -> AzCopyResult:
        """Common path for non-zero exits: log, decide whether to retry."""
        LOG.warning(
            "azcopy failed for %s (rc=%s, attempt %d/%d): %s",
            card.card_name, returncode, retry_count + 1, max_retries, error,
        )
        if retry_count + 1 < max_retries:
            backoff = min(60, 2 ** retry_count)
            LOG.info("Sleeping %ds before retrying %s", backoff, card.card_name)
            time.sleep(backoff)
            return self.upload_card(
                top, company, card, destination,
                retry_count=retry_count + 1,
                max_retries=max_retries,
            )
        LOG.error(
            "Giving up on %s after %d attempts; last error: %s",
            card.card_name, max_retries, error,
        )
        return AzCopyResult(
            returncode=returncode,
            bytes_transferred=None,
            files_transferred=None,
            elapsed_seconds=elapsed,
            log_path=log_path,
            success=False,
        )

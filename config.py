"""Runtime configuration container.

All user-provided inputs and derived paths live here. The ``Config`` object is
the single source of truth for everything the rest of the application needs.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qs


# A reasonable upper bound on a single AzCopy run; AzCopy itself can run
# arbitrarily long but we keep this in the process layer for housekeeping.
DEFAULT_AZCOPY_TIMEOUT_SECONDS: int = 60 * 60 * 12  # 12 hours

# Default number of parallel transfers AzCopy opens. 32 is a sane starting
# point for a 20-30 TB dataset on a single workstation with a fast uplink.
DEFAULT_AZCOPY_CONCURRENCY: int = 32

# Cap on rename history kept in memory between checkpoint writes.
CHECKPOINT_FLUSH_EVERY: int = 25


@dataclass
class Config:
    """Runtime configuration for one upload session.

    Attributes:
        local_root: Absolute path to the HDD root.
        sas_url: Full Azure Blob SAS URL including query string.
        destination_prefix: Prefix inside the container, e.g.
            ``Northstar/Dixon``. May be empty.
        azcopy_path: Absolute path to the ``azcopy`` binary; ``None`` means
            "search PATH".
        azcopy_concurrency: Number of parallel transfers AzCopy should run.
        azcopy_timeout_seconds: Per-card AzCopy subprocess timeout.
        resume_file: Path to the AzCopy ``--resume`` file used to survive
            transient failures at the AzCopy layer.
        checkpoint_file: Path to the application-level checkpoint JSON.
        upload_log_dir: Directory where per-card AzCopy log files are stored.
        log_dir: Directory where the rotating application log files live.
        csv_dir: Directory where the report CSVs are stored.
        skip_renamed: If True, the scanner treats already-renamed files as
            already processed and skips the rename step.
        dry_run: If True, no rename or upload is performed; the app only
            prints what it would do. Useful for first-time validation.
    """

    local_root: Path
    sas_url: str
    destination_prefix: str
    azcopy_path: Optional[Path] = None
    azcopy_concurrency: int = DEFAULT_AZCOPY_CONCURRENCY
    azcopy_timeout_seconds: int = DEFAULT_AZCOPY_TIMEOUT_SECONDS
    resume_file: Path = field(default_factory=lambda: Path("checkpoints/azcopy_resume.json"))
    checkpoint_file: Path = field(default_factory=lambda: Path("checkpoints/app_state.json"))
    upload_log_dir: Path = field(default_factory=lambda: Path("upload_logs"))
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    csv_dir: Path = field(default_factory=lambda: Path("csv"))
    skip_renamed: bool = True
    dry_run: bool = False

    # --- Derived ---------------------------------------------------------

    def container_url(self) -> str:
        """Return the SAS URL stripped of any path component.

        AzCopy's ``copy`` syntax takes the container URL (with SAS) as the
        destination. The path after the container name is conveyed by the
        per-file destination.
        """
        parsed = urlparse(self.sas_url)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{parsed.query}"

    def blob_base(self) -> str:
        """Return the container URL with the trailing slash normalised.

        AzCopy interprets the destination as a directory if it ends with a
        slash, which is what we want for per-card uploads.
        """
        url = self.container_url()
        return url if url.endswith("/") else url + "/"

    def validate(self) -> list[str]:
        """Validate the configuration. Returns a list of human-readable errors.

        The list is empty when the configuration is valid.
        """
        errors: list[str] = []

        if not self.local_root:
            errors.append("Local root is required.")
        else:
            if not self.local_root.exists():
                errors.append(f"Local root does not exist: {self.local_root}")
            elif not self.local_root.is_dir():
                errors.append(f"Local root is not a directory: {self.local_root}")

        if not self.sas_url:
            errors.append("SAS URL is required.")
        else:
            parsed = urlparse(self.sas_url)
            if parsed.scheme not in ("http", "https"):
                errors.append("SAS URL must use http or https.")
            if "blob.core.windows.net" not in parsed.netloc:
                errors.append(
                    "SAS URL host does not look like Azure Blob Storage "
                    f"(expected blob.core.windows.net, got {parsed.netloc})."
                )
            if not parsed.query:
                errors.append("SAS URL is missing the query-string signature.")
            else:
                qs = parse_qs(parsed.query)
                if "sig" not in qs:
                    errors.append("SAS URL is missing the 'sig' parameter.")
                if "sv" not in qs:
                    errors.append("SAS URL is missing the 'sv' (API version) parameter.")

        if self.destination_prefix:
            # Forward slashes are fine; backslashes are a Windows-ism we
            # don't want to silently accept.
            if "\\" in self.destination_prefix:
                errors.append(
                    "Destination prefix must use forward slashes, not backslashes."
                )
            if self.destination_prefix.startswith("/"):
                errors.append("Destination prefix must not start with a slash.")

        if self.azcopy_concurrency < 1 or self.azcopy_concurrency > 1024:
            errors.append(
                f"AzCopy concurrency must be between 1 and 1024 "
                f"(got {self.azcopy_concurrency})."
            )

        return errors


# Pattern that matches files which already follow the rename scheme. Used to
# detect that a clip is already renamed when the user re-runs the uploader.
_RENAMED_PATTERN = re.compile(r"^mytronlabs-(\d{6})-(\d{3})$", re.IGNORECASE)


def is_already_renamed(stem: str) -> bool:
    """Return True if a filename stem already matches the rename scheme."""
    return bool(_RENAMED_PATTERN.match(stem))


def card_serial_from_name(card_name: str) -> Optional[int]:
    """Extract the integer serial from a ``CARD_NNN`` folder name.

    Returns ``None`` if the name does not match. The folder is allowed to have
    trailing whitespace or a case-insensitive prefix.
    """
    match = re.match(r"^CARD[_\-\s]?(\d+)$", card_name.strip(), re.IGNORECASE)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def safe_join_under(prefix: str, *parts: str) -> str:
    """Join a destination prefix and relative path parts with forward slashes.

    Each part is stripped of leading/trailing slashes. The result never contains
    ``..`` segments — any attempt to escape the prefix is collapsed into a
    safe underscore.
    """
    safe_parts: list[str] = []
    for p in parts:
        cleaned = p.strip().strip("/").replace("\\", "/")
        for seg in cleaned.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                safe_parts.append("__")
            else:
                safe_parts.append(seg)
    body = "/".join(safe_parts)
    if prefix:
        prefix = prefix.strip().strip("/")
        if body:
            return f"{prefix}/{body}"
        return prefix
    return body


def which_azcopy() -> Optional[Path]:
    """Locate the ``azcopy`` executable on the current PATH.

    Returns the absolute path if found, otherwise ``None``.
    """
    path_env = os.environ.get("PATH", "")
    extensions = ("",) if os.name != "nt" else ("", ".exe", ".cmd", ".bat")
    for directory in path_env.split(os.pathsep):
        if not directory:
            continue
        for ext in extensions:
            candidate = Path(directory) / f"azcopy{ext}"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
    # Common macOS install locations.
    for hint in (
        Path("/usr/local/bin/azcopy"),
        Path("/opt/homebrew/bin/azcopy"),
        Path.home() / "azcopy" / "azcopy",
    ):
        if hint.is_file() and os.access(hint, os.X_OK):
            return hint.resolve()
    return None

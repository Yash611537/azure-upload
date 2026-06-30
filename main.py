"""Command-line entry point.

Run with::

    python main.py

The script prompts the user for the three required inputs (local root, SAS
URL, destination prefix), validates them, and starts the uploader. It also
prints the final summary that the user spec calls for.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from config import Config, which_azcopy
from uploader import Uploader
from utils import format_bytes, format_seconds, get_logger, setup_logging

CONSOLE = Console()


# --- Argparse --------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Build the argument parser.

    Most inputs are interactive prompts, but a few operational flags are
    accepted on the command line so the script can be wrapped in CI.
    """
    parser = argparse.ArgumentParser(
        prog="egocentric_uploader",
        description=(
            "Upload an egocentric dataset to Azure Blob Storage via AzCopy. "
            "Files are renamed in place to the mytronlabs-NNNNNN-NNN scheme "
            "before being uploaded."
        ),
    )
    parser.add_argument(
        "--local-root",
        help="Path to the local HDD root containing the date folders.",
    )
    parser.add_argument(
        "--sas-url",
        help="Full Azure Blob SAS URL including query string.",
    )
    parser.add_argument(
        "--destination-prefix",
        default="",
        help="Prefix inside the container, e.g. 'Northstar/Dixon'.",
    )
    parser.add_argument(
        "--azcopy-path",
        help="Explicit path to the azcopy binary.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=Config.azcopy_concurrency if hasattr(Config, "azcopy_concurrency") else 32,
        help="Number of parallel AzCopy transfers.",
    )
    parser.add_argument(
        "--log-dir",
        default="logs",
        help="Where application log files are written.",
    )
    parser.add_argument(
        "--csv-dir",
        default="csv",
        help="Where the report CSVs are written.",
    )
    parser.add_argument(
        "--checkpoint",
        default="checkpoints/app_state.json",
        help="Path to the application checkpoint file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and print the plan without renaming or uploading.",
    )
    return parser.parse_args(argv)


# --- Prompts ---------------------------------------------------------------


def prompt_local_root(initial: Optional[str]) -> Path:
    """Prompt the user for the local HDD root and expand to an absolute path."""
    default = initial or os.environ.get("EGOCENTRIC_LOCAL_ROOT", "")
    while True:
        raw = Prompt.ask(
            "[bold cyan]Local HDD dataset root[/bold cyan]",
            default=default,
        ).strip()
        if not raw:
            CONSOLE.print("[red]A path is required.[/red]")
            continue
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            if Confirm.ask(
                f"[yellow]{path} does not exist. Create it?[/yellow]",
                default=False,
            ):
                path.mkdir(parents=True, exist_ok=True)
            else:
                continue
        if not path.is_dir():
            CONSOLE.print(f"[red]{path} is not a directory.[/red]")
            continue
        return path


def prompt_sas_url(initial: Optional[str]) -> str:
    """Prompt for the SAS URL and validate it looks like an Azure Blob SAS."""
    default = initial or os.environ.get("EGOCENTRIC_SAS_URL", "")
    while True:
        raw = Prompt.ask(
            "[bold cyan]Azure Blob container SAS URL[/bold cyan]",
            default=default,
        ).strip()
        if not raw:
            CONSOLE.print("[red]A SAS URL is required.[/red]")
            continue
        if "blob.core.windows.net" not in raw:
            CONSOLE.print(
                "[red]That doesn't look like an Azure Blob URL "
                "(expected 'blob.core.windows.net' in the host).[/red]"
            )
            continue
        if "?" not in raw or "sig=" not in raw:
            CONSOLE.print("[red]The URL is missing the SAS query string.[/red]")
            continue
        return raw


def prompt_destination_prefix(initial: Optional[str]) -> str:
    """Prompt for the destination prefix inside the container."""
    default = initial or os.environ.get("EGOCENTRIC_DEST_PREFIX", "")
    raw = Prompt.ask(
        "[bold cyan]Destination prefix inside the container[/bold cyan] "
        "(e.g. 'Northstar/Dixon', blank for root)",
        default=default,
    ).strip()
    return raw.strip("/")


def prompt_azcopy_path(initial: Optional[str]) -> Optional[Path]:
    """Prompt for an explicit azcopy path, or 'auto' to use PATH lookup."""
    default = initial or os.environ.get("EGOCENTRIC_AZCOPY_PATH", "auto")
    raw = Prompt.ask(
        "[bold cyan]Path to azcopy[/bold cyan] (or 'auto')",
        default=default,
    ).strip()
    if not raw or raw.lower() in ("auto", "find"):
        return None
    path = Path(raw).expanduser()
    if not path.is_file():
        CONSOLE.print(f"[yellow]{path} does not exist; will keep anyway in case it "
                      f"becomes available later.[/yellow]")
    return path


def prompt_dry_run() -> bool:
    """Ask the user whether to do a dry run."""
    return Confirm.ask(
        "[bold cyan]Run in dry-run mode?[/bold cyan] (no rename, no upload)",
        default=False,
    )


# --- Summary ---------------------------------------------------------------


def print_summary(stats: dict, started: float) -> None:
    """Print the final summary block the spec calls for."""
    elapsed = stats.get("elapsed_seconds", time.monotonic() - started)
    files_uploaded = stats.get("files_uploaded", 0)
    bytes_uploaded = stats.get("bytes_uploaded", 0)
    avg_speed = bytes_uploaded / elapsed if elapsed > 0 else 0.0

    table = Table(title="Upload Summary", show_lines=False)
    table.add_column("Metric", style="cyan", justify="right")
    table.add_column("Value", style="white")
    table.add_row("Folders scanned", str(stats.get("folders_scanned", "?")))
    table.add_row("Companies scanned", str(stats.get("companies_scanned", "?")))
    table.add_row("Card folders scanned", str(stats.get("cards_scanned", "?")))
    table.add_row("Files renamed", str(stats.get("files_renamed", 0)))
    table.add_row("Files uploaded", str(files_uploaded))
    table.add_row("Files skipped", str(stats.get("files_skipped", 0)))
    table.add_row("Upload failures", str(stats.get("cards_failed", 0)))
    table.add_row("Total uploaded bytes", str(bytes_uploaded))
    table.add_row("Total uploaded", format_bytes(bytes_uploaded))
    table.add_row("Average upload speed", f"{format_bytes(int(avg_speed))}/s")
    table.add_row("Elapsed time", format_seconds(elapsed))
    CONSOLE.print(table)


# --- Main ------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    log_dir = Path(args.log_dir)
    setup_logging(log_dir)
    log = get_logger()

    if sys.stdin.isatty():
        local_root = prompt_local_root(args.local_root)
        sas_url = prompt_sas_url(args.sas_url)
        dest_prefix = prompt_destination_prefix(args.destination_prefix)
        azcopy_path = prompt_azcopy_path(args.azcopy_path)
        dry_run = args.dry_run or prompt_dry_run()
    else:
        # Non-interactive: rely on CLI args + env vars.
        if not args.local_root:
            CONSOLE.print(
                "[red]--local-root is required when stdin is not a TTY.[/red]"
            )
            return 2
        if not args.sas_url:
            CONSOLE.print("[red]--sas-url is required when stdin is not a TTY.[/red]")
            return 2
        local_root = Path(args.local_root).expanduser().resolve()
        sas_url = args.sas_url
        dest_prefix = args.destination_prefix.strip("/")
        azcopy_path = Path(args.azcopy_path).expanduser() if args.azcopy_path else None
        dry_run = args.dry_run

    cfg = Config(
        local_root=local_root,
        sas_url=sas_url,
        destination_prefix=dest_prefix,
        azcopy_path=azcopy_path,
        azcopy_concurrency=max(1, int(args.concurrency)),
        log_dir=log_dir,
        csv_dir=Path(args.csv_dir),
        checkpoint_file=Path(args.checkpoint),
        dry_run=dry_run,
    )
    errors = cfg.validate()
    if errors:
        for e in errors:
            CONSOLE.print(f"[red]Configuration error:[/red] {e}")
        return 2

    if not cfg.dry_run:
        if cfg.azcopy_path is None:
            auto = which_azcopy()
            if auto is None:
                CONSOLE.print(
                    "[red]azcopy is not on PATH.[/red] Install AzCopy 10+ from "
                    "https://learn.microsoft.com/azure/storage/common/storage-use-azcopy-v10"
                )
                return 2
            cfg.azcopy_path = auto

    CONSOLE.print(
        Panel.fit(
            f"[bold]Local root:[/bold] {cfg.local_root}\n"
            f"[bold]Destination:[/bold] {cfg.destination_prefix or '(container root)'}\n"
            f"[bold]AzCopy:[/bold] {cfg.azcopy_path}\n"
            f"[bold]Concurrency:[/bold] {cfg.azcopy_concurrency}\n"
            f"[bold]Dry run:[/bold] {cfg.dry_run}",
            title="Egocentric Uploader",
            border_style="green",
        )
    )

    uploader = Uploader(cfg, console=CONSOLE)
    started = time.monotonic()
    try:
        result = uploader.run()
    except KeyboardInterrupt:
        CONSOLE.print(
            "\n[yellow]Interrupted by user. The checkpoint has been saved; "
            "rerun to resume.[/yellow]"
        )
        return 130
    except Exception as exc:  # pragma: no cover - last-resort safety net
        log.exception("Fatal error: %s", exc)
        CONSOLE.print(f"[red]Fatal error:[/red] {exc}")
        return 1

    if not result.get("ok", False):
        for e in result.get("errors", []):
            CONSOLE.print(f"[red]{e}[/red]")
        return 1

    print_summary(result.get("stats", {}), started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Egocentric Uploader

A production-grade Python 3.12 application for renaming and uploading a large
egocentric dataset (20-30 TB) to Azure Blob Storage using **AzCopy**.

The application walks the local drive, renames every media file in place to a
deterministic `mytronlabs-NNNNNN-NNN.ext` scheme, and uploads the files to
Azure Blob Storage in parallel. It is designed to survive crashes, network
outages, and Ctrl+C, picking up exactly where it left off.

---

## Features

- **In-place rename**: every `*.mp4`, `*.aac`, `*.txt` is renamed on disk to
  `mytronlabs-000001-001.mp4` style names. No copies are made.
- **Global card serial**: card numbers increment across the entire dataset
  and never reset, even across runs.
- **AzCopy-based upload**: uses Microsoft's `azcopy` CLI (not the Azure SDK)
  for high-throughput, parallel, resumable uploads.
- **Two-layer resume**:
  - AzCopy's native resume file picks up in-flight transfers.
  - An application-level checkpoint (`checkpoints/app_state.json`) records
    which cards are already done so the rename/upload pass skips them on
    restart.
- **Append-only CSVs**: `upload_report.csv` and `rename_history.csv` are
  written row-by-row and fsync'd, so a hard kill does not lose records.
- **Live Rich UI**: a live-updating progress bar shows the current top
  folder, company, card, file, throughput, and ETA.
- **Interrupt handling**: Ctrl+C and SIGTERM trigger a graceful shutdown
  that flushes the checkpoint before exiting.
- **Validation**: the SAS URL, local root, and azcopy binary are validated
  before any destructive action runs.

---

## Project layout

```
egocentric_uploader/
├── main.py             # CLI entry point
├── uploader.py         # Orchestration: scan -> rename -> upload
├── scanner.py          # Filesystem walker and dataset model
├── renamer.py          # In-place renamer with global serial counter
├── csv_logger.py       # Append-only CSV writers
├── azure.py            # AzCopy subprocess wrapper
├── config.py           # Config dataclass + validation
├── utils.py            # Logging, formatting, signal handling
├── models.py           # Dataclasses for the dataset model
├── requirements.txt
├── README.md
├── logs/               # Application log files
├── upload_logs/        # Per-card AzCopy log files
├── csv/                # upload_report.csv, rename_history.csv
└── checkpoints/        # app_state.json, azcopy_resume.json
```

---

## Prerequisites

1. **Python 3.12 or newer** (`python3 --version` should report 3.12+).
2. **AzCopy 10+**. Install from
   <https://learn.microsoft.com/azure/storage/common/storage-use-azcopy-v10>.
   On macOS with Homebrew: `brew install azcopy`. Verify with `azcopy
   --version`.
3. **An Azure Blob container SAS URL** with at least `Read`, `Write`,
   `List`, and `Create` permissions on the container. Generate one in the
   Azure portal or via the CLI:
   `az storage container generate-sas ...`.

---

## Setup

```bash
cd egocentric_uploader
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## Run

```bash
python main.py
```

The script will interactively ask for:

1. **Local HDD dataset root** — e.g. `/Volumes/My26TBDrive/`.
2. **Azure Blob container SAS URL** — e.g.
   `https://myaccount.blob.core.windows.net/mycontainer?sv=...`.
3. **Destination prefix inside the container** — e.g. `Northstar/Dixon`.

You can also pass everything on the command line (for non-interactive runs
or CI):

```bash
python main.py \
    --local-root /Volumes/My26TBDrive \
    --sas-url "https://myaccount.blob.core.windows.net/mycontainer?sv=..." \
    --destination-prefix "Northstar/Dixon" \
    --concurrency 32
```

Add `--dry-run` to scan and print the plan without renaming or uploading.

---

## Expected dataset structure

```
<root>/
├── 2026-05-10/                        # top folder (date)
│   └── Apparel/                       # exact name; case-insensitive
│       └── Mytron - 1/                # company
│           └── CARD_001/              # card folder
│               └── DVR/
│                   └── VIDEO/
│                       ├── 000000.mp4
│                       ├── 000000.aac
│                       ├── 000000.txt
│                       └── ...
├── 2026-05-11/
│   └── ...
├── 2026-05-05 apparel/                # skipped: top folder ends with 'apparel'
└── 2026-05-06 apparel/                # skipped
```

Top-level folders whose name ends with `apparel` (case-insensitive) are
ignored. Only `*.mp4`, `*.aac`, and `*.txt` files are uploaded; everything
else is left untouched.

---

## Renaming scheme

```
mytronlabs-%06d-%03d.<ext>

mytronlabs-000001-001.mp4   # card 1, clip 1
mytronlabs-000001-001.aac   #     (all 3 extensions share the stem)
mytronlabs-000001-001.txt

mytronlabs-000001-002.mp4   # card 1, clip 2
mytronlabs-000002-001.mp4   # card 2, clip 1
```

The card serial is global: it increments across every CARD folder in the
dataset and is never reset between runs. If you re-run the uploader, files
that already follow this scheme are detected and left as-is.

---

## Reliability and resume

The application survives:

- **Ctrl+C / SIGTERM** — the active AzCopy subprocess is allowed to finish
  its current transfer; the checkpoint is flushed before exit.
- **Network outages** — AzCopy has its own resume file
  (`checkpoints/azcopy_resume.json`) that the CLI maintains across runs.
- **Crashes / power loss** — the application checkpoint records every
  card that has been uploaded. On restart, completed cards are skipped
  immediately and AzCopy picks up where it left off for the in-flight
  card.
- **Per-card failures** — failed AzCopy invocations are retried with
  exponential backoff up to 3 times. A card that exhausts retries is
  recorded in `upload_report.csv` with `Upload Status = FAILED` and the
  run continues with the next card.

---

## Logging

- `logs/upload.log` — every INFO/WARNING/ERROR message.
- `logs/errors.log` — WARNING and above.
- `upload_logs/<top>__<company>__<card>.log` — full AzCopy stdout/stderr
  for each card, including the `azcopy` exit code.
- `csv/upload_report.csv` — one row per clip, append-only.
- `csv/rename_history.csv` — one row per renamed file, append-only.
- `checkpoints/app_state.json` — application checkpoint.
- `checkpoints/azcopy_resume.json` — AzCopy's internal resume state.

---

## Final summary

At the end of a run the application prints:

- Folders scanned
- Companies scanned
- Card folders scanned
- Files renamed
- Files uploaded
- Files skipped
- Upload failures
- Total uploaded bytes
- Total uploaded GB
- Average upload speed
- Elapsed time

---

## Operational tips

- **First run**: use `--dry-run` once to verify the scanner finds the
  expected folders.
- **Pause and resume freely**: Ctrl+C saves the checkpoint. Rerun to
  continue.
- **AzCopy version**: tested with AzCopy 10.20+. Older versions may
  ignore some flags.
- **Disk I/O**: running on a fast NVMe scratch disk is recommended for
  the rename pass. The upload pass is network-bound, so the source disk
  rarely bottlenecks AzCopy.
- **Concurrency**: `--concurrency 32` is a safe default for a 1 Gbit/s
  uplink. Raise it for fatter pipes, lower it for shared connections.

---

## Security notes

- The SAS URL grants full access to the container for its lifetime.
  Treat it as a secret. Do not commit it to version control.
- The application never writes the SAS URL to disk.
- All file names that come from disk are sanitised before being used in
  destination URLs (no `..` escapes, no backslashes).

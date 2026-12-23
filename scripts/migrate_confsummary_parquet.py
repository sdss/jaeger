#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: migrate_confsummary_parquet.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Migrates the ``confSummary`` files in ``sdsscore`` to Parquet files for S3.

Looks for all the summary files (``confSummary``, ``confSummaryF``,
``confSummaryS``, and ``confSummaryFS``) under ``<sdsscore>/apo`` and
``<sdsscore>/lco`` and writes them, with the schema in
`jaeger.target.schemas.CONFSUMMARY_PARQUET_SCHEMA`, to an output directory with
the layout of the S3 bucket used by ``sdss-confsummary-s3``::

    <output>/summary_files/<observatory>/<NNN>XXX/<NNNN>XX/<file name>

If a summary file exists as Parquet, that file is used. Otherwise the Yanny file
is parsed with ``sdss-yanny-to-parquet`` (from https://github.com/sdss/sdss-rs),
which must be in the path or given with ``--yanny-tool``. The input files are not
modified. In both cases the data are converted with
`jaeger.target.tools.confSummary_to_dataframe`, the function that ``jaeger`` uses to
write the Parquet files, which

- adds the ``flavour`` column (taken from the file name) and any other missing
  column, as nulls, and sorts the columns as in the current schema;
- replaces the values that indicate missing data (``-999``, NaN, empty strings,
  etc.) with nulls;
- rounds the mantissa of the computed coordinate columns (see
  `jaeger.target.schemas.CONFSUMMARY_PARQUET_ROUNDED_COLUMNS`).

The files are written with the same schema and data as those from ``jaeger``, but
with an encoding selected for each column and without most of the column statistics,
which makes them about 15% smaller.

Files with columns or header keywords that are not in the current schema are not
migrated, so that no data is lost silently. Migrating a file that has already been
migrated does not change its data. Files with other names (for example,
``confSummaryF-5144_nudge.par``) are ignored.

Use ``--jobs`` to process several files in parallel. An interrupted migration can be
resumed by running the same command again, since existing output files are skipped.

Usage::

    python scripts/migrate_confsummary_parquet.py SDSSCORE_DIR OUTPUT_DIR

"""

from __future__ import annotations

import math
import multiprocessing
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial

from typing import Any

import click
import polars
import pyarrow.parquet


# coordio warns on import if the wok calibrations are not available, but they are
# not needed here. This must run before importing jaeger.
for _message in (
    r"Calibration path or \$WOKCALIB_DIR are not set",
    r"Cannot retrieve the version of the wok calibrations",
):
    warnings.filterwarnings("ignore", message=_message)

from jaeger import log
from jaeger.target.schemas import (
    CONFSUMMARY_HEADER_SCHEMA,
    CONFSUMMARY_PARQUET_COMPRESSION_LEVEL,
    CONFSUMMARY_PARQUET_SCHEMA,
)
from jaeger.target.tools import (
    confSummary_to_dataframe,
)


# Most files miss some columns. They are reported in the final summary instead.
log.addFilter(
    lambda record: not record.getMessage().startswith("Missing confSummary columns")
)


OBSERVATORIES = ("apo", "lco")

FILE_NAME_RE = re.compile(
    r"^confSummary(?P<flavour>F?S?)-(?P<id>[0-9]+)\.(?P<format>parquet|par)$"
)


YANNY_TOOL = "sdss-yanny-to-parquet"

# Keep the names and values as in the Yanny file. confSummary_to_dataframe casts the
# columns and replaces the nulls.
YANNY_TOOL_OPTIONS = (
    "--structure=FIBERMAP",
    "--no-structure-name",
    "--keep-case",
    "--header-as-strings",
)

# Number of files to process in each call to the tool. Limits the size of the
# temporary files and how long it takes to update the progress.
YANNY_TOOL_BATCH = 100

# Encodings that reduce the size of the files, selected by measuring real files. The
# other columns are smaller with the plain encoding. They are all lossless.
COLUMN_ENCODINGS = {
    **dict.fromkeys(
        [
            *("xwok", "ywok", "xFocal", "yFocal", "racat", "deccat", "ra", "dec"),
            *("ra_observed", "dec_observed", "alt_observed", "az_observed"),
            *("pmra", "pmdec", "parallax", "bp_mag", "gaia_g_mag", "rp_mag"),
            "mag.list.element",
        ],
        "BYTE_STREAM_SPLIT",
    ),
    "positionerId": "DELTA_BINARY_PACKED",
    "fiberId": "DELTA_BINARY_PACKED",
    "holeId": "DELTA_BYTE_ARRAY",
}

# Columns with few different values in each file.
DICTIONARY_COLUMNS = [
    *("fiberType", "optical_prov", "cadence", "firstcarton", "program", "category"),
    "too_program",
]

# The statistics are a significant part of the size of these small files. Keep only
# those that are useful to skip files in a query.
STATISTICS_COLUMNS = ["configuration_id", "design_id", "field_id", "MJD", "catalogid"]


@dataclass(frozen=True)
class SummaryFile:
    """A summary file to migrate."""

    path: pathlib.Path
    observatory: str
    flavour: str
    configuration_id: int

    @property
    def is_yanny(self) -> bool:
        """Whether the input is a Yanny file."""

        return self.path.suffix == ".par"

    def get_output_path(self, output_dir: pathlib.Path) -> pathlib.Path:
        """Returns the path of the Parquet file in the S3 bucket layout."""

        return (
            output_dir
            / "summary_files"
            / self.observatory
            / f"{self.configuration_id // 1000:03d}XXX"
            / f"{self.configuration_id // 100:04d}XX"
            / f"confSummary{self.flavour}-{self.configuration_id}.parquet"
        )


@dataclass
class Result:
    """The result of migrating a file."""

    file: SummaryFile
    output_path: pathlib.Path
    missing: list[str] = field(default_factory=list)
    error: str | None = None


def find_files(
    summary_dir: pathlib.Path,
    observatory: str,
) -> tuple[list[SummaryFile], list[pathlib.Path]]:
    """Finds the summary files to migrate, preferring Parquet to Yanny files.

    Returns the files to migrate and the paths that were ignored because their
    names are not those of a summary file.

    """

    files: dict[tuple[str, int], SummaryFile] = {}
    ignored: list[pathlib.Path] = []

    for path in sorted(summary_dir.rglob("confSummary*.par*")):
        match = FILE_NAME_RE.match(path.name)
        if match is None:
            ignored.append(path)
            continue

        key = (match.group("flavour"), int(match.group("id")))
        if key not in files or (files[key].is_yanny and path.suffix == ".parquet"):
            files[key] = SummaryFile(path, observatory, *key)

    return sorted(files.values(), key=lambda file: file.path), ignored


def split_header(data: polars.DataFrame) -> tuple[dict[str, Any], polars.DataFrame]:
    """Splits the data from a file into the header and the ``FIBERMAP`` data."""

    if data.height == 0:
        raise ValueError("the file has no rows")

    header_data = data.select(c for c in data.columns if c in CONFSUMMARY_HEADER_SCHEMA)
    varying = [col.name for col in header_data if col.n_unique() > 1]
    if len(varying) > 0:
        raise ValueError(f"header columns with more than one value: {varying}")

    header = header_data.row(0, named=True)

    return clean_header(header), data.drop(header_data.columns)


def clean_header(header: dict[str, Any]) -> dict[str, Any]:
    """Prepares the header values to be cast to the Parquet schema.

    The values from Yanny files are strings. Some files have integer keywords written
    as floats (e.g., ``cloned_from -999.0``), which cannot be cast directly.

    """

    cleaned = dict(header)

    for key, value in header.items():
        dtype = CONFSUMMARY_HEADER_SCHEMA[key]
        if not dtype.is_numeric() or not isinstance(value, str):
            continue

        number = float(value) if value != "" else math.nan
        if math.isnan(number):
            cleaned[key] = None
        elif dtype.is_integer():
            if not number.is_integer():
                raise ValueError(f"{key} is not an integer: {value!r}")
            cleaned[key] = int(number)

    return cleaned


def migrate_data(
    header: dict[str, Any],
    fibermap: polars.DataFrame,
    file: SummaryFile,
) -> tuple[polars.DataFrame, list[str]]:
    """Converts the data from a summary file to the current schema.

    Returns the migrated data frame and the list of columns that were missing
    from the input and have been added as nulls.

    """

    columns = [*header, *fibermap.columns]
    extra = [col for col in columns if col not in CONFSUMMARY_PARQUET_SCHEMA]
    if len(extra) > 0:
        raise ValueError(f"columns not in the current schema: {extra}")

    # The same checks that sdss-confsummary-s3 does before uploading a file.
    if header.get("configuration_id") != file.configuration_id:
        raise ValueError(
            f"configuration_id is {header.get('configuration_id')!r}, "
            f"expected {file.configuration_id!r}"
        )

    observatory = header.get("observatory")
    if str(observatory).lower() != file.observatory:
        raise ValueError(
            f"observatory is {observatory!r}, expected {file.observatory.upper()!r}"
        )

    if "flavour" in header:
        # jaeger creates the S flavours as links to the normal files. In that case
        # the flavour in the data is that of the target of the link.
        valid = [file.flavour]
        if file.path.is_symlink():
            valid.append(file.flavour.removesuffix("S"))

        if header["flavour"] not in valid:
            raise ValueError(
                f"flavour column {header['flavour']!r} does not match "
                f"the file name {file.flavour!r}"
            )

    missing = [
        col
        for col in CONFSUMMARY_PARQUET_SCHEMA
        if col not in columns and col != "flavour"
    ]

    return confSummary_to_dataframe(header, fibermap, flavour=file.flavour), missing


def write_file(data: polars.DataFrame, path: pathlib.Path):
    """Writes a Parquet file optimised for size.

    As in `jaeger.target.tools.write_confSummary_parquet`, the file is written with a
    temporary name and renamed, so that there are never partially written files.

    """

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")

    try:
        pyarrow.parquet.write_table(
            data.to_arrow(),
            tmp_path,
            compression="zstd",
            compression_level=CONFSUMMARY_PARQUET_COMPRESSION_LEVEL,
            use_dictionary=DICTIONARY_COLUMNS,
            column_encoding=COLUMN_ENCODINGS,
            write_statistics=STATISTICS_COLUMNS,
        )
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def migrate_file(
    file: SummaryFile,
    input_path: pathlib.Path,
    output_dir: pathlib.Path,
    dry_run: bool = False,
) -> Result:
    """Migrates a single file. Errors are returned in the result.

    ``input_path`` is the Parquet file with the data: the summary file itself or, for
    Yanny files, the output of `parse_yanny_files`.

    """

    result = Result(file, file.get_output_path(output_dir))

    try:
        header, fibermap = split_header(polars.read_parquet(input_path))
        migrated, result.missing = migrate_data(header, fibermap, file)
        if not dry_run:
            write_file(migrated, result.output_path)
    except Exception as err:
        result.error = f"{type(err).__name__}: {err}"

    return result


def parse_yanny_files(
    tool: pathlib.Path,
    files: list[SummaryFile],
    parsed_dir: pathlib.Path,
    jobs: int = 1,
) -> tuple[dict[SummaryFile, pathlib.Path], dict[SummaryFile, str]]:
    """Parses Yanny files with ``sdss-yanny-to-parquet``.

    Returns the Parquet files written to ``parsed_dir`` and the errors for the files
    that could not be parsed.

    """

    process = subprocess.run(
        [
            str(tool),
            *YANNY_TOOL_OPTIONS,
            f"--jobs={jobs}",
            f"--output-dir={parsed_dir}",
            "--file-list=-",
        ],
        input="\n".join(str(file.path) for file in files),
        capture_output=True,
        text=True,
        check=False,
    )

    # The exit status is 1 if some files failed. Anything else (e.g., 2 if a version of
    # the tool does not have one of the options) would affect all the files.
    if process.returncode not in (0, 1):
        raise click.ClickException(
            f"{tool} failed with exit status {process.returncode}: "
            f"{process.stderr.strip()}"
        )

    parsed: dict[SummaryFile, pathlib.Path] = {}
    errors: dict[SummaryFile, str] = {}

    for file in files:
        parsed_path = parsed_dir / f"{file.path.stem}.parquet"
        if parsed_path.exists():
            parsed[file] = parsed_path
            continue

        # With several files the tool logs one line with the path for each error.
        lines = [line for line in process.stderr.splitlines() if str(file.path) in line]
        error = lines[-1] if len(lines) > 0 else process.stderr
        error = error.partition(f"{file.path}: ")[2] or error
        errors[file] = f"{tool.name}: {' '.join(error.split())}"

    return parsed, errors


def migrate_files(
    files: list[SummaryFile],
    output_dir: pathlib.Path,
    yanny_tool: pathlib.Path,
    dry_run: bool = False,
    jobs: int = 1,
) -> Iterator[Result]:
    """Migrates a list of files, optionally using several processes."""

    executor: ProcessPoolExecutor | None = None

    if jobs > 1 and len(files) > 1:
        # The data frames are small. Avoid each process starting one thread per CPU.
        os.environ.setdefault("POLARS_MAX_THREADS", "1")

        # Polars is not compatible with forking.
        context = multiprocessing.get_context("spawn")
        executor = ProcessPoolExecutor(jobs, mp_context=context)

    migrate = partial(migrate_file, output_dir=output_dir, dry_run=dry_run)

    try:
        for start in range(0, len(files), YANNY_TOOL_BATCH):
            batch = files[start : start + YANNY_TOOL_BATCH]
            yanny = [file for file in batch if file.is_yanny]
            inputs = {file: file.path for file in batch if not file.is_yanny}

            with tempfile.TemporaryDirectory(prefix="confSummary-") as tmp:
                if len(yanny) > 0:
                    parsed, errors = parse_yanny_files(
                        yanny_tool, yanny, pathlib.Path(tmp), jobs
                    )
                    inputs.update(parsed)
                    for file, error in errors.items():
                        output_path = file.get_output_path(output_dir)
                        yield Result(file, output_path, error=error)

                if executor is None:
                    yield from map(migrate, inputs.keys(), inputs.values())
                else:
                    yield from executor.map(
                        migrate, inputs.keys(), inputs.values(), chunksize=4
                    )
    finally:
        # Do not process the remaining files if the script is interrupted.
        if executor is not None:
            executor.shutdown(cancel_futures=True)


class Progress:
    """Reports the progress of the migration.

    In a terminal the progress is a single line that is updated in place.
    Otherwise (e.g., if the output is redirected to a log) a new line is
    printed every ``LOG_INTERVAL`` seconds.

    """

    TTY_INTERVAL = 0.5
    LOG_INTERVAL = 30.0

    def __init__(self, label: str, total: int):
        self.label = label
        self.total = total
        self.done = 0
        self.failed = 0

        self.is_tty = sys.stdout.isatty()
        self.interval = self.TTY_INTERVAL if self.is_tty else self.LOG_INTERVAL

        self.start_time = self.last_time = time.monotonic()

    def get_status(self) -> str:
        """Returns a line with the current progress."""

        elapsed = time.monotonic() - self.start_time
        rate = self.done / elapsed if elapsed > 0 else 0.0
        percent = 100 * self.done / self.total if self.total > 0 else 100.0

        status = (
            f"[{self.label}] {self.done}/{self.total} ({percent:.1f}%), "
            f"{self.failed} failed, {rate:.1f} files/s, "
            f"elapsed {timedelta(seconds=round(elapsed))}"
        )
        if 0 < self.done < self.total and rate > 0:
            remaining = round((self.total - self.done) / rate)
            status += f", ETA {timedelta(seconds=remaining)}"

        return status

    def update(self, failed: bool = False):
        """Records a processed file and reports the progress if it is time to."""

        self.done += 1
        self.failed += int(failed)

        now = time.monotonic()
        if now - self.last_time >= self.interval:
            self.last_time = now
            if self.is_tty:
                click.echo(f"\r\033[K{self.get_status()}", nl=False)
            else:
                click.echo(self.get_status())

    def echo(self, message: str, err: bool = False):
        """Prints a message without mixing it with the progress line."""

        if self.is_tty:
            click.echo("\r\033[K", nl=False)
        click.echo(message, err=err)

    def finish(self):
        """Prints the final status."""

        self.echo(self.get_status())


@click.command()
@click.argument(
    "SDSSCORE_DIR",
    type=click.Path(exists=True, file_okay=False, path_type=pathlib.Path),
)
@click.argument(
    "OUTPUT_DIR",
    type=click.Path(file_okay=False, path_type=pathlib.Path),
)
@click.option(
    "--overwrite",
    is_flag=True,
    help="Overwrite files that already exist in the output directory.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Read and migrate the files but do not write them.",
)
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="Number of files to process in parallel.",
)
@click.option(
    "--yanny-tool",
    type=click.Path(
        exists=True, dir_okay=False, executable=True, path_type=pathlib.Path
    ),
    help=f"Path to {YANNY_TOOL}. By default it is looked for in the path.",
)
@click.option("-v", "--verbose", is_flag=True, help="Print each migrated file.")
def migrate_confsummary_parquet(
    sdsscore_dir: pathlib.Path,
    output_dir: pathlib.Path,
    overwrite: bool = False,
    dry_run: bool = False,
    jobs: int = 1,
    yanny_tool: pathlib.Path | None = None,
    verbose: bool = False,
):
    """Migrates the confSummary files in SDSSCORE_DIR to Parquet in OUTPUT_DIR.

    Yanny files are only used if the Parquet version of the file does not exist.

    """

    sdsscore_dir = sdsscore_dir.resolve()
    output_dir = output_dir.resolve()

    if output_dir == sdsscore_dir or output_dir.is_relative_to(sdsscore_dir):
        raise click.UsageError("OUTPUT_DIR cannot be inside SDSSCORE_DIR.")

    if yanny_tool is None:
        tool_in_path = shutil.which(YANNY_TOOL)
        if tool_in_path is None:
            raise click.UsageError(
                f"{YANNY_TOOL} is not in the path. Install it from "
                "https://github.com/sdss/sdss-rs or use --yanny-tool."
            )
        yanny_tool = pathlib.Path(tool_in_path)
    yanny_tool = yanny_tool.resolve()

    n_migrated = {"Parquet": 0, "Yanny": 0}
    n_skipped = 0
    n_failed = 0
    all_ignored: list[pathlib.Path] = []
    added_columns: Counter[str] = Counter()

    for observatory in OBSERVATORIES:
        summary_dir = sdsscore_dir / observatory / "summary_files"
        if not summary_dir.exists():
            click.echo(f"{summary_dir} does not exist. Skipping.", err=True)
            continue

        click.echo(f"Searching for files in {summary_dir}.")
        files, ignored = find_files(summary_dir, observatory)
        all_ignored += ignored

        n_yanny = sum(file.is_yanny for file in files)
        click.echo(
            f"Found {len(files)} files ({len(files) - n_yanny} Parquet, "
            f"{n_yanny} only as Yanny)."
        )
        for flavour, count in sorted(Counter(file.flavour for file in files).items()):
            click.echo(f"  confSummary{flavour}: {count}")

        if not overwrite:
            n_found = len(files)
            files = [f for f in files if not f.get_output_path(output_dir).exists()]
            n_skipped += n_found - len(files)
            if n_found > len(files):
                click.echo(f"Skipping {n_found - len(files)} already migrated files.")

        progress = Progress(observatory.upper(), len(files))

        for result in migrate_files(
            files,
            output_dir,
            yanny_tool,
            dry_run=dry_run,
            jobs=jobs,
        ):
            path = result.file.path

            if result.error is not None:
                n_failed += 1
                progress.echo(f"Failed migrating {path}: {result.error}", err=True)
            else:
                n_migrated["Yanny" if result.file.is_yanny else "Parquet"] += 1
                added_columns.update(result.missing)
                if verbose:
                    progress.echo(f"{path} -> {result.output_path}")

            progress.update(failed=result.error is not None)

        progress.finish()

    click.echo(
        f"Migrated {sum(n_migrated.values())} files ({n_migrated['Parquet']} from "
        f"Parquet, {n_migrated['Yanny']} from Yanny), skipped {n_skipped} existing "
        f"files, failed {n_failed} files."
    )

    for column, count in sorted(added_columns.items()):
        click.echo(f"Column {column!r} was missing and set to null in {count} files.")

    if len(all_ignored) > 0:
        click.echo(f"Ignored {len(all_ignored)} files with non-standard names:")
        for path in all_ignored:
            click.echo(f"  {path}")

    if dry_run:
        click.echo("Dry run: no files were written.")

    if n_failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    migrate_confsummary_parquet()

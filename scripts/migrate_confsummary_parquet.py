#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: migrate_confsummary_parquet.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Migrates the Parquet ``confSummary`` files in ``sdsscore`` to the current schema.

Looks for all the ``confSummary*.parquet`` files under ``<sdsscore>/apo`` and
``<sdsscore>/lco`` and writes them, with the schema in
`jaeger.target.schemas.CONFSUMMARY_PARQUET_SCHEMA`, to an output directory with
the layout of the S3 bucket used by ``sdss-confsummary-s3``::

    <output>/summary_files/<observatory>/<NNN>XXX/<NNNN>XX/<file name>

The input files are not modified. The migration adds the ``flavour`` column
(taken from the file name), adds any other missing column as nulls, and sorts
the columns as in the current schema (header keywords first, then the
``FIBERMAP`` columns). It also rounds the mantissa of the computed coordinate
columns (see `jaeger.target.schemas.CONFSUMMARY_PARQUET_ROUNDED_COLUMNS`) and
writes the files with the same compression as ``jaeger``, which reduces their
size by about a quarter. Files with columns that are not in the current schema
are not migrated, so that no data is lost silently. Migrating a file that has
already been migrated does not change its data.

Usage::

    python scripts/migrate_confsummary_parquet.py SDSSCORE_DIR OUTPUT_DIR

"""

from __future__ import annotations

import pathlib
import re
import sys

import click
import polars

from jaeger.target.schemas import CONFSUMMARY_PARQUET_SCHEMA
from jaeger.target.tools import (
    round_confSummary_dataframe,
    write_confSummary_parquet,
)


OBSERVATORIES = ("apo", "lco")
FLAVOURS = ("", "F", "S", "FS")

FILE_NAME_RE = re.compile(r"^confSummary(?P<flavour>[A-Z]*)-(?P<id>[0-9]+)\.parquet$")


def get_output_path(
    output_dir: pathlib.Path,
    observatory: str,
    configuration_id: int,
    file_name: str,
) -> pathlib.Path:
    """Returns the path of a file in the S3 bucket layout."""

    return (
        output_dir
        / "summary_files"
        / observatory
        / f"{configuration_id // 1000:03d}XXX"
        / f"{configuration_id // 100:04d}XX"
        / file_name
    )


def migrate_dataframe(
    data: polars.DataFrame,
    flavour: str,
) -> tuple[polars.DataFrame, list[str]]:
    """Converts a ``confSummary`` data frame to the current schema.

    Returns the migrated data frame and the list of columns that were missing
    from the input and have been added as nulls.

    """

    extra = [col for col in data.columns if col not in CONFSUMMARY_PARQUET_SCHEMA]
    if len(extra) > 0:
        raise ValueError(f"columns not in the current schema: {extra}")

    if "flavour" in data.columns:
        current = data["flavour"].unique().to_list()
        if current != [flavour]:
            raise ValueError(
                f"flavour column {current!r} does not match the file name {flavour!r}"
            )

    data = data.with_columns(flavour=polars.lit(flavour, dtype=polars.String()))

    missing = [col for col in CONFSUMMARY_PARQUET_SCHEMA if col not in data.columns]
    data = data.with_columns(polars.lit(None).alias(col) for col in missing)

    data = data.select(list(CONFSUMMARY_PARQUET_SCHEMA)).cast(
        CONFSUMMARY_PARQUET_SCHEMA,  # type: ignore
        strict=True,
    )

    data = round_confSummary_dataframe(data)

    return data, missing


def migrate_file(
    path: pathlib.Path,
    observatory: str,
    output_dir: pathlib.Path,
    overwrite: bool = False,
    dry_run: bool = False,
) -> tuple[pathlib.Path | None, list[str]]:
    """Migrates a single file.

    Returns the output path (or `None` if the file was skipped because it
    already exists) and the list of columns added as nulls.

    """

    match = FILE_NAME_RE.match(path.name)
    if match is None:
        raise ValueError("invalid file name")

    flavour = match.group("flavour")
    if flavour not in FLAVOURS:
        raise ValueError(f"unknown flavour {flavour!r}")

    configuration_id = int(match.group("id"))

    output_path = get_output_path(output_dir, observatory, configuration_id, path.name)
    if output_path.exists() and not overwrite:
        return None, []

    data = polars.read_parquet(path)
    if data.height == 0:
        raise ValueError("the file has no rows")

    # The same checks that sdss-confsummary-s3 does before uploading a file.
    for column, expected in [
        ("configuration_id", configuration_id),
        ("observatory", observatory.upper()),
    ]:
        if column not in data.columns:
            raise ValueError(f"the file has no {column} column")
        values = data[column].drop_nulls().unique().to_list()
        if column == "observatory":
            values = [value.upper() for value in values]
        if values != [expected]:
            raise ValueError(f"{column} is {values!r}, expected {expected!r}")

    migrated, missing = migrate_dataframe(data, flavour)

    if not dry_run:
        write_confSummary_parquet(migrated, output_path)

    return output_path, missing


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
@click.option("-v", "--verbose", is_flag=True, help="Print each migrated file.")
def migrate_confsummary_parquet(
    sdsscore_dir: pathlib.Path,
    output_dir: pathlib.Path,
    overwrite: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
):
    """Migrates the Parquet confSummary files in SDSSCORE_DIR to OUTPUT_DIR."""

    sdsscore_dir = sdsscore_dir.resolve()
    output_dir = output_dir.resolve()

    if output_dir == sdsscore_dir or output_dir.is_relative_to(sdsscore_dir):
        raise click.UsageError("OUTPUT_DIR cannot be inside SDSSCORE_DIR.")

    n_migrated = 0
    n_skipped = 0
    failed: list[tuple[pathlib.Path, str]] = []
    added_columns: dict[str, int] = {}

    for observatory in OBSERVATORIES:
        summary_dir = sdsscore_dir / observatory / "summary_files"
        if not summary_dir.exists():
            click.echo(f"{summary_dir} does not exist. Skipping.", err=True)
            continue

        files = sorted(summary_dir.rglob("confSummary*.parquet"))
        click.echo(f"Found {len(files)} files in {summary_dir}.")

        for path in files:
            try:
                output_path, missing = migrate_file(
                    path,
                    observatory,
                    output_dir,
                    overwrite=overwrite,
                    dry_run=dry_run,
                )
            except Exception as err:
                failed.append((path, str(err)))
                click.echo(f"Failed migrating {path}: {err}", err=True)
                continue

            if output_path is None:
                n_skipped += 1
                continue

            n_migrated += 1
            for column in missing:
                added_columns[column] = added_columns.get(column, 0) + 1

            if verbose:
                click.echo(f"{path} -> {output_path}")

    click.echo(
        f"Migrated {n_migrated} files, skipped {n_skipped} existing files, "
        f"failed {len(failed)} files."
    )

    for column, count in sorted(added_columns.items()):
        click.echo(f"Column {column!r} was missing and set to null in {count} files.")

    if dry_run:
        click.echo("Dry run: no files were written.")

    if len(failed) > 0:
        sys.exit(1)


if __name__ == "__main__":
    migrate_confsummary_parquet()

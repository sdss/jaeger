#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2021-10-12
# @Filename: database.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import importlib
from functools import wraps
from glob import glob

from typing import TYPE_CHECKING, Any

import peewee
from astropy import table
from astropy.io import fits

import sdssdb

from jaeger import config


if TYPE_CHECKING:
    from types import ModuleType

    from sdssdb.connection import PeeweeDatabaseConnection
    from sdssdb.peewee.sdss5db import opsdb, targetdb


__all__ = [
    "connect_database",
    "get_database_module",
    "get_designid_from_queue",
    "load_fields",
    "load_holes",
    "match_assignment_hash",
    "opsdb",
    "targetdb",
]


def get_database_module(schema: str) -> ModuleType:
    """Returns the ``sdssdb`` module with the models for a schema.

    The models are those of ``sdss6db`` if the database name in the configuration
    (``database.dbname``) contains ``sdss6db``. Otherwise uses ``sdss5db``.

    Importing the module does not connect to the database. Use `.connect_database`
    to connect with the parameters in the configuration.

    Parameters
    ----------
    schema
        The name of the schema module, for example ``targetdb``.

    """

    dbname = config.get("database", {}).get("dbname", None) or "sdss5db"
    package = "sdss6db" if "sdss6db" in dbname else "sdss5db"

    # By default sdssdb connects to the database when the models are first imported,
    # using its own profiles. That would leave a live connection that ignores the
    # jaeger configuration and that connect_database() would not replace.
    autoconnect = sdssdb.autoconnect
    sdssdb.autoconnect = False  # ty: ignore[invalid-assignment]
    try:
        return importlib.import_module(f"sdssdb.peewee.{package}.{schema}")
    finally:
        sdssdb.autoconnect = autoconnect


class _SchemaProxy:
    """Forwards attribute access to the models of the configured database.

    The database is resolved on each access, and not when the module is imported,
    because the user configuration file can be loaded after ``jaeger`` is imported.

    """

    def __init__(self, schema: str):
        self._schema = schema

    def __getattr__(self, name: str) -> Any:
        return getattr(get_database_module(self._schema), name)

    def __repr__(self) -> str:
        return f"<_SchemaProxy {self._schema!r}>"


# For type checking we use the sdss5db models. The sdss6db ones are equivalent
# for the models and columns used by jaeger, except when noted in the code.
if not TYPE_CHECKING:
    opsdb = _SchemaProxy("opsdb")
    targetdb = _SchemaProxy("targetdb")


def connect_database(database: PeeweeDatabaseConnection, force: bool = False):
    """Connects the database if it is not."""

    if database.connected and force is False:
        return True

    database.connect(**config["database"])

    return database.connected


def check_database(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not targetdb.database.connected and not connect_database(targetdb.database):
            raise RuntimeError("Database is not connected.")
        return f(*args, **kwargs)

    return wrapper


@check_database
def get_designid_from_queue(
    pop: bool = True,
    epoch_delay: bool = False,
) -> tuple[int | None, float | None]:
    """Pops a design from the queue.

    Parameters
    ----------
    pop
        If `True`, pops the next design from the queue. Otherwise just returns the
        design ID.
    epoch_delay
        If `True`, calculates the delta epoch that optimises observing all the
        queued designs with the same hash.

    Returns
    -------
    result
        A tuple with the design ID as the first element and the delta epoch, in
        seconds as the second one. If ``epoch_delay=False``, the delta epoch is
        `None`.


    """

    if pop:
        design = opsdb.Queue.pop()
    else:
        design = (
            opsdb.Queue.select()
            .where(opsdb.Queue.position > 0)
            .order_by(opsdb.Queue.position)
            .first()
        )

    if design is None:
        return (None, None)

    if epoch_delay is False:
        return (design.design_id, None)

    # Get a list of all the entries in the queue that have the
    # same hash as the first one.
    hash = targetdb.Design.get_by_id(design.design_id).assignment_hash.hex

    design_hashes = (
        opsdb.Queue.select(opsdb.Queue.position, opsdb.Queue.design_id)  # ty: ignore[missing-attribute]
        .join(targetdb.Design, on=(targetdb.Design.design_id == opsdb.Queue.design_id))  # ty: ignore[missing-attribute]
        .where(targetdb.Design.assignment_hash == hash)
        .where(opsdb.Queue.position >= (1 if pop is False else -1))
        .order_by(opsdb.Queue.position)
        .tuples()
    )

    # This should not happen, but if the first entry does not have position 1,
    # just leave because something weird happened. Note that the position can be -1
    # if we have pop the design.
    positions = [
        position
        for position, design_id in design_hashes  # ty: ignore[not-iterable]
        if match_assignment_hash(design.design_id, design_id)
    ]
    if positions[0] > 1:
        return (design.design_id, 0.0)

    # Count how many consecutive positions there are.
    n_designs: int = 1
    if len(positions) > 1:
        positions = [p if p >= 0 else p + 1 for p in positions]
        for idx in range(1, len(positions)):
            if positions[idx] == positions[idx - 1] + 1:
                n_designs += 1
            else:
                break

    # Cap to the number of designs after which we'll force a reconfiguration.
    max_designs_epoch: int = config["configuration"]["max_designs_epoch"]
    n_designs = min(n_designs, max_designs_epoch)

    return (design.design_id, n_designs / 2 * 900.0)


@check_database
def load_holes(observatory: str):
    """Loads a list holes to ``targetdb.hole``."""

    targetdb.database.become_admin()

    observatory_pk = targetdb.Observatory.get(label=observatory).pk

    row_start = 13
    row_end = -13
    min_cols = 14

    holes = []
    for row in range(row_start, row_end - 1, -1):
        end_col = min_cols + ((row_start - row) if row >= 0 else (row - row_end))
        for col in range(1, end_col + 1, 1):
            if row == 0:
                holeid = f"R0C{col}"
            else:
                holeid = f"R{row:+}C{col}"

            holes.append(
                {
                    "row": row,
                    "column": col,
                    "holeid": holeid,
                    "observatory_pk": observatory_pk,
                }
            )

    targetdb.Hole.insert(holes).on_conflict(
        conflict_target=[targetdb.Hole.holeid, targetdb.Hole.observatory],
        action="IGNORE",
    ).execute(targetdb.database)


@check_database
def load_fields(
    plan: str,
    files: list[str] | None = None,
    pattern: str | None = None,
    sequential_field: bool = False,
):
    """Loads a series of field.

    Parameters
    ----------
    plan
        The robostrategy run string.
    files
        A list of files to load.
    pattern
        Alternative to ``files``, a pattern to be used with ``glob``
        to retrieve a list of files to load.
    sequential_field
        If `False`, uses the filename to determine the field ID. Otherwise
        sequentially increments the ``field_id`` field starting with the current
        maximum value.
    """

    targetdb.database.become_admin()

    if files is None and pattern:
        files = list(glob(pattern))

    if files is None or len(files) == 0:
        raise ValueError("No files provided.")

    version = targetdb.Version.get_or_create(
        plan=plan,
        target_selection=False,
        robostrategy=True,
    )

    # Map (observatory, holeID) to the hole primary key.
    hole_rows: list[Any] = list(
        targetdb.Hole.select(
            targetdb.Hole.pk,
            targetdb.Hole.holeid,
            targetdb.Observatory.label,
        )
        .join(targetdb.Observatory)
        .where(targetdb.Hole.holeid.is_null(False))
        .tuples()
    )
    hole_pks = {(obs, holeid): pk for pk, holeid, obs in hole_rows}

    for file_ in files:
        hdul = fits.open(file_)

        # Create field
        if sequential_field is False:
            field_id = int(file_.split("-")[-1][:-5])
        else:
            field_id = targetdb.Field.select(
                peewee.fn.max(targetdb.Field.field_id)
            ).scalar()
            field_id += 1

        observatory = hdul[0].header["OBS"].upper()
        racen = float(hdul[0].header["RACEN"])
        deccen = float(hdul[0].header["DECCEN"])
        PA = float(hdul[0].header["PA"])
        field_cadence = hdul[0].header["FCADENCE"]
        nexp = hdul[0].header["NEXP"]

        insert = targetdb.Field.insert(
            field_id=field_id,
            racen=racen,
            deccen=deccen,
            position_angle=PA,
            version_pk=version[0].pk,
            cadence_pk=targetdb.Cadence.get(label=field_cadence).pk,
            observatory=targetdb.Observatory.get(label=observatory).pk,
        ).on_conflict(
            conflict_target=[targetdb.Field.field_id],
            preserve=[targetdb.Field.field_id],
            update={
                "observatory_pk": peewee.EXCLUDED.observatory_pk,
                "racen": peewee.EXCLUDED.racen,
                "deccen": peewee.EXCLUDED.deccen,
                "position_angle": peewee.EXCLUDED.position_angle,
                "version_pk": peewee.EXCLUDED.version_pk,
                "cadence_pk": peewee.EXCLUDED.cadence_pk,
            },
        )
        field_pk = insert.execute(targetdb.database)

        # Now create a design for each exposure.
        design_modes = hdul[0].header["DESMODE"].split()

        assign_data = table.hstack(
            (
                table.Table(hdul["ASSIGN"].data),
                table.Table(hdul["TARGET"].data),
            )
        )
        assign_data = assign_data[assign_data["assigned"] > 0]
        insert_data = []

        for n in range(nexp):
            design = targetdb.Design(
                exposure=n + 1,
                field_pk=field_pk,
                design_mode_label=design_modes[n],
            )
            design.save()

            if nexp == 1:
                exp_data = assign_data
                holeIDs = exp_data["holeID"].tolist()
            else:
                exp_data = assign_data[assign_data["holeID"][:, n] != " "]
                holeIDs = exp_data["holeID"][:, n].tolist()

            ft2 = exp_data["fiberType_2"]

            # Preserve the order of the holeIDs in the file.
            missing = [hid for hid in holeIDs if (observatory, hid) not in hole_pks]
            if len(missing) > 0:
                raise ValueError(
                    f"holeIDs not found in targetdb for {observatory}: {missing}."
                )
            holeid_pk_exp = [hole_pks[(observatory, hid)] for hid in holeIDs]

            insert_data += [
                {
                    "design_id": design.design_id,
                    "hole_pk": holeid_pk_exp[i],
                    "carton_to_target_pk": exp_data["carton_to_target_pk"][i],
                    "instrument_pk": targetdb.Instrument.get(label=ft2[i]).pk,
                }
                for i in range(len(exp_data))
            ]

        targetdb.Assignment.insert_many(insert_data).execute(targetdb.database)


@check_database
def match_assignment_hash(design_id1: int, design_id2: int):
    """Checks if two designs have the same assignments.

    The assignment hash only includes the targets and holes, so designs with the same
    hash are also required to observe the targets with the same fibres.

    """

    if design_id1 == design_id2:
        return True

    design1 = targetdb.Design.get_by_id(design_id1)
    design2 = targetdb.Design.get_by_id(design_id2)

    if design1.assignment_hash.hex != design2.assignment_hash.hex:
        return False

    Assignment = targetdb.Assignment
    fibres1, fibres2 = (
        set(
            Assignment.select(Assignment.hole, Assignment.instrument)
            .where(Assignment.design == design_id)
            .tuples()
        )
        for design_id in (design_id1, design_id2)
    )

    return fibres1 == fibres2

#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_database_utils.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Tests for `jaeger.utils.database`."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from typing import Any

import numpy
import pytest
from astropy.io import fits

from sdssdb.peewee.sdss5db import opsdb, targetdb

import jaeger.utils.database as database_mod
from jaeger import config
from jaeger.utils.database import (
    connect_database,
    get_database_module,
    get_designid_from_queue,
    load_fields,
    load_holes,
    match_assignment_hash,
)

from . import check_database


DESIGN_ID = 21637
OTHER_DESIGN_ID = 21636  # A design with a different assignment hash.
UNUSED_DESIGN_ID = 50323


@pytest.fixture()
def queue():
    """Empties the queue and adds the opsdb schema to the search path.

    The queue functions (``popQueue``, ``appendQueue``) are called without
    schema, so the schema must be in the search path.

    """

    check_database()

    database = opsdb.Queue._meta.database
    search_path = database.execute_sql("SHOW search_path").fetchone()[0]
    database.execute_sql(f"SET search_path TO opsdb_apo, {search_path}")

    opsdb.Queue.delete().execute()

    yield opsdb.Queue

    opsdb.Queue.delete().execute()
    database.execute_sql(f"SET search_path TO {search_path}")


@pytest.fixture()
def rollback():
    """Runs the test in a transaction that is rolled back."""

    check_database()

    with targetdb.database.atomic() as transaction:
        yield transaction
        transaction.rollback()


def _queue_positions(queue) -> list[tuple[int, int]]:
    return [(q.design_id, q.position) for q in queue.select().order_by(queue.position)]


# --- get_database_module ------------------------------------------------------------


@pytest.mark.parametrize(
    "dbname,package",
    [
        ("sdss5db", "sdss5db"),
        ("sdss5db_jaeger_test", "sdss5db"),
        ("sdss6db", "sdss6db"),
        ("sdss6db_test", "sdss6db"),
        (None, "sdss5db"),
    ],
)
@pytest.mark.parametrize("schema", ["targetdb", "opsdb"])
def test_get_database_module(
    monkeypatch: pytest.MonkeyPatch,
    dbname: str | None,
    package: str,
    schema: str,
):
    monkeypatch.setitem(config["database"], "dbname", dbname)

    module = get_database_module(schema)

    assert module.__name__ == f"sdssdb.peewee.{package}.{schema}"
    assert module.database.__class__.__module__ == f"sdssdb.peewee.{package}"

    # The proxy follows changes to the configuration made after it was imported.
    assert getattr(database_mod, schema).database is module.database
    assert schema in repr(getattr(database_mod, schema))


def test_get_database_module_no_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delitem(config, "database")

    module = get_database_module("targetdb")
    assert module.__name__ == "sdssdb.peewee.sdss5db.targetdb"


@pytest.mark.parametrize("dbname", ["sdss5db", "sdss6db"])
def test_get_database_module_does_not_autoconnect(dbname: str):
    """The models must not connect with the sdssdb profile when imported."""

    # Use a new process because sdssdb only autoconnects the first time that the
    # models are imported.
    code = f"""
from unittest.mock import patch

import sdssdb
from sdssdb.connection import PeeweeDatabaseConnection

from jaeger import config
from jaeger.utils.database import connect_database, targetdb

config["database"]["dbname"] = {dbname!r}

with patch.object(PeeweeDatabaseConnection, "connect") as connect:
    database = targetdb.database
    connect.assert_not_called()
    assert sdssdb.autoconnect is True

    connect_database(database)
    connect.assert_called_once_with(**config["database"])
"""

    env = {k: v for k, v in os.environ.items() if k != "SDSSDB_AUTOCONNECT"}
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=60)


# --- connect_database / check_database -------------------------------------------


def test_connect_database_already_connected():
    database = MagicMock(connected=True)

    assert connect_database(database) is True
    database.connect.assert_not_called()


def test_connect_database_force():
    database = MagicMock(connected=True)

    assert connect_database(database, force=True) is True
    database.connect.assert_called_once_with(**config["database"])


def test_connect_database_fails():
    database = MagicMock(connected=False)

    assert connect_database(database) is False
    database.connect.assert_called_once()


def test_check_database_not_connected(monkeypatch: pytest.MonkeyPatch):
    fake_targetdb = SimpleNamespace(database=MagicMock(connected=False))
    monkeypatch.setattr(database_mod, "targetdb", fake_targetdb)
    monkeypatch.setattr(database_mod, "connect_database", lambda db: False)

    with pytest.raises(RuntimeError, match="Database is not connected"):
        get_designid_from_queue()

    with pytest.raises(RuntimeError, match="Database is not connected"):
        load_holes("APO")


# --- get_designid_from_queue -----------------------------------------------------


def test_get_designid_from_queue_empty(queue):
    assert get_designid_from_queue() == (None, None)
    assert get_designid_from_queue(pop=False, epoch_delay=True) == (None, None)


def test_get_designid_from_queue_no_pop(queue):
    queue.appendQueue(DESIGN_ID)
    queue.appendQueue(OTHER_DESIGN_ID)

    assert get_designid_from_queue(pop=False) == (DESIGN_ID, None)
    assert _queue_positions(queue) == [(DESIGN_ID, 1), (OTHER_DESIGN_ID, 2)]


def test_get_designid_from_queue_pop(queue):
    queue.appendQueue(DESIGN_ID)
    queue.appendQueue(OTHER_DESIGN_ID)

    assert get_designid_from_queue() == (DESIGN_ID, None)
    assert _queue_positions(queue) == [(DESIGN_ID, -1), (OTHER_DESIGN_ID, 1)]

    assert get_designid_from_queue() == (OTHER_DESIGN_ID, None)


@pytest.mark.parametrize("pop", [False, True])
@pytest.mark.parametrize(
    "designs,expected_delay",
    [
        ([DESIGN_ID], 450.0),
        ([DESIGN_ID, DESIGN_ID, DESIGN_ID, OTHER_DESIGN_ID], 1350.0),
        ([DESIGN_ID, OTHER_DESIGN_ID, DESIGN_ID], 450.0),
        ([DESIGN_ID] * 6, 1800.0),  # Capped to max_designs_epoch=4.
    ],
)
def test_get_designid_from_queue_epoch_delay(
    queue,
    pop: bool,
    designs: list[int],
    expected_delay: float,
):
    assert config["configuration"]["max_designs_epoch"] == 4

    for design_id in designs:
        queue.appendQueue(design_id)

    design_id, delay = get_designid_from_queue(pop=pop, epoch_delay=True)

    assert design_id == DESIGN_ID
    assert delay == expected_delay

    assert queue.select().where(queue.position == -1).exists() is pop


def test_get_designid_from_queue_first_position_not_one(queue):
    queue.insert(design_id=DESIGN_ID, position=2).execute()
    queue.insert(design_id=DESIGN_ID, position=3).execute()

    assert get_designid_from_queue(pop=False, epoch_delay=True) == (DESIGN_ID, 0.0)


# --- match_assignment_hash -------------------------------------------------------


def _copy_assignments(from_id: int, to_id: int, swap_fibres: bool = False):
    """Replaces the assignments of a design with those of another one."""

    Assignment = targetdb.Assignment
    Instrument = targetdb.Instrument

    # Select only these columns since others may not exist in the test database.
    instruments: Any = Instrument.select(Instrument.label, Instrument.pk).tuples()
    pks = {label: pk for label, pk in instruments}
    boss, apogee = pks["BOSS"], pks["APOGEE"]
    swap = {boss: apogee, apogee: boss} if swap_fibres else {}

    query = Assignment.select().where(Assignment.design == from_id)
    rows: list[Any] = list(query.dicts())
    for row in rows:
        row.pop("pk")
        row["design"] = to_id
        row["instrument"] = swap.get(row["instrument"], row["instrument"])

    # Move the original assignments to another design. They cannot be deleted because
    # other tables reference them.
    Assignment.update(design=UNUSED_DESIGN_ID).where(
        Assignment.design == to_id
    ).execute()
    Assignment.insert_many(rows).execute()


def test_match_assignment_hash(rollback):
    # Same design ID does not query the database.
    assert match_assignment_hash(1, 1) is True

    assert match_assignment_hash(DESIGN_ID, OTHER_DESIGN_ID) is False

    hash_ = targetdb.Design.get_by_id(DESIGN_ID).assignment_hash
    targetdb.Design.update(assignment_hash=hash_).where(
        targetdb.Design.design_id == OTHER_DESIGN_ID
    ).execute()

    # The hashes match but the targets are not observed with the same fibres.
    assert match_assignment_hash(DESIGN_ID, OTHER_DESIGN_ID) is False

    _copy_assignments(DESIGN_ID, OTHER_DESIGN_ID)
    assert match_assignment_hash(DESIGN_ID, OTHER_DESIGN_ID) is True

    _copy_assignments(DESIGN_ID, OTHER_DESIGN_ID, swap_fibres=True)
    assert match_assignment_hash(DESIGN_ID, OTHER_DESIGN_ID) is False


def test_get_designid_from_queue_swapped_fibres(queue, rollback):
    """Designs with the same targets but other fibres are not grouped."""

    hash_ = targetdb.Design.get_by_id(DESIGN_ID).assignment_hash
    targetdb.Design.update(assignment_hash=hash_).where(
        targetdb.Design.design_id == OTHER_DESIGN_ID
    ).execute()

    queue.insert(design_id=DESIGN_ID, position=1).execute()
    queue.insert(design_id=OTHER_DESIGN_ID, position=2).execute()

    _copy_assignments(DESIGN_ID, OTHER_DESIGN_ID)
    assert get_designid_from_queue(pop=False, epoch_delay=True) == (DESIGN_ID, 900.0)

    _copy_assignments(DESIGN_ID, OTHER_DESIGN_ID, swap_fibres=True)
    assert get_designid_from_queue(pop=False, epoch_delay=True) == (DESIGN_ID, 450.0)


# --- load_holes --------------------------------------------------------------------


def _n_holes(observatory_pk: int) -> int:
    Hole = targetdb.Hole
    return Hole.select().where(Hole.observatory == observatory_pk).count()


def test_load_holes(rollback, monkeypatch: pytest.MonkeyPatch):
    become_admin = MagicMock()
    monkeypatch.setattr(targetdb.database, "become_admin", become_admin)

    # The holes for APO already exist and are not duplicated.
    n_apo = _n_holes(0)
    assert n_apo == 547

    load_holes("APO")
    assert _n_holes(0) == n_apo
    become_admin.assert_called()

    # New holes for a new observatory. Make sure the sequence is up to date.
    targetdb.database.execute_sql(
        "SELECT setval('targetdb.hole_pk_seq', (SELECT max(pk) FROM targetdb.hole))"
    )
    observatory = targetdb.Observatory.create(pk=100, label="TEST")
    load_holes("TEST")

    holes = targetdb.Hole.select().where(targetdb.Hole.observatory == observatory.pk)
    assert holes.count() == 547

    hole_ids = {hole.holeid: (hole.row, hole.column) for hole in holes}
    assert hole_ids["R+13C1"] == (13, 1)
    assert hole_ids["R+13C14"] == (13, 14)
    assert hole_ids["R0C27"] == (0, 27)
    assert hole_ids["R-13C14"] == (-13, 14)
    assert "R+13C15" not in hole_ids

    # And they are the same as the APO holes.
    apo_holes = targetdb.Hole.select(targetdb.Hole.holeid).where(
        targetdb.Hole.observatory == 0
    )
    assert set(hole_ids) == {hole.holeid for hole in apo_holes}


# --- load_fields -------------------------------------------------------------------


def _write_rsfield(path: pathlib.Path):
    """Writes a minimal robostrategy field file."""

    primary = fits.PrimaryHDU()
    primary.header["OBS"] = "apo"
    primary.header["RACEN"] = 10.0
    primary.header["DECCEN"] = 20.0
    primary.header["PA"] = 30.0
    primary.header["FCADENCE"] = "bright_1x1"
    primary.header["NEXP"] = 1
    primary.header["DESMODE"] = "bright_time"

    # Not sorted, to check that the hole_pk matches the holeID.
    hole_ids = numpy.array(["R0C1", "R0C2", "R+1C1"])

    assign = fits.BinTableHDU.from_columns(
        [
            fits.Column(name="holeID", format="6A", array=hole_ids),
            fits.Column(name="fiberType", format="6A", array=["BOSS"] * 3),
            fits.Column(name="assigned", format="J", array=[1, 1, 1]),
        ],
        name="ASSIGN",
    )

    target = fits.BinTableHDU.from_columns(
        [
            fits.Column(name="carton_to_target_pk", format="K", array=[1, 2, 3]),
            fits.Column(
                name="fiberType", format="6A", array=["BOSS", "APOGEE", "BOSS"]
            ),
        ],
        name="TARGET",
    )

    fits.HDUList([primary, assign, target]).writeto(path)

    return path


@pytest.fixture()
def mock_targetdb(monkeypatch: pytest.MonkeyPatch):
    """Replaces ``targetdb`` in the module with a mock."""

    mock = MagicMock()

    mock.Version.get_or_create.return_value = (SimpleNamespace(pk=1), True)
    mock.Hole.select.return_value.join.return_value.where.return_value.tuples.return_value = [
        (1, "R0C1", "APO"),
        (2, "R0C2", "APO"),
        (3, "R+1C1", "APO"),
        (11, "R0C1", "LCO"),
        (12, "R0C2", "LCO"),
        (13, "R+1C1", "LCO"),
    ]
    mock.Field.insert.return_value.on_conflict.return_value.execute.return_value = 500
    mock.Field.select.return_value.scalar.return_value = 999

    design_ids = iter(range(1000, 2000))

    def make_design(**kwargs):
        design = MagicMock(**kwargs)
        design.design_id = next(design_ids)
        return design

    mock.Design.side_effect = make_design
    mock.Instrument.get.side_effect = lambda label: SimpleNamespace(
        pk={"BOSS": 0, "APOGEE": 1}[label]
    )

    monkeypatch.setattr(database_mod, "targetdb", mock)
    monkeypatch.setattr(database_mod, "connect_database", lambda db: True)

    yield mock


def test_load_fields_no_files(mock_targetdb, tmp_path: pathlib.Path):
    with pytest.raises(ValueError, match="No files provided"):
        load_fields("test")

    with pytest.raises(ValueError, match="No files provided"):
        load_fields("test", pattern=str(tmp_path / "*.fits"))


@pytest.mark.parametrize("sequential_field,field_id", [(False, 12345), (True, 1000)])
def test_load_fields(
    mock_targetdb,
    tmp_path: pathlib.Path,
    sequential_field: bool,
    field_id: int,
):
    path = _write_rsfield(tmp_path / "rsFieldAssignments-test-apo-12345.fits")

    load_fields(
        "test",
        pattern=str(tmp_path / "rsFieldAssignments-*.fits"),
        sequential_field=sequential_field,
    )

    insert_kwargs = mock_targetdb.Field.insert.call_args.kwargs
    assert insert_kwargs["field_id"] == field_id
    assert insert_kwargs["racen"] == 10.0
    assert insert_kwargs["deccen"] == 20.0
    assert insert_kwargs["position_angle"] == 30.0

    assert path.exists()

    insert_data = mock_targetdb.Assignment.insert_many.call_args.args[0]
    assert [row["hole_pk"] for row in insert_data] == [1, 2, 3]
    assert [row["carton_to_target_pk"] for row in insert_data] == [1, 2, 3]
    assert [row["instrument_pk"] for row in insert_data] == [0, 1, 0]
    assert all(row["design_id"] == 1000 for row in insert_data)


def test_load_fields_missing_hole(mock_targetdb, tmp_path: pathlib.Path):
    _write_rsfield(tmp_path / "rsFieldAssignments-test-apo-12345.fits")

    tuples = mock_targetdb.Hole.select.return_value.join.return_value
    tuples.where.return_value.tuples.return_value = [(1, "R0C1", "APO")]

    with pytest.raises(ValueError, match="holeIDs not found"):
        load_fields("test", pattern=str(tmp_path / "rsFieldAssignments-*.fits"))

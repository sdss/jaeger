#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_configuration.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Tests for the ``jaeger configuration`` actor commands.

The actor runs with a `.MockFPS` with all the APO robots. Commands sent to other
actors (cherno, tcc) are intercepted, and commands sent to ``jaeger`` itself are
run in the test actor. Kaiju path generation, which takes tens of seconds for a
full design, is replaced with fast fakes, and loading a design uses a copy of a
design loaded once per module.

"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import pathlib
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from typing import Any

import numpy
import pytest

import clu.testing
from clu.legacy.types.parser import ActorReplyParser
from sdssdb.peewee.sdss5db import opsdb
from sdsstools import yanny

import jaeger
import jaeger.target.configuration as configuration_mod
from jaeger import config
from jaeger.exceptions import JaegerError, TrajectoryError
from jaeger.fps import _FPS_INSTANCES, FPS
from jaeger.ieb import IEB
from jaeger.kaiju import set_trajectory_speed
from jaeger.maskbits import FPSStatus
from jaeger.target.configuration import (
    BaseConfiguration,
    Configuration,
    DitheredConfiguration,
    ManualConfiguration,
)
from jaeger.target.design import Design
from jaeger.testing import MockFPS
from tests import check_database


DESIGN_ID = 21637
FIELD_ID = 20867

cmd_mod = importlib.import_module("jaeger.actor.commands.configuration")


# --- Helpers -----------------------------------------------------------------------


class ActorMockFPS(MockFPS):
    """A `.MockFPS` with the attributes that the actor commands need."""

    def __init__(self, observatory: str = "APO", **kwargs):
        super().__init__(observatory, **kwargs)

        self._configuration = None
        self._previous_configurations = []
        self._preloaded_configuration = None

        self.ieb = None
        self.status = FPSStatus.IDLE | FPSStatus.TEMPERATURE_NORMAL

        self.trajectory_mock = AsyncMock()
        self.goto_mock = AsyncMock()

    @property
    def configuration(self) -> Any:
        return self._configuration

    @configuration.setter
    def configuration(self, new: Any):
        FPS.configuration.fset(self, new)

    async def send_trajectory(self, *args, **kwargs):
        return await self.trajectory_mock(*args, **kwargs)

    async def goto(self, *args, **kwargs):
        return await self.goto_mock(*args, **kwargs)

    async def async_status(self):
        yield self.status


def remote_command(did_fail: bool = False, **replies):
    """A fake command sent to another actor."""

    return SimpleNamespace(
        status=SimpleNamespace(did_fail=did_fail, is_done=True),
        replies=replies,
    )


def _paths_from_grid(robot_grid):
    to_destination = {}
    from_destination = {}

    for robot in robot_grid.robotDict.values():
        alpha, beta = robot.alpha, robot.beta
        dalpha, dbeta = robot.destinationAlpha, robot.destinationBeta

        to_destination[robot.id] = {
            "alpha": [[alpha, 0.0], [dalpha, 1.0]],
            "beta": [[beta, 0.0], [dbeta, 1.0]],
        }
        from_destination[robot.id] = {
            "alpha": [[dalpha, 0.0], [alpha, 1.0]],
            "beta": [[dbeta, 0.0], [beta, 1.0]],
        }

    return to_destination, from_destination


async def fake_get_path_pair(robot_grid, **kwargs):
    to_destination, from_destination = _paths_from_grid(robot_grid)
    return to_destination, from_destination, False, []


async def fake_decollide(robot_grid, **kwargs):
    alpha0, beta0 = config["kaiju"]["lattice_position"]

    folded: set[int] = set()
    for _ in range(10):
        collided = robot_grid.getCollidedRobotList()
        if len(collided) == 0:
            break
        for robot_id in collided:
            robot_grid.robotDict[robot_id].setAlphaBeta(alpha0, beta0)
            folded.add(robot_id)
    else:
        raise RuntimeError("Failed decolliding the grid.")

    return robot_grid, sorted(folded)


def folded_trajectory(fps: MockFPS, to_folded: bool = False) -> Any:
    """A trajectory for all the robots starting (or ending) at their positions."""

    alpha0, beta0 = config["kaiju"]["lattice_position"]

    trajectory: dict[int, Any] = {}
    for pid, positioner in fps.items():
        alpha: Any = positioner.alpha
        beta: Any = positioner.beta
        if to_folded:
            points = ([[alpha, 0.0], [alpha0, 1.0]], [[beta, 0.0], [beta0, 1.0]])
        else:
            points = ([[alpha, 0.0], [alpha + 1, 1.0]], [[beta, 0.0], [beta, 1.0]])
        trajectory[pid] = {"alpha": points[0], "beta": points[1]}

    return trajectory


def get_keyword(actor, keyword: str) -> list[str]:
    """Returns all the values output for a keyword."""

    return [reply[keyword] for reply in actor.mock_replies if keyword in reply]


def replies_text(actor) -> str:
    """Returns all the replies concatenated as a single string."""

    return "\n".join(str(dict(reply)) for reply in actor.mock_replies)


async def run(actor, command_string: str, timeout: float = 30):
    """Runs a command in the actor."""

    command = await asyncio.wait_for(
        actor.invoke_mock_command(command_string),
        timeout=timeout,
    )

    # Let the command callback finish after the command is done, otherwise
    # clu rejects running the same command again.
    await asyncio.sleep(0.01)

    return command


# --- Fixtures ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def disable_too_replacement(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        jaeger.config["configuration"]["targets_of_opportunity"],
        "replace",
        False,
    )


@pytest.fixture(autouse=True)
def fast_kaiju(monkeypatch: pytest.MonkeyPatch):
    """Replaces the kaiju executor functions with fast fakes."""

    monkeypatch.setattr(configuration_mod, "decollide_in_executor", fake_decollide)
    monkeypatch.setattr(
        configuration_mod,
        "get_path_pair_in_executor",
        fake_get_path_pair,
    )

    # Do not plot the snapshots.
    monkeypatch.setattr(
        BaseConfiguration,
        "save_snapshot",
        AsyncMock(return_value="/tmp/snapshot.pdf"),
    )


@pytest.fixture(autouse=True)
def sdsscore(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    """Sets ``$SDSSCORE_DIR`` and the summary files options."""

    sdsscore_dir = tmp_path / "sdsscore"

    monkeypatch.setenv("SDSSCORE_DIR", str(sdsscore_dir))
    monkeypatch.delenv("SDSSCORE_LEGACY_DIR", raising=False)
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {
            "write_yanny": True,
            "write_parquet": True,
            "use_s3_bucket": False,
            "assign_skies": False,
        },
    )

    yield sdsscore_dir


@pytest.fixture()
def queue(monkeypatch: pytest.MonkeyPatch):
    """Empties the queue and adds the opsdb schema to the search path.

    The queue functions (``popQueue``, ``appendQueue``) are called without
    schema, so the schema must be in the search path.

    The search path is lost if the database reconnects, which happens when writing a
    configuration if the local sdssdb profile defines an admin user. Prevent that.

    """

    check_database()

    database = opsdb.Queue._meta.database
    monkeypatch.delitem(database._config, "admin", raising=False)

    search_path = database.execute_sql("SHOW search_path").fetchone()[0]
    database.execute_sql(f"SET search_path TO opsdb_apo, {search_path}")

    opsdb.Queue.delete().execute()

    yield opsdb.Queue

    opsdb.Queue.delete().execute()
    database.execute_sql(f"SET search_path TO {search_path}")


@pytest.fixture(scope="module")
def base_design():
    """A design loaded once per module."""

    from sdssdb.peewee.sdss5db import database

    from tests import TEST_DATABASE

    if not database.connected or database.dbname != TEST_DATABASE:
        pytest.skip("Test database not available.")

    fps = MockFPS("APO")
    fps.discard()

    too_config = jaeger.config["configuration"]["targets_of_opportunity"]
    replace = too_config["replace"]
    too_config["replace"] = False

    try:
        design = Design(DESIGN_ID, fps=fps)
    finally:
        too_config["replace"] = replace

    yield design


@pytest.fixture()
def actor_fps(monkeypatch: pytest.MonkeyPatch):
    """A folded mock FPS that is returned by ``FPS.get_instance()``."""

    fps = ActorMockFPS("APO")
    monkeypatch.setitem(_FPS_INSTANCES, FPS, fps)

    yield fps

    fps.discard()


@pytest.fixture()
def new_configuration(base_design: Design, actor_fps: ActorMockFPS):
    """Returns a function that creates a copy of the base design configuration."""

    def _new_configuration(ingest: bool = False):
        new_design = copy.deepcopy(base_design)

        configuration = new_design.configuration
        configuration.fps = actor_fps
        configuration.robot_grid = configuration._initialise_grid()

        if ingest:
            configuration.write_to_database()

        return configuration

    yield _new_configuration


@pytest.fixture()
def create_async(monkeypatch: pytest.MonkeyPatch, new_configuration):
    """Replaces `.Design.create_async` with a copy of the base design."""

    async def _create_async(design_id: int, **kwargs):
        configuration = new_configuration()
        assert configuration.design is not None

        configuration.design_id = design_id
        configuration.design.design_id = design_id

        return configuration.design

    mock = AsyncMock(side_effect=_create_async)
    monkeypatch.setattr(Design, "create_async", mock)

    yield mock


@pytest.fixture()
async def actor(actor_fps: ActorMockFPS):
    """A jaeger actor with a mock FPS and mocked commands to other actors."""

    from jaeger.actor import JaegerActor

    jaeger_actor = JaegerActor(
        actor_fps,
        name="test_actor",
        host="localhost",
        port=19991,
        log_dir=False,
        config={"chiller": {"config": None}},
        observatory="APO",
    )
    jaeger_actor = await clu.testing.setup_test_actor(jaeger_actor)

    # Commands sent to other actors. Maps the actor and first word of the
    # command to the reply. Commands sent to jaeger are run in the actor.
    jaeger_actor.sent_commands = []
    jaeger_actor.remote_replies = {}

    async def send_command(target: str, command_string: str, *args, **kwargs):
        jaeger_actor.sent_commands.append((target, command_string))

        if target == "jaeger":
            return await jaeger_actor.invoke_mock_command(command_string)

        key = f"{target} {command_string.split()[0]}"
        default = remote_command(scale_median=[1.0])

        return jaeger_actor.remote_replies.get(key, default)

    jaeger_actor.send_command = send_command

    yield jaeger_actor

    jaeger_actor._alive_task.cancel()
    jaeger_actor._status_watcher_task.cancel()
    jaeger.log.removeHandler(jaeger_actor.actor_handler)
    if jaeger.log.warnings_logger:
        jaeger.log.warnings_logger.removeHandler(jaeger_actor.actor_handler)

    jaeger_actor.mock_replies.clear()


# --- configuration load ------------------------------------------------------------


async def test_load(actor, actor_fps: ActorMockFPS, create_async, sdsscore):
    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_succeed

    configuration = actor_fps.configuration
    assert isinstance(configuration, Configuration)
    assert configuration.design_id == DESIGN_ID
    assert configuration.is_cloned is False

    # The configuration has been ingested and the paths generated.
    configuration_id = configuration.configuration_id
    assert configuration_id is not None and configuration_id > 0
    assert configuration.ingested
    assert configuration.from_destination is not None
    assert configuration.command is command

    # The guider scale was used.
    assert ("cherno", "get-scale --max-age 3600") in actor.sent_commands
    assert ("cherno", "offset") in actor.sent_commands
    assert create_async.call_args.kwargs["scale"] == 1.0

    # The configuration_loaded keyword.
    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert int(loaded[0]) == configuration_id
    assert int(loaded[1]) == DESIGN_ID
    assert int(loaded[2]) == FIELD_ID
    assert loaded[8].strip('"').endswith(f"confSummary-{configuration_id}.par")
    assert loaded[9] == "F"

    assert get_keyword(actor, "configuration_snapshot") == ["/tmp/snapshot.pdf"]
    assert get_keyword(actor, "design_preloaded") == ["-999"]

    # The summary file.
    path = Configuration._get_summary_file_path(configuration_id, "APO", "")
    summary = yanny(path)
    assert int(summary["configuration_id"]) == configuration_id
    assert int(summary["design_id"]) == DESIGN_ID
    assert int(summary["cloned_from"]) == -999
    assert float(summary["temperature"]) == -999.0
    assert len(summary["FIBERMAP"]) == 1500
    assert pathlib.Path(path).with_suffix(".parquet").exists()


async def test_load_real_design(actor, actor_fps: ActorMockFPS):
    check_database()

    command = await run(
        actor,
        f"configuration load --no-ingest --no-generate-paths --scale 1.0001 "
        f"--epoch 2460427 {DESIGN_ID}",
        timeout=60,
    )

    assert command.status.did_succeed

    configuration = actor_fps.configuration
    assert isinstance(configuration, Configuration)
    assert configuration.configuration_id == -999
    assert configuration.epoch == pytest.approx(2460427)
    assert configuration.assignment.scale == pytest.approx(1.0001)
    assert configuration.from_destination is None

    assert "Not ingesting configuration" in replies_text(actor)
    assert ("cherno", "get-scale --max-age 3600") not in actor.sent_commands


@pytest.mark.parametrize(
    "options,remote_scale,expected_scale,message",
    [
        ("--scale 1.0002", None, 1.0002, "Focal scale: 1.000200"),
        ("", 1.0001, 1.0001, "Focal scale: 1.000100"),
        ("--fudge-factor 2", 1.0001, 2.0002, "Focal scale: 2.000200"),
        ("", 1.01, 1.0005, "Unexpectedly large guider scale"),
        ("", -1.0, 1.0, "Invalid guider scale"),
        ("", "fail", 1.0, "Failed getting scale from guider"),
    ],
)
async def test_load_scale(
    actor,
    create_async,
    options: str,
    remote_scale: float | str | None,
    expected_scale: float,
    message: str,
):
    if remote_scale == "fail":
        actor.remote_replies["cherno get-scale"] = remote_command(did_fail=True)
    elif remote_scale is not None:
        reply = remote_command(scale_median=[remote_scale])
        actor.remote_replies["cherno get-scale"] = reply

    command = await run(
        actor,
        f"configuration load --no-ingest --no-generate-paths {options} {DESIGN_ID}",
    )

    assert command.status.did_succeed
    assert create_async.call_args.kwargs["scale"] == pytest.approx(expected_scale)
    assert message in replies_text(actor)

    if "--scale" in options:
        assert len(actor.sent_commands) == 1  # Only cherno offset


@pytest.mark.parametrize(
    "temperature,observatory,design_id,message",
    [
        (20.0, "APO", DESIGN_ID, "Using focal scale factor derived"),
        (20.0, "LCO", 502706, "Using focal scale factor derived"),
        (-200.0, "APO", DESIGN_ID, "Invalid ambient temperature"),
        (None, "APO", DESIGN_ID, "IEB not connected"),
    ],
)
async def test_load_scale_temperature(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    temperature: float | None,
    observatory: str,
    design_id: int,
    message: str,
):
    actor.remote_replies["cherno get-scale"] = remote_command(did_fail=True)
    actor.observatory = observatory

    if temperature is not None:
        ieb = MagicMock(spec=IEB)
        ieb.read_device = AsyncMock(return_value=[temperature, "degC"])
        actor_fps.ieb = ieb

    command = await run(
        actor,
        f"configuration load --no-ingest --no-generate-paths {design_id}",
    )

    assert command.status.did_succeed
    assert message in replies_text(actor)

    coeffs = config["configuration"]["scale_temperature_coeffs"]
    if temperature is None or temperature < -100:
        expected = 1.0
    elif observatory == "LCO":
        expected = numpy.polyval(coeffs, temperature) * 1.0018904537
    else:
        expected = numpy.polyval(coeffs, temperature)

    assert create_async.call_args.kwargs["scale"] == pytest.approx(expected)


async def test_load_no_guider_scale(
    actor,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setitem(config["configuration"], "use_guider_scale", False)

    command = await run(
        actor,
        f"configuration load --no-ingest --no-generate-paths {DESIGN_ID}",
    )

    assert command.status.did_succeed
    assert create_async.call_args.kwargs["scale"] == 1.0
    assert "Using default scale" in replies_text(actor)
    assert actor.sent_commands == [("cherno", "offset")]


async def test_load_epoch(actor, create_async):
    command = await run(
        actor,
        "configuration load --no-ingest --no-generate-paths --epoch 2460000 "
        f"--epoch-delay 43200 --extra-epoch-delay 43200 "
        f"--boss-wavelength 5400 --apogee-wavelength 16500 {DESIGN_ID}",
    )

    assert command.status.did_succeed

    kwargs = create_async.call_args.kwargs
    assert kwargs["epoch"] == pytest.approx(2460001.0)
    assert kwargs["boss_wavelength"] == 5400.0
    assert kwargs["apogee_wavelength"] == 16500.0


async def test_load_from_queue(actor, actor_fps: ActorMockFPS, create_async, queue):
    # Both designs in the queue have the same assignment hash (they are the same
    # design) so the epoch delay is for two designs.
    queue.appendQueue(DESIGN_ID)
    queue.appendQueue(DESIGN_ID)
    queue.appendQueue(21636)

    command = await run(
        actor,
        "configuration load --no-ingest --no-generate-paths --extra-epoch-delay 10",
    )

    assert command.status.did_succeed
    assert create_async.call_args.args[0] == DESIGN_ID
    assert "Epoch delay: 910.0 seconds." in replies_text(actor)

    # The design has been popped.
    positions = sorted(q.position for q in queue.select())
    assert positions == [-1, 1, 2]


async def test_load_from_queue_empty(actor, create_async, queue):
    command = await run(actor, "configuration load")

    assert command.status.did_fail
    assert "Failed getting a new design from the queue" in replies_text(actor)
    create_async.assert_not_called()


async def test_load_pops_queue(actor, create_async, queue):
    queue.appendQueue(21636)
    queue.appendQueue(DESIGN_ID)

    def get_position(design_id: int):
        return queue.select().where(queue.design_id == design_id).first().position

    # A design that is not the next in the queue is not popped.
    command = await run(actor, f"configuration load --no-generate-paths {DESIGN_ID}")
    assert command.status.did_succeed
    assert (get_position(21636), get_position(DESIGN_ID)) == (1, 2)

    # The next design in the queue is popped.
    command = await run(actor, "configuration load --no-generate-paths 21636")
    assert command.status.did_succeed
    assert (get_position(21636), get_position(DESIGN_ID)) == (-1, 1)


async def test_load_invalid_design(actor, create_async):
    check_database()

    command = await run(actor, "configuration load 999999")

    assert command.status.did_fail
    assert "is not a valid APO design" in replies_text(actor)
    create_async.assert_not_called()


async def test_load_lco_design_at_apo(actor, create_async):
    check_database()

    command = await run(actor, "configuration load 502706")

    assert command.status.did_fail
    assert "is not a valid APO design" in replies_text(actor)


async def test_load_create_fails(actor, monkeypatch: pytest.MonkeyPatch):
    check_database()

    mock = AsyncMock(side_effect=ValueError("bad design"))
    monkeypatch.setattr(Design, "create_async", mock)

    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_fail
    assert "Failed retrieving design: bad design" in replies_text(actor)


async def test_load_get_paths_fails(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    get_paths = AsyncMock(side_effect=TrajectoryError("deadlocked"))
    monkeypatch.setattr(BaseConfiguration, "get_paths", get_paths)

    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_fail
    assert "Failed generating paths: deadlocked" in replies_text(actor)
    assert get_paths.call_args.kwargs["decollide"] is True

    # The configuration is not ingested.
    assert actor_fps.configuration is not None
    assert actor_fps.configuration.configuration_id is None


async def test_load_summary_options(actor, actor_fps: ActorMockFPS, create_async):
    command = await run(
        actor,
        "configuration load --no-generate-paths --no-write-parquet "
        f"--no-assign-skies {DESIGN_ID}",
    )

    assert command.status.did_succeed

    configuration = actor_fps.configuration
    assert configuration is not None
    assert configuration.write_summary_parquet is False
    assert configuration.assign_skies is False

    assert configuration.configuration_id is not None
    path = Configuration._get_summary_file_path(
        configuration.configuration_id,
        "APO",
        "",
    )
    assert pathlib.Path(path).exists()
    assert not pathlib.Path(path).with_suffix(".parquet").exists()


async def test_load_no_write_summary(actor, actor_fps: ActorMockFPS, create_async):
    command = await run(
        actor,
        f"configuration load --no-generate-paths --no-write-summary {DESIGN_ID}",
    )

    assert command.status.did_succeed

    configuration = actor_fps.configuration
    assert configuration is not None and configuration.ingested
    assert configuration._summary_file is None


async def test_load_clone(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    original = new_configuration(ingest=True)
    original_id = original.configuration_id
    original.write_summary(flavour="F")
    actor_fps.configuration = original

    get_paths = AsyncMock()
    monkeypatch.setattr(BaseConfiguration, "get_paths", get_paths)

    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_succeed
    assert "Cloning configuration" in replies_text(actor)
    create_async.assert_not_called()
    get_paths.assert_not_called()

    cloned = actor_fps.configuration
    assert cloned is not original
    assert cloned.is_cloned is True
    assert cloned.cloned_from == original_id
    assert cloned.configuration_id is not None
    assert cloned.configuration_id != original_id
    assert cloned.write_summary_parquet is None

    assert get_keyword(actor, "configuration_loaded")[0].split(",")[-1] == "T"

    path = Configuration._get_summary_file_path(cloned.configuration_id, "APO", "")
    summary = yanny(path)
    assert int(summary["cloned_from"]) == original_id

    # The confSummaryF file has been copied.
    path_F = Configuration._get_summary_file_path(cloned.configuration_id, "APO", "F")
    summary_F = yanny(path_F)
    assert int(summary_F["configuration_id"]) == cloned.configuration_id
    assert int(summary_F["cloned_from"]) == original_id


async def test_load_no_clone(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    new_configuration,
):
    original = new_configuration(ingest=True)
    actor_fps.configuration = original

    command = await run(
        actor,
        f"configuration load --no-generate-paths --no-clone {DESIGN_ID}",
    )

    assert command.status.did_succeed
    create_async.assert_called_once()
    assert actor_fps.configuration.is_cloned is False


async def test_load_reissue(actor, actor_fps: ActorMockFPS, new_configuration):
    command = await run(actor, "configuration load --reissue")
    assert command.status.did_fail
    assert "No configuration loaded" in replies_text(actor)

    actor_fps.configuration = new_configuration()
    actor_fps.configuration.configuration_id = 1234

    command = await run(actor, "configuration load --reissue 21636")
    assert command.status.did_fail
    assert "Mismatch between loaded and provided design IDs" in replies_text(actor)

    actor.mock_replies.clear()
    command = await run(actor, f"configuration load --reissue {DESIGN_ID}")
    assert command.status.did_succeed

    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert loaded[:3] == ["1234", str(DESIGN_ID), str(FIELD_ID)]

    # Nothing else is done.
    assert actor.sent_commands == []


async def test_load_reload(actor, actor_fps: ActorMockFPS, new_configuration):
    command = await run(actor, "configuration load --reload")
    assert command.status.did_fail
    assert "No configuration found" in replies_text(actor)

    original = new_configuration(ingest=True)
    original.to_destination = {}
    original_id = original.configuration_id
    actor_fps.configuration = original

    command = await run(actor, "configuration load --reload")
    assert command.status.did_succeed

    assert actor_fps.configuration is original
    assert original.configuration_id is not None
    assert original.configuration_id != original_id
    assert original.ingested


async def test_load_from_preloaded(actor, actor_fps: ActorMockFPS, new_configuration):
    command = await run(actor, "configuration load --from-preloaded")
    assert command.status.did_fail
    assert "No preloaded configuration available" in replies_text(actor)

    preloaded = new_configuration()
    preloaded.to_destination = {}
    actor_fps._preloaded_configuration = preloaded

    command = await run(actor, "configuration load --from-preloaded")
    assert command.status.did_succeed

    assert actor_fps.configuration is preloaded
    assert actor_fps._preloaded_configuration is None
    assert preloaded.ingested


async def test_load_from_positions(actor, actor_fps: ActorMockFPS):
    command = await run(
        actor, "configuration load --from-positions --no-ingest --execute"
    )

    assert command.status.did_succeed

    configuration = actor_fps.configuration
    assert isinstance(configuration, ManualConfiguration)
    assert configuration.configuration_id == -999
    assert configuration.to_destination is None

    # Not executed for a configuration from positions.
    actor_fps.trajectory_mock.assert_not_called()
    assert ("jaeger", "configuration execute") not in actor.sent_commands

    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert loaded[:6] == ["-999", "-999", "-999", "-999.0", "-999.0", "0"]


async def test_load_execute(actor, actor_fps: ActorMockFPS, create_async):
    command = await run(actor, f"configuration load --execute {DESIGN_ID}")

    assert command.status.did_succeed
    assert ("jaeger", "configuration execute") in actor.sent_commands

    configuration = actor_fps.configuration
    assert configuration is not None and configuration.executed

    actor_fps.trajectory_mock.assert_awaited_once()
    assert actor_fps.trajectory_mock.call_args.args[0] is configuration.from_destination


async def test_load_snapshot_background(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    """The command and the trajectory do not wait for the snapshot."""

    release = asyncio.Event()

    async def save_snapshot(self):
        await release.wait()
        return "/tmp/snapshot.pdf"

    monkeypatch.setattr(BaseConfiguration, "save_snapshot", save_snapshot)

    command = await run(actor, f"configuration load --execute {DESIGN_ID}")

    assert command.status.did_succeed
    actor_fps.trajectory_mock.assert_awaited_once()
    assert get_keyword(actor, "configuration_snapshot") == []
    assert len(cmd_mod._SNAPSHOT_TASKS) == 1

    release.set()
    await asyncio.gather(*cmd_mod._SNAPSHOT_TASKS)
    await asyncio.sleep(0)

    assert get_keyword(actor, "configuration_snapshot") == ["/tmp/snapshot.pdf"]
    assert len(cmd_mod._SNAPSHOT_TASKS) == 0


async def test_load_snapshot_fails(
    actor,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        BaseConfiguration,
        "save_snapshot",
        AsyncMock(side_effect=RuntimeError("cannot plot")),
    )

    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_succeed
    assert get_keyword(actor, "configuration_snapshot") == []
    assert "Failed saving configuration snapshot: cannot plot" in replies_text(actor)


async def test_load_execute_fails(actor, actor_fps: ActorMockFPS, create_async):
    actor_fps.trajectory_mock.side_effect = TrajectoryError("collision")

    command = await run(actor, f"configuration load --execute {DESIGN_ID}")

    assert command.status.did_fail


# --- configuration reload / clone --------------------------------------------------


async def test_reload(actor, actor_fps: ActorMockFPS, create_async, new_configuration):
    command = await run(actor, "configuration reload")
    assert command.status.did_fail
    assert "There is no configuration currently loaded" in replies_text(actor)

    original = new_configuration(ingest=True)
    actor_fps.configuration = original

    command = await run(actor, "configuration reload")
    assert command.status.did_succeed

    # A new design has been loaded without cloning.
    create_async.assert_called_once()
    assert create_async.call_args.args[0] == DESIGN_ID
    assert actor_fps.configuration is not original
    assert actor_fps.configuration.is_cloned is False
    assert actor_fps.configuration.configuration_id != original.configuration_id


async def test_clone(actor, actor_fps: ActorMockFPS, new_configuration):
    command = await run(actor, "configuration clone")
    assert command.status.did_fail

    original = new_configuration(ingest=True)
    actor_fps.configuration = original

    command = await run(actor, "configuration clone")
    assert command.status.did_succeed

    cloned = actor_fps.configuration
    assert cloned.is_cloned and cloned.cloned_from == original.configuration_id
    assert cloned.ingested

    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert int(loaded[0]) == cloned.configuration_id

    assert cloned.configuration_id is not None
    path = Configuration._get_summary_file_path(cloned.configuration_id, "APO", "")
    assert int(yanny(path)["cloned_from"]) == original.configuration_id


# --- configuration preload ---------------------------------------------------------


async def test_preload(actor, actor_fps: ActorMockFPS, create_async, queue):
    queue.appendQueue(DESIGN_ID)

    command = await run(
        actor,
        "configuration preload --no-write-parquet --assign-skies",
    )

    assert command.status.did_succeed

    preloaded = actor_fps._preloaded_configuration
    assert isinstance(preloaded, Configuration)
    assert preloaded.design_id == DESIGN_ID
    assert preloaded.write_summary_parquet is False
    assert preloaded.assign_skies is True
    assert preloaded.from_destination is not None  # Paths are calculated.
    assert preloaded.configuration_id is None

    assert actor_fps.configuration is None
    assert get_keyword(actor, "design_preloaded") == [str(DESIGN_ID)]
    assert get_keyword(actor, "preloaded_is_cloned") == ["F"]
    assert "Preloading design" in replies_text(actor)

    # The queue is not popped.
    assert queue.select().first().position == 1


async def _fake_offset_paths(self):
    """Sets an offset trajectory that starts at the current positions."""

    await self.get_paths()
    self.offset_trajectory = folded_trajectory(self.fps)
    return True


@pytest.mark.parametrize("flag", ["", "--no-offset-trajectory "])
async def test_preload_offset(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
):
    monkeypatch.setattr(Configuration, "get_offset_paths", _fake_offset_paths)

    command = await run(actor, f"configuration preload {flag}{DESIGN_ID}")
    assert command.status.did_succeed

    preloaded = actor_fps._preloaded_configuration
    assert preloaded is not None
    assert preloaded.from_destination is not None
    assert (preloaded.offset_trajectory is None) is bool(flag)

    assert get_keyword(actor, "preloaded_is_offset") == ["F" if flag else "T"]


async def test_load_does_not_use_offset(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    get_offset_paths = AsyncMock()
    monkeypatch.setattr(Configuration, "get_offset_paths", get_offset_paths)

    command = await run(actor, f"configuration load {DESIGN_ID}")

    assert command.status.did_succeed
    get_offset_paths.assert_not_called()


async def test_preload_make_active(actor, actor_fps: ActorMockFPS, create_async):
    command = await run(actor, f"configuration preload --make-active {DESIGN_ID}")

    assert command.status.did_succeed
    assert ("jaeger", "configuration load --from-preloaded") in actor.sent_commands

    assert actor_fps._preloaded_configuration is None
    assert actor_fps.configuration is not None
    assert actor_fps.configuration.ingested


async def test_preload_make_active_fails(
    actor,
    actor_fps: ActorMockFPS,
    create_async,
    monkeypatch: pytest.MonkeyPatch,
):
    def raise_error(*args, **kwargs):
        raise JaegerError("database error")

    monkeypatch.setattr(BaseConfiguration, "write_to_database", raise_error)

    command = await run(actor, f"configuration preload --make-active {DESIGN_ID}")

    assert command.status.did_fail
    assert "Failed making the preloaded configuration active" in replies_text(actor)


async def test_preload_fails(actor, actor_fps: ActorMockFPS, create_async, queue):
    command = await run(actor, "configuration preload")

    assert command.status.did_fail
    assert actor_fps._preloaded_configuration is None


async def test_preload_clear(actor, actor_fps: ActorMockFPS, new_configuration):
    actor_fps._preloaded_configuration = new_configuration()

    command = await run(actor, "configuration preload --clear")

    assert command.status.did_succeed
    assert actor_fps._preloaded_configuration is None
    assert get_keyword(actor, "design_preloaded") == ["-999"]


# --- configuration execute ---------------------------------------------------------


async def test_execute_no_configuration(actor, actor_fps: ActorMockFPS):
    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    assert "A configuration must first be loaded" in replies_text(actor)


async def test_execute_stored_trajectory(actor, actor_fps: ActorMockFPS):
    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.from_destination = folded_trajectory(actor_fps)
    actor_fps.configuration = configuration

    command = await run(actor, "configuration execute")

    assert command.status.did_succeed
    assert "Using stored trajectory (from destination)" in replies_text(actor)

    actor_fps.trajectory_mock.assert_awaited_once()
    assert actor_fps.trajectory_mock.call_args.args[0] is configuration.from_destination
    assert configuration.executed is True


@pytest.mark.parametrize("name", ["execute", "reverse"])
async def test_stored_trajectory_speed(actor, actor_fps: ActorMockFPS, name: str):
    """Changing the speed affects trajectories that have already been generated."""

    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    delay = config["kaiju"]["path_delay"]
    trajectory = folded_trajectory(actor_fps)
    for arms in trajectory.values():
        for points in arms.values():
            points[0][1], points[1][1] = delay, delay + 1.0

    configuration.from_destination = trajectory
    configuration.to_destination = trajectory
    configuration.trajectory_speed = config["kaiju"]["speed"]
    configuration.executed = name == "reverse"
    actor_fps.configuration = configuration

    # Prevent reverse from finishing early.
    actor_fps.is_folded = AsyncMock(return_value=False)

    set_trajectory_speed(config["kaiju"]["speed"] / 4)

    command = await run(actor, f"configuration {name}")
    assert command.status.did_succeed

    actor_fps.trajectory_mock.assert_awaited_once()
    for arms in actor_fps.trajectory_mock.call_args.args[0].values():
        for points in arms.values():
            assert [point[1] for point in points] == pytest.approx([delay, delay + 4])


@pytest.fixture()
def offset_configuration(actor_fps: ActorMockFPS):
    """A configuration with an offset trajectory and the robots deployed."""

    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.from_destination = folded_trajectory(actor_fps)

    for positioner in actor_fps.values():
        positioner.alpha, positioner.beta = 100.0, 150.0

    configuration.offset_trajectory = folded_trajectory(actor_fps)
    actor_fps.configuration = configuration

    yield configuration


async def test_execute_offset(actor, actor_fps: ActorMockFPS, offset_configuration):
    command = await run(actor, "configuration execute")

    assert command.status.did_succeed
    assert "Using stored offset trajectory" in replies_text(actor)

    trajectory = actor_fps.trajectory_mock.call_args.args[0]
    assert trajectory is offset_configuration.offset_trajectory
    assert offset_configuration.executed is True


async def test_execute_offset_folded(
    actor,
    actor_fps: ActorMockFPS,
    offset_configuration,
):
    """If the robots have been folded, executes the normal trajectory."""

    actor_fps.fold()

    command = await run(actor, "configuration execute")

    assert command.status.did_succeed
    trajectory = actor_fps.trajectory_mock.call_args.args[0]
    assert trajectory is offset_configuration.from_destination


async def test_execute_offset_robots_moved(
    actor,
    actor_fps: ActorMockFPS,
    offset_configuration,
):
    next(iter(actor_fps.values())).alpha = 120.0

    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    assert "The robots have moved" in replies_text(actor)
    actor_fps.trajectory_mock.assert_not_called()
    assert offset_configuration.executed is False


async def test_execute_invalid_trajectory(actor, actor_fps: ActorMockFPS):
    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    trajectory = folded_trajectory(actor_fps)
    trajectory[next(iter(trajectory))]["alpha"][0][0] += (
        20  # Does not start at the current position.
    )
    configuration.from_destination = trajectory
    actor_fps.configuration = configuration

    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    assert "Trajectory validation failed" in replies_text(actor)
    actor_fps.trajectory_mock.assert_not_called()
    assert configuration.executed is False


async def test_execute_calculate_trajectory(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
):
    configuration = new_configuration()
    actor_fps.configuration = configuration

    command = await run(actor, "configuration execute")

    assert command.status.did_succeed
    assert "Calculating trajectory" in replies_text(actor)
    assert configuration.from_destination is not None
    assert configuration.executed is True


async def test_execute_calculate_trajectory_fails(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    configuration = new_configuration()
    actor_fps.configuration = configuration

    monkeypatch.setattr(
        configuration,
        "get_paths",
        AsyncMock(side_effect=TrajectoryError("deadlocked")),
    )

    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    assert "Failed getting trajectory: deadlocked" in replies_text(actor)
    actor_fps.trajectory_mock.assert_not_called()


async def test_execute_trajectory_fails(actor, actor_fps: ActorMockFPS):
    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.from_destination = folded_trajectory(actor_fps)
    actor_fps.configuration = configuration

    actor_fps.trajectory_mock.side_effect = TrajectoryError("collision")

    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    assert "Trajectory failed with error: collision" in replies_text(actor)
    assert configuration.executed is False


async def test_execute_locked(actor, actor_fps: ActorMockFPS):
    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.from_destination = folded_trajectory(actor_fps)
    actor_fps.configuration = configuration
    actor_fps._locked = True

    command = await run(actor, "configuration execute")

    assert command.status.did_fail
    actor_fps.trajectory_mock.assert_not_called()


async def test_execute_dithered(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    parent = new_configuration()
    dithered = DitheredConfiguration(parent, 2.0, fps=actor_fps)
    actor_fps.configuration = dithered

    # Without a stored trajectory, the paths are calculated.
    command = await run(actor, "configuration execute")
    assert command.status.did_succeed
    assert dithered.to_destination is not None
    assert actor_fps.trajectory_mock.call_args.args[0] is dithered.to_destination
    assert dithered.executed

    # With a stored trajectory, it is used.
    get_paths = AsyncMock()
    monkeypatch.setattr(dithered, "get_paths", get_paths)

    command = await run(actor, "configuration execute")
    assert command.status.did_succeed
    assert "Using stored trajectory (to destination)" in replies_text(actor)
    get_paths.assert_not_called()


# --- configuration reverse ---------------------------------------------------------


@pytest.fixture()
def executed_configuration(actor_fps: ActorMockFPS):
    """A manual configuration that has been executed."""

    actor_fps.randomise()

    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.to_destination = folded_trajectory(actor_fps, to_folded=True)
    configuration.executed = True

    actor_fps.configuration = configuration

    yield configuration


async def test_reverse(actor, actor_fps: ActorMockFPS, executed_configuration):
    command = await run(actor, "configuration reverse")

    assert command.status.did_succeed

    actor_fps.trajectory_mock.assert_awaited_once()
    trajectory = actor_fps.trajectory_mock.call_args.args[0]
    assert trajectory is executed_configuration.to_destination


async def test_reverse_already_folded(actor, actor_fps: ActorMockFPS):
    command = await run(actor, "configuration reverse")

    assert command.status.did_succeed
    assert "Already folded" in replies_text(actor)
    actor_fps.trajectory_mock.assert_not_called()


async def test_reverse_locked(actor, actor_fps: ActorMockFPS):
    actor_fps._locked = True

    command = await run(actor, "configuration reverse")

    assert command.status.did_fail
    assert "The FPS is locked" in replies_text(actor)


async def test_reverse_no_configuration(actor, actor_fps: ActorMockFPS):
    actor_fps.randomise()

    command = await run(actor, "configuration reverse")

    assert command.status.did_fail
    assert "A configuration must first be loaded" in replies_text(actor)


async def test_reverse_not_executed(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
):
    executed_configuration.executed = False

    command = await run(actor, "configuration reverse")

    assert command.status.did_fail
    assert "Try unwinding" in replies_text(actor)


async def test_reverse_no_to_destination(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
):
    executed_configuration.to_destination = None

    command = await run(actor, "configuration reverse")

    assert command.status.did_fail
    assert "does not have a to_destination path" in replies_text(actor)


async def test_reverse_previous_configuration(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
):
    # A new configuration that has not been executed.
    new = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    actor_fps.configuration = new

    command = await run(actor, "configuration reverse")

    assert command.status.did_succeed
    assert "Using previous configuration reverse path" in replies_text(actor)

    trajectory = actor_fps.trajectory_mock.call_args.args[0]
    assert trajectory is executed_configuration.to_destination


async def test_reverse_trajectory_fails(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
):
    actor_fps.trajectory_mock.side_effect = TrajectoryError("collision")

    command = await run(actor, "configuration reverse")

    assert command.status.did_fail
    assert "Trajectory failed with error: collision" in replies_text(actor)


async def test_reverse_explode(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    disabled_pid, other_pid = list(actor_fps)[:2]
    actor_fps[disabled_pid].disabled = True

    explode_path = {"explode": True}
    explode = AsyncMock(return_value=explode_path)
    monkeypatch.setattr(cmd_mod, "kaiju_explode", explode)

    command = await run(actor, "configuration reverse --explode")

    assert command.status.did_succeed

    explode.assert_awaited_once()
    assert explode.call_args.args[1] == 5.0
    assert explode.call_args.kwargs["disabled"] == [disabled_pid]

    # First the explode trajectory, then the reverse trajectory.
    calls = actor_fps.trajectory_mock.call_args_list
    assert len(calls) == 2
    assert calls[0].args[0] is explode_path
    assert calls[1].args[0] is executed_configuration.to_destination

    # The robots are sent to the initial point of the reverse trajectory.
    actor_fps.goto_mock.assert_awaited_once()
    new_positions = actor_fps.goto_mock.call_args.args[0]
    assert len(new_positions) == len(actor_fps)
    positioner = actor_fps[other_pid]
    assert new_positions[other_pid] == (positioner.alpha, positioner.beta)


async def test_reverse_explode_fails(
    actor,
    actor_fps: ActorMockFPS,
    executed_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    explode = AsyncMock(side_effect=JaegerError("cannot explode"))
    monkeypatch.setattr(cmd_mod, "kaiju_explode", explode)

    command = await run(actor, "configuration reverse --explode")

    assert command.status.did_fail
    assert "Failed preparing to send reverse trajectory" in replies_text(actor)
    actor_fps.trajectory_mock.assert_not_called()


async def test_reverse_dithered(actor, actor_fps: ActorMockFPS, new_configuration):
    actor_fps.randomise()

    parent = new_configuration()
    parent.configuration_id = 1234

    dithered = DitheredConfiguration(parent, 2.0, fps=actor_fps)
    dithered.from_destination = folded_trajectory(actor_fps, to_folded=True)
    dithered.executed = True
    actor_fps.configuration = dithered

    command = await run(actor, "configuration reverse")

    assert command.status.did_succeed
    assert actor_fps.trajectory_mock.call_args.args[0] is dithered.from_destination

    # The parent configuration is restored.
    assert actor_fps.configuration is parent
    assert "Restoring parent configuration" in replies_text(actor)
    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert loaded[0] == "1234"


# --- configuration dither ----------------------------------------------------------


@pytest.mark.parametrize("epoch", ["inherit", "now", "2460000.5"])
async def test_dither(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    epoch: str,
):
    parent = new_configuration(ingest=True)
    actor_fps.configuration = parent

    command = await run(actor, f"configuration dither 2 --epoch {epoch}")

    assert command.status.did_succeed

    dithered = actor_fps.configuration
    assert isinstance(dithered, DitheredConfiguration)
    assert dithered.parent_configuration is parent
    assert dithered.radius == 2.0
    assert dithered.executed is True
    assert dithered.configuration_id is not None and dithered.ingested

    if epoch == "inherit":
        assert dithered.epoch == parent.epoch
    elif epoch == "now":
        assert dithered.epoch != parent.epoch
    else:
        assert dithered.epoch == 2460000.5

    assert ("jaeger", "configuration execute") in actor.sent_commands
    assert actor_fps.trajectory_mock.call_args.args[0] is dithered.to_destination

    path = Configuration._get_summary_file_path(dithered.configuration_id, "APO", "")
    summary = yanny(path)
    assert int(summary["is_dithered"]) == 1
    assert int(summary["parent_configuration"]) == parent.configuration_id
    assert float(summary["dither_radius"]) == 2.0


async def test_dither_dithered(actor, actor_fps: ActorMockFPS, new_configuration):
    parent = new_configuration(ingest=True)
    actor_fps.configuration = DitheredConfiguration(parent, 1.0, fps=actor_fps)

    command = await run(actor, "configuration dither 3")

    assert command.status.did_succeed

    # The new dither is based on the original parent configuration.
    dithered = actor_fps.configuration
    assert isinstance(dithered, DitheredConfiguration)
    assert dithered.parent_configuration is parent


async def test_dither_no_configuration(actor):
    command = await run(actor, "configuration dither 3")

    assert command.status.did_fail
    assert "A configuration must first be loaded" in replies_text(actor)


async def test_dither_execute_fails(actor, actor_fps: ActorMockFPS, new_configuration):
    parent = new_configuration(ingest=True)
    actor_fps.configuration = parent

    actor_fps.trajectory_mock.side_effect = TrajectoryError("collision")

    command = await run(actor, "configuration dither 2")

    assert command.status.did_fail
    assert actor_fps.configuration.executed is False


# --- configuration slew ------------------------------------------------------------


async def test_slew_apo(actor, actor_fps: ActorMockFPS, new_configuration):
    configuration = new_configuration()
    actor_fps.configuration = configuration

    command = await run(actor, "configuration slew")
    assert command.status.did_succeed

    assert configuration.design is not None
    field = configuration.design.field
    target, cmd_string = actor.sent_commands[-1]
    assert target == "tcc"
    assert cmd_string == (
        f"track {field.racen}, {field.deccen} icrs /rottype=object "
        f"/rotang={field.position_angle:g} /rotwrap=mid"
    )

    command = await run(actor, "configuration slew 45")
    assert command.status.did_succeed
    assert "/rotang=45 " in actor.sent_commands[-1][1]


async def test_slew_lco(actor, actor_fps: ActorMockFPS, new_configuration):
    actor_fps.observatory = "LCO"

    configuration = new_configuration()
    actor_fps.configuration = configuration

    command = await run(actor, "configuration slew 10.5")
    assert command.status.did_succeed

    assert configuration.design is not None
    field = configuration.design.field
    assert actor.sent_commands[-1] == (
        "lcotcc",
        f"target {field.racen}, {field.deccen} /posAngle=10.500",
    )


async def test_slew_fails(actor, actor_fps: ActorMockFPS, new_configuration):
    command = await run(actor, "configuration slew")
    assert command.status.did_fail
    assert "Configuration not loaded" in replies_text(actor)

    parent = new_configuration()
    actor_fps.configuration = DitheredConfiguration(parent, 1.0, fps=actor_fps)
    command = await run(actor, "configuration slew")
    assert command.status.did_fail
    assert "Cannot slew to a dithered configuration" in replies_text(actor)

    actor_fps.configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    command = await run(actor, "configuration slew")
    assert command.status.did_fail
    assert "does not have a design" in replies_text(actor)

    actor_fps.configuration = parent
    actor.remote_replies["tcc track"] = remote_command(did_fail=True)
    command = await run(actor, "configuration slew")
    assert command.status.did_fail
    assert "Failed slewing to field" in replies_text(actor)


# --- configuration random ----------------------------------------------------------


@pytest.fixture()
def random_configuration(actor_fps: ActorMockFPS, monkeypatch: pytest.MonkeyPatch):
    """Replaces `.create_random_configuration` with a fast mock."""

    configuration = ManualConfiguration.create_from_positions(
        "APO",
        actor_fps.get_positions_dict(),
        fps=actor_fps,
    )
    configuration.from_destination = folded_trajectory(actor_fps)

    mock = AsyncMock(return_value=configuration)
    monkeypatch.setattr(cmd_mod, "create_random_configuration", mock)

    yield mock


async def test_random(actor, actor_fps: ActorMockFPS, random_configuration):
    command = await run(
        actor,
        "configuration random --uniform 0,360,90,180 --collision-buffer 2.0 "
        "--max-retries 3 --sea-anemone 42",
    )

    assert command.status.did_succeed

    kwargs = random_configuration.call_args.kwargs
    assert kwargs["seed"] == 42
    assert kwargs["uniform"] == (0.0, 360.0, 90.0, 180.0)
    assert kwargs["safe"] is True
    assert kwargs["collision_buffer"] == 2.0
    assert kwargs["max_retries"] == 3
    assert kwargs["sea_anemone"] is True

    configuration = random_configuration.return_value
    assert actor_fps.configuration is configuration
    assert configuration.executed is True
    assert actor_fps.trajectory_mock.call_args.args[0] is configuration.from_destination


async def test_random_no_send_trajectory(
    actor,
    actor_fps: ActorMockFPS,
    random_configuration,
):
    command = await run(actor, "configuration random --danger --no-send-trajectory")

    assert command.status.did_succeed
    assert random_configuration.call_args.kwargs["safe"] is False
    assert random_configuration.call_args.kwargs["uniform"] is None

    assert actor_fps.configuration is random_configuration.return_value
    assert actor_fps.configuration.executed is False
    actor_fps.trajectory_mock.assert_not_called()


async def test_random_not_folded(actor, actor_fps: ActorMockFPS, random_configuration):
    actor_fps.randomise()

    command = await run(actor, "configuration random")

    assert command.status.did_fail
    assert "Not all the positioners are folded" in replies_text(actor)
    random_configuration.assert_not_called()


async def test_random_no_positioners(
    actor,
    actor_fps: ActorMockFPS,
    random_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        actor_fps,
        "get_positions",
        lambda **kwargs: numpy.zeros((0, 3)),
    )

    command = await run(actor, "configuration random")

    assert command.status.did_fail
    assert "No positioners connected" in replies_text(actor)


async def test_random_bad_uniform(actor, random_configuration):
    command = await run(actor, "configuration random --uniform a,b")

    assert command.status.did_fail
    assert "Failed calculating uniform ranges" in replies_text(actor)
    random_configuration.assert_not_called()


async def test_random_fails(actor, actor_fps: ActorMockFPS, random_configuration):
    random_configuration.side_effect = JaegerError("Decollision failed")

    command = await run(actor, "configuration random")

    assert command.status.did_fail
    assert "jaeger random failed: Decollision failed" in replies_text(actor)
    assert actor_fps.configuration is None


async def test_random_trajectory_fails(
    actor,
    actor_fps: ActorMockFPS,
    random_configuration,
):
    actor_fps.trajectory_mock.side_effect = TrajectoryError("collision")

    command = await run(actor, "configuration random")

    assert command.status.did_fail
    assert "Trajectory failed with error: collision" in replies_text(actor)
    assert random_configuration.return_value.executed is False


async def test_random_locked(actor, actor_fps: ActorMockFPS, random_configuration):
    actor_fps._locked = True

    command = await run(actor, "configuration random")

    assert command.status.did_fail
    actor_fps.trajectory_mock.assert_not_called()


# --- configuration fake-field ------------------------------------------------------


async def test_fake_field(actor):
    command = await run(actor, "configuration fake-field 10.5 -20 45")

    assert command.status.did_succeed

    loaded = get_keyword(actor, "configuration_loaded")[0].split(",")
    assert loaded[:6] == ["-999", "-999", "-999", "10.5", "-20.0", "45.0"]


# --- configuration describe --------------------------------------------------------


def parse_reply(reply: str):
    """Parses the body of a reply with the parser that the Tron clients use."""

    parser: Any = ActorReplyParser()
    return parser.parse(f"1 1 i {reply}").keywords[0].values


@pytest.mark.parametrize("debug", [False, True])
async def test_describe(actor, actor_fps: ActorMockFPS, new_configuration, debug: bool):
    configuration = new_configuration(ingest=True)
    actor_fps._configuration = configuration

    flag = " --debug" if debug else ""
    command = await run(actor, f"configuration describe{flag}")
    assert command.status.did_succeed

    replies = [
        reply
        for reply in actor.mock_replies
        if "configuration_header" in reply or "configuration_fibermap" in reply
    ]
    assert len(replies) == 1501
    assert {reply.flag for reply in replies} == {"d" if debug else "i"}

    schema = actor.model.schema["properties"]
    header, fibermap = configuration.get_summary_data()

    # The header is output once, before the fibermap.
    header_values = parse_reply(f"k={replies[0]['configuration_header']}")
    header_titles = [item["title"] for item in schema["configuration_header"]["items"]]
    assert header_titles == list(header)
    assert len(header_values) == len(header)
    assert int(header_values[0]) == configuration.configuration_id
    assert header_values[header_titles.index("instruments")] == "BOSS APOGEE"

    # The columns match the schema, with mag expanded.
    titles = [item["title"] for item in schema["configuration_fibermap"]["items"]]
    columns: list[str] = []
    for column in fibermap.colnames:
        columns += [f"mag_{b}" for b in "ugriz"] if column == "mag" else [column]
    assert titles == columns

    # Check an assigned row and one without a target, which has empty strings.
    for assigned in [0, 1]:
        idx = int(numpy.where(fibermap["assigned"] == assigned)[0][0])
        values = parse_reply(f"k={replies[idx + 1]['configuration_fibermap']}")
        assert len(values) == len(titles)

        row = dict(zip(titles, values))
        assert int(row["positionerId"]) == fibermap["positionerId"][idx]
        assert row["holeId"] == fibermap["holeId"][idx]
        assert row["firstcarton"] == fibermap["firstcarton"][idx]
        assert int(row["catalogid"]) == fibermap["catalogid"][idx]
        assert float(row["ra"]) == fibermap["ra"][idx]
        assert float(row["mag_g"]) == pytest.approx(fibermap["mag"][idx][1])


async def test_describe_json(actor, actor_fps: ActorMockFPS, new_configuration):
    configuration = new_configuration(ingest=True)
    configuration.extra_summary_data = {"robostrategy_run": "it's a test"}
    actor_fps._configuration = configuration

    command = await run(actor, "configuration describe --json --debug")
    assert command.status.did_succeed

    assert get_keyword(actor, "configuration_fibermap") == []
    replies = [reply for reply in actor.mock_replies if "configuration_json" in reply]
    assert len(replies) == 1
    assert replies[0].flag == "d"

    # The string is recovered by the Tron parser as a single, valid JSON value.
    values = parse_reply(f"k={replies[0]['configuration_json']}")
    assert len(values) == 1
    data = json.loads(values[0])
    assert values[0] == json.dumps(data, separators=(",", ":")).replace("'", "\\u0027")

    header, fibermap = configuration.get_summary_data()
    assert list(data["header"]) == list(header)
    assert data["header"]["robostrategy_run"] == "it's a test"
    assert list(data["fibermap"]) == fibermap.colnames
    assert data["fibermap"]["holeId"] == fibermap["holeId"].tolist()
    assert data["fibermap"]["ra"] == fibermap["ra"].tolist()
    numpy.testing.assert_allclose(data["fibermap"]["mag"], fibermap["mag"], rtol=1e-6)


@pytest.mark.parametrize("flags", ["--save", "--json --save --debug"])
async def test_describe_save(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    flags: str,
):
    monkeypatch.setitem(config["fps"], "configuration_json_path", str(tmp_path))

    configuration = new_configuration(ingest=True)
    actor_fps._configuration = configuration
    header, fibermap = configuration.get_summary_data()

    mjd_path = tmp_path / str(header["MJD"])
    path = mjd_path / f"configuration-{configuration.configuration_id}.json"

    # An existing file is replaced.
    mjd_path.mkdir()
    path.write_text("old")

    command = await run(actor, f"configuration describe {flags}")
    assert command.status.did_succeed

    # Only the path is output.
    assert get_keyword(actor, "configuration_json_file") == [str(path)]
    assert get_keyword(actor, "configuration_json") == []
    assert get_keyword(actor, "configuration_header") == []
    assert get_keyword(actor, "configuration_fibermap") == []

    reply = next(rr for rr in actor.mock_replies if "configuration_json_file" in rr)
    assert reply.flag == ("d" if "--debug" in flags else "i")

    data = json.loads(path.read_text())
    assert data["header"]["configuration_id"] == configuration.configuration_id
    assert data["fibermap"]["holeId"] == fibermap["holeId"].tolist()

    assert list(mjd_path.iterdir()) == [path]


async def test_describe_save_concurrent(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    """Several clients can save the same configuration at the same time."""

    monkeypatch.setitem(config["fps"], "configuration_json_path", str(tmp_path))
    actor_fps._configuration = new_configuration(ingest=True)

    # Wait until both commands have written their temporary files before moving them.
    barrier = threading.Barrier(2, timeout=10)
    replace = pathlib.Path.replace

    def synced_replace(self, target):
        barrier.wait()
        return replace(self, target)

    monkeypatch.setattr(pathlib.Path, "replace", synced_replace)

    commands = await asyncio.gather(
        run(actor, "configuration describe --save"),
        run(actor, "configuration describe --save"),
    )
    assert all(command.status.did_succeed for command in commands)

    paths = get_keyword(actor, "configuration_json_file")
    assert len(paths) == 2 and paths[0] == paths[1]

    path = pathlib.Path(paths[0])
    assert len(json.loads(path.read_text())["fibermap"]["holeId"]) == 1500
    assert list(path.parent.iterdir()) == [path]


async def test_describe_save_fails(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    # The path is a file, so the directory cannot be created.
    not_dir = tmp_path / "file"
    not_dir.touch()
    monkeypatch.setitem(config["fps"], "configuration_json_path", str(not_dir))

    actor_fps._configuration = new_configuration(ingest=True)
    command = await run(actor, "configuration describe --save")

    assert command.status.did_fail
    assert "Failed saving configuration" in replies_text(actor)
    assert get_keyword(actor, "configuration_json_file") == []


async def test_describe_skies(
    actor,
    actor_fps: ActorMockFPS,
    new_configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    """The skies are assigned as in the summary file."""

    def assign_skies(fibermap, mask, carton):
        fibermap["firstcarton"][0] = carton
        return 1

    monkeypatch.setattr(configuration_mod, "assign_skies_to_fibermap", assign_skies)
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {"assign_skies": True, "skies_mask": "mask", "skies_carton": "sky"},
    )

    actor_fps._configuration = new_configuration(ingest=True)
    await run(actor, "configuration describe --json")

    data = json.loads(get_keyword(actor, "configuration_json")[0].strip("'"))
    assert data["fibermap"]["firstcarton"][0] == "sky"


async def test_describe_no_configuration(actor):
    command = await run(actor, "configuration describe")

    assert command.status.did_fail
    assert "A configuration must first be loaded" in replies_text(actor)


async def test_describe_not_ingested(actor, actor_fps: ActorMockFPS, new_configuration):
    actor_fps._configuration = new_configuration()
    command = await run(actor, "configuration describe")

    assert command.status.did_fail
    assert "has not been ingested" in replies_text(actor)


async def test_describe_fails(actor, actor_fps: ActorMockFPS, new_configuration):
    configuration = new_configuration(ingest=True)
    configuration.get_summary_data = MagicMock(side_effect=JaegerError("bad data"))
    actor_fps._configuration = configuration

    command = await run(actor, "configuration describe")

    assert command.status.did_fail
    assert "Failed describing configuration: bad data" in replies_text(actor)

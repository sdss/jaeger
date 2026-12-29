#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2018-09-11
# @Filename: conftest.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import pathlib
import socket
import urllib.request

from typing import TYPE_CHECKING, Any

import numpy
import pytest
import yaml
from pymodbus.server import ServerAsyncStop, StartAsyncTcpServer
from pymodbus.simulator import DataType, SimData, SimDevice

import clu.testing
from clu.testing import TestCommand
from sdsstools import read_yaml_file

from jaeger.fps import _FPS_INSTANCES
from jaeger.testing import MockFPS

from . import TEST_DATABASE


if TYPE_CHECKING:
    from sdssdb.connection import PeeweeDatabaseConnection


@pytest.fixture(scope="session")
def ieb_port():
    """Returns a free port for the mock IEB Modbus server.

    Using a free port instead of a fixed one allows running several test
    sessions concurrently.

    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def ieb_config_file(ieb_port: int, tmp_path_factory: pytest.TempPathFactory):
    """Writes a copy of the IEB test configuration that uses ``ieb_port``."""

    ieb_config = read_yaml_file(
        os.path.join(os.path.dirname(__file__), "data/ieb_test.yaml")
    )
    ieb_config["port"] = ieb_port

    path = tmp_path_factory.mktemp("ieb") / "ieb_test.yaml"
    with open(path, "w") as fd:
        yaml.dump(dict(ieb_config), fd)

    return str(path)


@pytest.fixture(scope="session")
def logs_dir(tmp_path_factory: pytest.TempPathFactory):
    """A temporary directory for the logs and files written during the tests."""

    return tmp_path_factory.mktemp("logs")


@pytest.fixture(autouse=True)
def setup_config(ieb_config_file: str, logs_dir: pathlib.Path):
    import jaeger
    from jaeger import config

    TEST_CONFIG_FILE = os.path.join(os.path.dirname(__file__), "data/virtual_fps.yaml")

    config["safe_mode"] = False
    config["ieb"]["config"] = ieb_config_file
    config["fps"]["start_pollers"] = True
    config["fps"]["use_lock"] = False
    config["fps"]["disabled_state_file"] = None

    # Redirect all the files written by jaeger to a temporary directory.
    for section, subsection in [
        ("actor", "log_dir"),
        ("fps", "snapshot_path"),
        ("fps", "configuration_snapshot_path"),
        ("fps", "configuration_json_path"),
        ("fps", "robot_grid_dumps"),
        ("positioner", "trajectory_dump_path"),
        ("fvc", "log_dir"),
    ]:
        config[section][subsection] = str(logs_dir / section / subsection)

    # Remove the speed set by other tests.
    config["kaiju"].pop("speed_override", None)

    # Disable logging to file.
    if jaeger.log.fh:
        jaeger.log.removeHandler(jaeger.log.fh)
    if jaeger.can_log.fh:
        jaeger.can_log.removeHandler(jaeger.can_log.fh)

    yield TEST_CONFIG_FILE


@pytest.fixture(scope="session", autouse=True)
def download_fcam_data():
    """Download large fcam files needed for testing."""

    BASE_URL = "https://data.sdss5.org/resources/target/mocks/samples/"
    FILES = [
        "fcam/60428/fimg-fvc1n-0027.fits",
        "fcam/60428/proc-fimg-fvc1n-0027.fits",
        "fcam/calib/medComb.fits",
        "too_60431.parquet",
    ]

    for fname in FILES:
        outpath = os.path.join(os.path.dirname(__file__), "data", fname)
        if os.path.exists(outpath):
            continue

        os.makedirs(os.path.dirname(outpath), exist_ok=True)

        url = f"{BASE_URL}/{fname}"

        # Download to a temporary file and rename it, so that other pytest-xdist
        # workers never read a partially downloaded file.
        tmp_path = f"{outpath}.{os.getpid()}.tmp"
        urllib.request.urlretrieve(url, tmp_path)
        os.replace(tmp_path, outpath)


@pytest.fixture()
def test_config(setup_config):
    """Yield the test configuration as a dictionary."""

    yield read_yaml_file(setup_config)


@pytest.fixture()
async def ieb_server(ieb_port: int):
    # Non-shared blocks: (coils, discrete inputs, holding registers, input registers).
    # Addresses are zero-based, identical to the request addresses.
    device = SimDevice(
        id=0,
        simdata=(
            [SimData(512, count=100, values=False, datatype=DataType.BITS)],
            [SimData(0, count=100, values=False, datatype=DataType.BITS)],
            [SimData(512, count=100, values=0, datatype=DataType.REGISTERS)],
            [SimData(0, count=100, values=0, datatype=DataType.REGISTERS)],
        ),
    )

    task = asyncio.create_task(
        StartAsyncTcpServer(device, address=("127.0.0.1", ieb_port))
    )

    yield

    await ServerAsyncStop()

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.fixture()
async def vfps(ieb_server, monkeypatch):
    """Sets up the virtual FPS."""

    import jaeger
    from jaeger.can import JaegerCAN
    from jaeger.testing import VirtualFPS

    # Make initialisation faster.
    monkeypatch.setitem(jaeger.config["fps"], "initialise_timeouts", 0.05)

    # The low temperature handler may change the motor speed in the global
    # configuration. Make sure it is restored after the test.
    monkeypatch.setitem(
        jaeger.config["positioner"],
        "motor_speed",
        jaeger.config["positioner"]["motor_speed"],
    )

    # Do not wait for the fixed delays after stopping trajectories, between
    # trajectory status checks, or for virtual positioners to complete their
    # moves. Long delays (e.g., the low temperature checks) are not modified.
    patch_sleep(
        monkeypatch,
        "jaeger.fps",
        "jaeger.commands.trajectory",
        "jaeger.testing",
        max_delay=10,
    )

    fps = await VirtualFPS.create(initialise=False)
    fps.pid_lock = True  # type: ignore  # Hack to prevent use of lock.

    await fps.initialise()

    yield fps

    assert isinstance(fps.can, JaegerCAN) and fps.can._command_queue_task

    fps.can._command_queue_task.cancel()

    with contextlib.suppress(asyncio.CancelledError):
        await fps.can._command_queue_task

    tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    [task.cancel() for task in tasks]
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture()
async def vpositioners(test_config, vfps):
    """Yields positioners."""

    for pid in test_config["positioners"]:
        vfps.add_virtual_positioner(pid)

    await vfps.initialise()  # Reinitialise

    yield vfps._vpositioners


@pytest.fixture
async def actor(vfps):
    from jaeger.actor import JaegerActor

    await vfps.initialise()
    await asyncio.sleep(0.001)

    jaeger_actor = JaegerActor(
        vfps,
        name="test_actor",
        host="localhost",
        port=19990,
        log_dir=False,
        config={"chiller": {"config": None}},
    )
    jaeger_actor = await clu.testing.setup_test_actor(jaeger_actor)

    yield jaeger_actor

    # Clear replies in preparation for next test.
    jaeger_actor.mock_replies.clear()


@pytest.fixture
async def command(actor):
    command = TestCommand(commander_id=1, actor=actor)
    yield command


@pytest.fixture(autouse=True)
def cleanup(database: PeeweeDatabaseConnection):
    yield

    # Clear FPS instances
    _FPS_INSTANCES.clear()

    # Truncate the opsdb tables.
    if database.connected and database.dbname == TEST_DATABASE:
        with database.atomic():
            database.execute_sql("TRUNCATE TABLE opsdb_apo.configuration CASCADE;")


@pytest.fixture(autouse=True, scope="session")
def database():
    from sdssdb.peewee.sdss5db import database

    if os.environ.get("CI", "False") != "False":
        database.connect(TEST_DATABASE, host=None, user=None, port=5432)
    else:
        database.connect(TEST_DATABASE)

    yield database


@pytest.fixture()
def mock_fps():
    """Returns a mock FPS instance with a random configuration."""

    numpy.random.seed(42)

    mock = MockFPS("APO", random=True)

    yield mock

    mock.discard()


class _ScaledAsyncio:
    """Proxy for the `asyncio` module in which `asyncio.sleep` is scaled down."""

    def __init__(self, factor: float, max_delay: float | None = None):
        self._factor = factor
        self._max_delay = max_delay

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    def sleep(self, delay: float, *args, **kwargs):
        if self._max_delay is None or delay <= self._max_delay:
            delay *= self._factor
        return asyncio.sleep(delay, *args, **kwargs)


def patch_sleep(
    monkeypatch: pytest.MonkeyPatch,
    *modules: str,
    factor: float = 0.01,
    max_delay: float | None = None,
):
    """Scales down the ``asyncio.sleep`` calls in some modules.

    Replaces the ``asyncio`` module in the namespace of each module (given
    by its import path) with a proxy in which delays are multiplied by
    ``factor``. If ``max_delay`` is set, longer delays are not modified. Other
    modules, and the event loop itself, are not affected.

    """

    for module in modules:
        imported = importlib.import_module(module)
        monkeypatch.setattr(imported, "asyncio", _ScaledAsyncio(factor, max_delay))


@pytest.fixture()
def fast_sleep(monkeypatch: pytest.MonkeyPatch):
    """Returns a function to scale down ``asyncio.sleep`` in some modules.

    For example ``fast_sleep("jaeger.actor.commands.power")``. See `.patch_sleep`.

    """

    def _fast_sleep(*modules: str, **kwargs: Any):
        patch_sleep(monkeypatch, *modules, **kwargs)

    return _fast_sleep

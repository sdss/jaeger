#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-23
# @Filename: test_disabled.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import os

import pytest

from jaeger import config
from jaeger.can import JaegerCAN
from jaeger.disabled import DisabledState
from jaeger.exceptions import JaegerError, JaegerUserWarning
from jaeger.fps import FPS


def test_missing_file(tmp_path):
    state = DisabledState(tmp_path / "disabled.json", "APO")

    assert state.positioners == {}
    assert not state.path.exists()


def test_add_remove(tmp_path):
    path = tmp_path / "subdir" / "disabled.json"

    state = DisabledState(path, "APO")
    state.add(20, commander="APO.Jose", reason="Bad beta")
    state.add(3)

    restored = DisabledState(path, "APO")
    assert restored.positioners == state.positioners
    assert restored.positioners[20]["commander"] == "APO.Jose"
    assert "20 (since " in restored.describe()
    assert restored.describe().endswith(": Bad beta)")

    restored.remove(20)
    restored.remove(999)  # Not in the list. Does nothing.
    assert set(DisabledState(path, "APO").positioners) == {3}

    # No temporary files left behind.
    assert os.listdir(path.parent) == ["disabled.json"]


def test_add_existing(tmp_path):
    state = DisabledState(tmp_path / "disabled.json", "APO")
    state.add(3, commander="APO.Jose", reason="Bad beta")
    original = state.positioners[3].copy()

    state.add(3, commander="APO.Other")
    assert state.positioners[3] == original

    state.add(3, reason="Bad alpha")
    assert state.positioners[3] == {**original, "reason": "Bad alpha"}


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "{not json",
        "[]",
        "{}",
        '{"observatory": "APO", "positioners": [1, 2]}',
        '{"observatory": "APO", "positioners": {"a": {}}}',
        '{"observatory": "APO", "positioners": {"1": null}}',
    ],
)
def test_invalid_file(tmp_path, contents):
    path = tmp_path / "disabled.json"
    path.write_text(contents)

    with pytest.raises(JaegerError, match="Cannot read the list"):
        DisabledState(path, "APO")


def test_wrong_observatory(tmp_path):
    path = tmp_path / "disabled.json"
    DisabledState(path, "LCO").add(1)

    with pytest.raises(JaegerError, match="is for observatory 'LCO'"):
        DisabledState(path, "APO")


def test_failed_write_keeps_file(tmp_path, mocker):
    path = tmp_path / "disabled.json"
    state = DisabledState(path, "APO")
    state.add(1)

    mocker.patch("jaeger.disabled.os.replace", side_effect=OSError)
    with pytest.raises(OSError):
        state.add(2)

    assert set(DisabledState(path, "APO").positioners) == {1}
    assert os.listdir(tmp_path) == ["disabled.json"]


@pytest.fixture()
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "disabled.json"
    monkeypatch.setitem(config["fps"], "disabled_state_file", str(path))

    yield path


async def test_fps_restores_disabled(vpositioners, state_file, mocker):
    DisabledState(state_file, config["observatory"]).add(2, reason="Bad beta")

    # The virtual positioners reply to this FPS as if it was the real one.
    fps = FPS("virtual", ieb=False)
    assert fps.disabled == {2}

    mocker.patch.object(fps, "_check_fibre_assignments")
    with pytest.warns(
        JaegerUserWarning, match=r"across restarts: 2 \(since .*Bad beta"
    ):
        await fps.initialise(start_pollers=False)

    assert fps[2].disabled is True
    assert fps[1].disabled is False


async def test_fps_invalid_state_file(vfps, state_file):
    state_file.write_text("")

    with pytest.raises(JaegerError, match="Cannot read the list"):
        FPS(JaegerCAN("virtual", ["virtual"]), ieb=False)


async def test_virtual_fps_ignores_state_file(state_file, vfps):
    assert vfps.disabled_state is None

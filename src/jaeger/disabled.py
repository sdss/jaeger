#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-23
# @Filename: disabled.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import json
import os
import pathlib
import tempfile
from datetime import UTC, datetime

from typing import Any

from jaeger.exceptions import JaegerError


__all__ = ["DisabledState"]


class DisabledState:
    """Keeps track of the manually disabled positioners in a JSON file.

    Used to persist the list of positioners disabled with the ``disable`` actor
    command when jaeger restarts. Positioners disabled in the configuration file
    are not included.

    Parameters
    ----------
    path
        The path to the JSON file. It does not need to exist.
    observatory
        The observatory to which the positioners belong.

    Raises
    ------
    JaegerError
        If the file exists but cannot be read, is not valid, or is for a different
        observatory. The file is not ignored in those cases because that could cause
        a disabled positioner to be moved.

    """

    def __init__(self, path: str | os.PathLike, observatory: str):
        self.path = pathlib.Path(os.path.expandvars(os.path.expanduser(str(path))))
        self.observatory = observatory

        #: Mapping of positioner ID to the information about why it was disabled.
        self.positioners: dict[int, dict[str, Any]] = self._load()

    def _load(self) -> dict[int, dict[str, Any]]:
        """Reads the file."""

        try:
            data = json.loads(self.path.read_text())
            observatory = data["observatory"]
            positioners = {int(k): dict(v) for k, v in data["positioners"].items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
            raise JaegerError(
                f"Cannot read the list of disabled positioners from {self.path}: "
                f"{err!r}. Fix the file, or remove it to start with no manually "
                "disabled positioners."
            ) from err

        if observatory != self.observatory:
            raise JaegerError(
                f"The list of disabled positioners in {self.path} is for observatory "
                f"{observatory!r} but the current one is {self.observatory!r}."
            )

        return positioners

    def add(
        self,
        positioner_id: int,
        commander: str | int | None = None,
        reason: str | None = None,
    ):
        """Adds a positioner and saves the file.

        If the positioner is already in the list the original information is kept,
        except for the reason, which is updated if a new one is provided.

        """

        if positioner_id not in self.positioners:
            self.positioners[positioner_id] = {
                "date": datetime.now(UTC).isoformat(timespec="seconds"),
                "commander": commander,
                "reason": reason,
            }
        elif reason is not None:
            self.positioners[positioner_id]["reason"] = reason

        self.save()

    def remove(self, positioner_id: int):
        """Removes a positioner and saves the file."""

        if self.positioners.pop(positioner_id, None) is not None:
            self.save()

    def save(self):
        """Writes the file atomically."""

        data = {
            "observatory": self.observatory,
            "positioners": {
                str(pid): self.positioners[pid] for pid in sorted(self.positioners)
            },
        }

        self.path.parent.mkdir(parents=True, exist_ok=True)

        # Write to a temporary file in the same directory and rename it, so that the
        # file is never left partially written.
        fd, tmp_path = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name)
        try:
            with os.fdopen(fd, "w") as tmp:
                json.dump(data, tmp, indent=2)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o664)  # mkstemp creates files only readable by user.
            os.replace(tmp_path, self.path)
        except BaseException:
            os.unlink(tmp_path)
            raise

    def describe(self) -> str:
        """Returns a description of the disabled positioners."""

        items = []
        for pid, info in sorted(self.positioners.items()):
            item = f"{pid} (since {info.get('date') or 'unknown date'}"
            if info.get("reason"):
                item += f": {info['reason']}"
            items.append(item + ")")

        return ", ".join(items)

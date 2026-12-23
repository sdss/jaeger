# AGENTS.md

## Mission

`jaeger` provides high-level control for the SDSS-V Focal Plane System (FPS). It wraps the low-level CAN commands used to talk to the robotic fibre positioners, plans anticollision trajectories with [kaiju](https://github.com/sdss/kaiju), runs status and position polling loops, controls the Instrument Electronics Box (IEB) and chiller through Modbus, runs the FVC (Fibre Viewing Camera) closed loop, and loads and executes target configurations from `targetdb`. It runs at both APO and LCO as a [CLU](https://github.com/sdss/clu) actor that exposes commands and SDSS-style keywords over TCP/IP, and it also has a command line interface.

`jaeger` is an `asyncio` library. It controls real hardware at the observatories, so correctness and safety of positioner motion matter more than convenience.

Keep changes small, correct, and consistent with the existing architecture. Prefer the least invasive fix that preserves the public API and the behaviour of the library, the actor, and the CLI.

## Project structure

- `src/jaeger/fps.py` — The `FPS` class: CAN bus, positioners, pollers, locking, and the main entry point for moving robots.
- `src/jaeger/positioner.py` — The `Positioner` class and per-robot status and position handling.
- `src/jaeger/can.py`, `src/jaeger/interfaces/` — CAN bus handling and interfaces (CAN@net, virtual bus for testing, message and notifier).
- `src/jaeger/commands/` — CAN command definitions (`base.py`), trajectories, goto, status, bootloader, and calibration.
- `src/jaeger/kaiju.py` — Trajectory and path planning using `kaiju`.
- `src/jaeger/target/` — Designs, configurations, target assignment, coordinates, and targets of opportunity.
- `src/jaeger/fvc.py` — FVC image processing and the FVC closed loop.
- `src/jaeger/ieb.py`, `src/jaeger/chiller.py`, `src/jaeger/alerts.py` — Modbus devices (IEB, chiller) and alert monitoring.
- `src/jaeger/actor/` — The CLU actor and its commands (`actor/commands/`, one module per command group).
- `src/jaeger/__main__.py` — The `jaeger` command line interface (`click`).
- `src/jaeger/utils/` — Helpers and database utilities.
- `src/jaeger/etc/` — Site configuration files (`jaeger_APO.yml`, `jaeger_LCO.yml`, IEB, chiller, FVC) and JSON schemas.
- `tests/` — `pytest` tests. `tests/actor/` tests the actor, `tests/data/` holds test fixtures (including the `sdss5db` dumps for the database tests), and `tests/hardware/` holds scripts meant to be run manually against real hardware (not part of the test suite).
- `scripts/` — Standalone operational and maintenance scripts (not part of the package).
- `typings/` — Type stubs for third-party packages.
- `docs/sphinx/` — Sphinx documentation.
- `pyproject.toml` — Package configuration, dependencies, and `ruff`, `ty`, and `pytest` settings. Dependencies are managed with `uv` (`uv.lock`).

## Working rules

- Preserve backwards compatibility of the configuration files, the actor commands and keywords, and the files written by `jaeger` (for example `confSummary` and trajectory dump files) unless a task explicitly requires a breaking change. Other actors and tools depend on them.
- Keep the actor and CLI behaviour stable unless the issue requires otherwise.
- Never change positioner motion, collision, or safety logic (trajectories, locking, disabled or offline robots) without calling it out explicitly.
- Keep the code compatible with both observatories (APO and LCO). Site-specific values belong in the configuration files, not in the code.
- Avoid unrelated refactors or broad cleanup in the same patch.
- Add or update tests for any bug fix or feature change that affects runtime behaviour. Use the virtual CAN interface and the test fixtures in `tests/conftest.py` instead of real hardware.
- New and changed code should aim for full test coverage. This is not a blocking requirement (some code paths depend on hardware and are hard to exercise), but uncovered lines in a change should be the exception, and the overall coverage of the package should not decrease.
- Keep tests fast. Mock long waits, hardware, and process-pool work (for example `kaiju` planning or snapshots) unless that is what the test is about.
- Match the surrounding style and naming conventions of the file being edited.
- Use `jaeger.log` (or `jaeger.can_log` for CAN traffic) for messages from the library. In actor commands, report to the user through the command (`command.info()`, `command.warning()`, `command.fail()`, etc.) and the actor keywords.
- Do not block the event loop. Run blocking or CPU-heavy work (for example `kaiju` path planning or image processing) in an executor.
- Prefer to update the Sphinx documentation for usage and library changes. Use the `README.md` file for installation instructions and high-level descriptions.
- Do not commit or push anything without explicit permission.
- Unless explicitly asked, commit the changes directly to main, but do not commit and push in one action, since the user may change their mind and want to open a PR with the just committed changes.
- Try to follow the 72/80 rule for commit messages. It's OK to go a bit over 72 (but ideally no more than 80 characters) if necessary for clarity.
- Keep PR titles reasonably short (ideally no more than 60 characters but more if needed for clarity).

### Git & GitHub Workflow

- Use the `gh` CLI for all GitHub interactions.
- When working on a GitHub issue, create a branch prefixed with the issue number (e.g., `fix/42-short-description` or `feat/42-short-description`).
- Reference the issue number in commit messages.
- Always include `Closes #42` (or `Fixes #42`) in the PR description body so GitHub auto-links and closes the issue on merge.
- When asked to work on an issue, assign it to the user.

### Maintaining the CHANGELOG.md file

- The CHANGELOG file is a Markdown file in which the second level header is the release version, in the format `## <version> - <release-date>` (for example `## 1.11.1 - April 28, 2026`). Possible subsections are:
  - `### 🚀 New` for new features.
  - `### ✨ Improved` for improvements on existing features.
  - `### 🔧 Fixed` for bug fixes.
  - `### 💥 Breaking changes` for breaking changes.
  - `### ⚙️ Engineering` for behind-the-scenes changes that do not affect the user (packaging, linting, build system, etc.)
- Changes to the currently untagged version go under `## Next release`.
- When opening a PR for a change, the change must be preceded by a link to the PR in the format `- [#<PR-number>](https://github.com/sdss/jaeger/pull/<PR-number>): <text describing the change>`. Use full links, not bare `#<PR-number>` references, so that they also work outside GitHub (for example, in the published documentation or a local copy). If a change comes from several PRs, link all of them, separated by commas.
- If a PR has multiple changes in the same subsection, list the PR once, as `- [#<PR-number>](https://github.com/sdss/jaeger/pull/<PR-number>):`, followed by a nested list with one sub-item per change, instead of repeating the PR for each change.
- When a change streams from a PR, only include a short paragraph with the main changes, do not include a very long description summarizing the PR.
- Keep items with PR numbers on top and ordered by PR.
- Always keep the Markdown files properly formatted and linted.
- Always refer to the product as `jaeger`. If not using the code backlashes, style as jaeger instead of Jaeger.

### Tagging

- When asked to tag, always confirm with the user if you do not receive a tag version or a semantic part to update (for example `Tag a new minor version`). The tag name should NOT be prefixed by a `v`. Update the version in `pyproject.toml` (and `uv.lock`), and update `CHANGELOG.md` by converting the `Next release` section to the released format.
- After tagging and pushing, bump the version to the next alpha release using PEP 440 format (e.g., from `1.11.1` bump to `1.11.2a1`) with a commit message `Bump version to <version>`. Do not add the `Next release` header in the `CHANGELOG` until the first change.
- Pushing a tag triggers the release workflow, which creates the GitHub release from `CHANGELOG.md` and publishes the package to PyPI.

## Validation commands

Run the smallest relevant validation for the scope of the change. Typical commands:

- `uv run pytest tests/`
- `uv run ruff check src/ tests/`
- `uv run ruff format --check src/ tests/`
- `uv run ty check`

The database tests need a local PostgreSQL database called `sdss5db_jaeger_test` with the `q3c` extension, populated from the dumps in `tests/data/sdss5db/` (see `.github/workflows/test.yml`).

To run the tests in parallel, first create a copy of the database for each worker, called `sdss5db_jaeger_test_gw0`, `sdss5db_jaeger_test_gw1`, etc. (for example with `createdb -T sdss5db_jaeger_test sdss5db_jaeger_test_gw0`), and then run `uv run pytest tests/ -n 4 --dist worksteal`. Without the copies, the database tests are skipped.

## Before finishing

- Verify the relevant checks pass before claiming completion.
- Summarise the verification commands and outcomes in the final response.
- Keep commit messages and PR summaries focused on the behaviour that changed.

## Communication expectations

- Be explicit about assumptions when something is ambiguous.
- Call out risk or edge cases when a fix changes observable behaviour, especially anything that affects how the robots move.
- If a task is blocked by missing context, ask for the required information instead of guessing.

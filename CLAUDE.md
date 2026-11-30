# python-ariston-net-api

Python library for the Ariston NET cloud: package `ariston-net-api`, module `ariston_net_api`.
A maintained fork of fustom/python-ariston-api 0.19.9 for the Ariston NET Home Assistant
integration (`wojciech-aniol/ariston-net-home-assistant`). Code in
`ariston_net_api/`, tests in `tests/`.

## Commands

- Set up once: `uv venv --python 3.14 .venv && uv pip install --python .venv/bin/python -e ".[test]"`
- Tests: `.venv/bin/python -m pytest -q`
- Lint and format: `.venv/bin/ruff check --fix . && .venv/bin/ruff format .`

Tests and lint pass before every commit. CI (`tests.yml`) runs both, pytest on Python 3.13 and 3.14.

## Map

- `__init__.py`: the `Ariston` class and `_get_device`, which picks the device class from the
  cloud device data (`sys`, `wheType`).
- `ariston_api.py`: HTTP requests and `ConnectionException`.
- Devices: `galevo_device.py`, `bsb_device.py`, `velis_*`, `evo_*`, `lux*`, `lydos*`,
  `nuos_split_device.py`. `const.py`: enums and cloud keys.
- `tests/conftest.py`: `api`, a fake API (`MagicMock` with `AsyncMock` methods). Tests give it
  cloud data, then check the device and the calls it made.

## Rules

- Keep the public names (classes, methods, properties, enums, constants): the integration
  imports them. A rename or removal needs the user's yes.
- Every fix comes with a test that fails without it.
- The release version is the git tag. `publish.yml` writes it into `pyproject.toml` before the
  build, so the version in `pyproject.toml` on `main` is not updated.
- Releases are automatic (`.github/workflows/auto-release.yml`). Each PR merged into `main` that
  changes `ariston_net_api/` gets a patch release; the PR label `patch`, `minor` or `major` always
  releases with that bump, `no-release` never releases. It bumps the last tag, tags the merged
  commit without `v` (`0.20.1`), publishes a GitHub release and starts `publish.yml`, which uploads
  to PyPI by trusted publishing. Never tag or release by hand. PR titles become the release notes.
- The `main` ruleset needs a PR and green `lint`, `pytest (3.13)` and `pytest (3.14)` checks, so
  nothing (not even the release workflow) pushes to `main` directly.
- Within an hour the integration's `bump-library.yml` pins the new version, runs its tests and
  releases the integration. If its tests fail, its PR stays open for a fix.
- `origin` is this repo, `upstream` is fustom: never push there (its push URL is `DISABLED`).
- Code, comments, commits and README are in English. Commit subject: imperative, no prefix,
  under 60 characters; the body says why. `.git-blame-ignore-revs` lists format-only commits.

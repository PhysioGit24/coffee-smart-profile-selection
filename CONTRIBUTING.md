# Contributing

Set up and run the tests:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[roast]"
.venv/bin/recommend sync --skip-stock   # once: the tests read community profiles
.venv/bin/python tests/run_all.py
```

Read the safety section of [`CLAUDE.md`](CLAUDE.md) before changing anything that talks
to the machine, and test against the [simulated one](tests/README.md). Never commit
anything from `data/coffees/`, `data/shots/` or `data/state/`.

## Dependencies and the lock file

`pyproject.toml` is the source of truth: it says which packages the app needs and the
oldest versions that work. `requirements-lock.txt` is generated from it. It pins the exact
version and hash of every package CI installs, so CI can't pick up a changed or tampered
package without a commit that shows it.

After changing dependencies in `pyproject.toml`, regenerate the lock file with
Python 3.12, the version CI uses, and commit both:

```bash
.venv/bin/pip install pip-tools
.venv/bin/pip-compile --generate-hashes --strip-extras --allow-unsafe \
  --extra power --extra roast --extra ci --build-deps-for editable \
  --output-file requirements-lock.txt pyproject.toml
```

Add `--upgrade` to move every package to its latest version. Dependabot also proposes
updates every week. If one of its pull requests fails to install, regenerate the lock file
on that branch.

The lock file is for CI. A normal install and the Docker image still resolve versions from
`pyproject.toml`.

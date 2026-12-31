# Contributing

Use Python 3.13 or later, Git, and uv. Clone the repository and install the development dependencies and the global commands:

```sh
git clone https://github.com/dexterbrylle/agent-swarm.git
cd agent-swarm
uv sync
uv tool install --editable .
```

`make sync` and `make install` do the last two commands. The editable install makes the global `asw` and `agent-swarm` commands follow the checkout.

Run a focused test file with `uv run pytest -q tests/test_demo.py` (replace the path as needed). Before submitting changes, run:

```sh
make smoke
make test
make check-wheel
```

`make test` runs the suite in parallel. Use `make test PYTEST_FLAGS=-q` to run it serially.

For dashboard changes, `make web-test` runs the component tests and `make web-e2e` loads the built dashboard in Chromium (run `make web-build` first; install the browser once with `cd web && npx playwright install --no-shell chromium`).

The property tests run the same examples every time. To search with random ones, run `ASW_PROPERTY_EXAMPLES=20000 uv run pytest -q -n auto tests/test_properties.py`.

The offline demo is available only in a checkout, not in the wheel:

```sh
examples/two-minute-demo/run_demo.sh --fast
```

## Releasing

Set the version in `pyproject.toml`, commit the change, then push a matching `vX.Y.Z` tag. The release workflow checks that the tag matches the version, runs the tests, creates the GitHub release, and updates the formula in dexterbrylle/homebrew-tap. If a run fails partway, re-run it.

One-time setup creates an SSH deploy key and stores it as the `HOMEBREW_TAP_DEPLOY_KEY` secret:

```sh
tmpdir="$(mktemp -d)"
ssh-keygen -t ed25519 -N "" -f "$tmpdir/agent-swarm-tap" -C "agent-swarm release"
gh repo deploy-key add "$tmpdir/agent-swarm-tap.pub" -R dexterbrylle/homebrew-tap --title "agent-swarm release" --allow-write
gh secret set HOMEBREW_TAP_DEPLOY_KEY -R dexterbrylle/agent-swarm < "$tmpdir/agent-swarm-tap"
rm -rf "$tmpdir"
```

Formula changes other than the version and hash go in `packaging/homebrew/agent-swarm.rb`.

## Module map

The modules are under `src/asw/`:

- `cli`: commands and launcher
- `ownership`: file ownership
- `spawn`: worker processes
- `store`: ledger storage
- `evidence`: evidence records
- `verify`: claim verification
- `redact`: sensitive data redaction
- `logfilter`: output filtering
- `audit`: audit records

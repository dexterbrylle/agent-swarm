# Contributing

Use Python 3.13 or later, Git, and uv. From a checkout, install the development dependencies:

```sh
make sync
```

Run a focused test file with `uv run pytest -q tests/test_demo.py` (replace the path as needed). Before submitting changes, run:

```sh
make smoke
make test
make check-wheel
```

The offline demo is available only in a checkout, not in the wheel:

```sh
examples/two-minute-demo/run_demo.sh --fast
```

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

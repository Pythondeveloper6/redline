# One load run across two application instances

This example distributes a chained order flow across two FastAPI demo instances. Each instance
records in its own SQLite store. The generator registers the same run with both instances and
merges their bottleneck reports.

Run these commands from the repository root. Use a new directory for the seeded shop and traces.
Use the same values for `work` and `REDLINE_TOKEN` in each terminal.

```bash
work=$(mktemp -d)
export REDLINE_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
SHOP_DB="$work/shop.db" uv run python examples/fastapi/seed.py
```

Start the first instance in one terminal.

```bash
SHOP_DB="$work/shop.db" REDLINE_ACCESS=token REDLINE_ACCEPT_REMOTE_RUNS=true \
  REDLINE_STORAGE_PATH="$work/first.db" \
  uv run uvicorn --app-dir examples/fastapi shop.main:app --port 8011
```

Start the second instance in another terminal.

```bash
SHOP_DB="$work/shop.db" REDLINE_ACCESS=token REDLINE_ACCEPT_REMOTE_RUNS=true \
  REDLINE_STORAGE_PATH="$work/second.db" \
  uv run uvicorn --app-dir examples/fastapi shop.main:app --port 8012
```

Start the example's round-robin proxy in a third terminal.

```bash
uv run uvicorn --app-dir examples/multi_application proxy:app --port 8010
```

In a fourth terminal, send requests through the proxy and register the run directly with both
instances. Probe each instance directly so both recording paths are verified before the run.

```bash
uv run redline load examples/load/flows.toml --base-url http://127.0.0.1:8010 --require-recording \
  --register-url http://127.0.0.1:8011/_redline \
  --register-url http://127.0.0.1:8012/_redline \
  --probe-url http://127.0.0.1:8011 --probe-url http://127.0.0.1:8012 --json "$work/run.json"
```

The JSON report's `merged_bottlenecks` includes both applications when both kept traces.
See [recording from multiple instances](../../docs/load-testing.md#generator-and-application-on-different-machines) for
the merge rules and how to rebuild the report later.

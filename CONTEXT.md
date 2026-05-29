# sqlite-utils Domain Language

## Architecture

- **Ingest** — the pipeline that takes parsed records through to SQL execution.
  Owns mode detection (list vs dict), column accumulation, batch chunking, SQL
  generation, extract-table FK lookups, backpressure binary-split, SQL execution,
  truncate, and analyze. Not a "service" or "helper" — it is the seam between
  prepared records and the SQL engine.

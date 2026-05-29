# sqlite-utils domain model

## Core concepts

**Database** — a SQLite database, either file-backed or in-memory. Created via `Database(path)` or `Database(memory=True)`. Wraps a `sqlite3.Connection`.

**Table** — a database table. Accessed via `db["name"]` or `db.table("name")`. The central module for data operations: creating, inserting, querying, transforming, indexing, and full-text search.

**Record** — a row of data represented as a Python `dict` (keys = column names, values = cell values). Also supports list/tuple mode where column names come first, then rows as positional values.

**Insert pipeline** — the internal module responsible for inserting records: type detection, table creation, SQL generation, chunked execution, alter retry, variable-limit splitting, and `last_pk` tracking. Currently spread across `insert` → `insert_all` → `insert_chunk` → `build_insert_queries_and_params`. Target: consolidated behind `Table.insert_all()`.

**Schema** — column names, types, constraints (PK, NOT NULL, defaults, foreign keys), indexes, triggers.

**Transform** — schema migration via `CREATE TABLE ... AS SELECT` pattern. `transform_sql` generates the SQL; `transform` executes it.

**FTS** — SQLite Full-Text Search. Virtual tables managed through `Table.enable_fts`, `populate_fts`, etc.

**Extract** — promoting a column to a separate lookup table during insert.

## Architecture language

This repo uses the vocabulary from the architecture skill's LANGUAGE.md. Key terms:

- **Module** — anything with an interface and implementation
- **Interface** — everything a caller must know
- **Seam** — where an interface lives
- **Depth** — leverage at the interface
- **Adapter** — concrete thing satisfying an interface at a seam
- **Locality** — change/bugs/knowledge concentrated in one place
- **Leverage** — capability per unit of interface

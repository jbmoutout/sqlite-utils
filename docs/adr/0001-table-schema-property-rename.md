# `table.schema` accessor renamed to `table.ddl` to free the name for SchemaManager

The `table.schema` property (inherited by `Table` from `Queryable`, `Database.schema` variant) returns a SQL DDL string like `CREATE TABLE "foo" (...)`.

An architecture review (Candidate 1, ".contremaitre/architecture-review.html") identified that schema-alter methods on `Table` — `add_column`, `create_index`, `add_foreign_key`, `transform`, etc. — are the shallowest modules in the class, each wrapping SQL generation with interface nearly as wide as implementation. The recommended deepening extracts them into a `SchemaManager` module behind `table.schema`.

The name collision is concrete: `table.schema` currently returns `str`, reassigning it to `SchemaManager` would silently break ~80 call sites (50+ test assertions, 5 internal `db.py` uses, 6 CLI uses).

**Decision:** Rename the DDL-string property to `table.ddl` across the hierarchy (`Queryable.ddl`, `Database.ddl`, `Table.ddl`, `View.ddl`). Take `.schema` for the SchemaManager accessor on `Table` only.

**Why this over the alternative (keep `table.schema` for DDL, use a different accessor like `table.schema_manager`):** The alternative would leave a permanently awkward accessor name (`schema_manager`) that grates every time it's read or written. The DDL rename is one mechanical change across ~80 sites, front-loaded. The ergonomic cost of `schema_manager` compounds forever. `table.ddl` is also more precise than `table.schema` for a SQL CREATE statement — DDL is the exact term.

**Migration:** One-version boundary. Add `table.ddl` returning the DDL string, set `table.schema` to return `SchemaManager`, release notes call out the rename. The change is mechanically `sed`/`grep`-auditable (`table.schema` → `table.ddl` in test assertions, `db.schema` → `db.ddl` for the Database variant).

**Rejected:** Using a non-`.schema` accessor for SchemaManager (`table.schema_manager`, `table.alter`, `table.structure`). All would permanently degrade the seam's naming without removing the rename cost elsewhere.

from __future__ import annotations

import textwrap
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Generator,
    Iterable,
    Optional,
    Union,
)

from .utils import quote_identifier

if TYPE_CHECKING:
    from .db import Database


class FTSSearch:
    """Full-text search operations for a SQLite table.

    Encapsulates all FTS concerns: virtual table creation, trigger management,
    content population, search query generation, and maintenance (optimize, rebuild).

    Instances depend only on a ``Database`` and a table name — not on a ``Table``
    object — making them usable directly from both the Python API and CLI without
    coupling to ``db.Table`` internals.
    """

    def __init__(self, db: Database, table_name: str) -> None:
        self.db = db
        self.table_name = table_name

    def configure(
        self,
        columns: Iterable[str],
        fts_version: str = "FTS5",
        create_triggers: bool = False,
        tokenize: Optional[str] = None,
        replace: bool = False,
    ) -> None:
        """Create or replace a full-text search index on the table.

        :param columns: List of column names to include in the search index.
        :param fts_version: FTS version — ``\"FTS5\"`` (default) or ``\"FTS4\"``.
        :param create_triggers: Create triggers to keep the index up to date.
        :param tokenize: SQLite tokenizer name (e.g. ``\"porter\"``).
        :param replace: Drop and recreate an existing FTS index if its schema
            or trigger configuration differs.
        """
        create_fts_sql = (
            textwrap.dedent("""
            CREATE VIRTUAL TABLE {table_fts} USING {fts_version} (
                {columns},{tokenize}
                content={table}
            )
        """)
            .strip()
            .format(
                table=quote_identifier(self.table_name),
                table_fts=quote_identifier(self.table_name + "_fts"),
                columns=", ".join(quote_identifier(c) for c in columns),
                fts_version=fts_version,
                tokenize="\n    tokenize='{}',".format(tokenize) if tokenize else "",
            )
        )
        fts_table_name = "{}_fts".format(self.table_name)
        should_recreate = False
        if replace and self.db.table(fts_table_name).exists():
            fts_schema = self.db.table(fts_table_name).schema
            if fts_schema != create_fts_sql:
                should_recreate = True
            expected_triggers = {
                self.table_name + suffix for suffix in ("_ai", "_ad", "_au")
            }
            rows = self.db.execute(
                "select name from sqlite_master where type = 'trigger'"
                " and tbl_name = ?",
                (self.table_name,),
            ).fetchall()
            existing_triggers = {r[0] for r in rows}
            has_triggers = existing_triggers.issuperset(expected_triggers)
            if has_triggers != create_triggers:
                should_recreate = True
            if not should_recreate:
                return

        if should_recreate:
            self.disable()

        self.db.executescript(create_fts_sql)
        self.populate(columns)

        if create_triggers:
            old_cols = ", ".join("old.{}".format(quote_identifier(c)) for c in columns)
            new_cols = ", ".join("new.{}".format(quote_identifier(c)) for c in columns)
            columns_quoted = ", ".join(quote_identifier(c) for c in columns)
            table = quote_identifier(self.table_name)
            table_fts = quote_identifier(self.table_name + "_fts")
            triggers = (
                textwrap.dedent("""
                CREATE TRIGGER {table_ai} AFTER INSERT ON {table} BEGIN
                  INSERT INTO {table_fts} (rowid, {columns}) VALUES (new.rowid, {new_cols});
                END;
                CREATE TRIGGER {table_ad} AFTER DELETE ON {table} BEGIN
                  INSERT INTO {table_fts} ({table_fts}, rowid, {columns}) VALUES('delete', old.rowid, {old_cols});
                END;
                CREATE TRIGGER {table_au} AFTER UPDATE ON {table} BEGIN
                  INSERT INTO {table_fts} ({table_fts}, rowid, {columns}) VALUES('delete', old.rowid, {old_cols});
                  INSERT INTO {table_fts} (rowid, {columns}) VALUES (new.rowid, {new_cols});
                END;
            """)
                .strip()
                .format(
                    table=table,
                    table_fts=table_fts,
                    table_ai=quote_identifier(self.table_name + "_ai"),
                    table_ad=quote_identifier(self.table_name + "_ad"),
                    table_au=quote_identifier(self.table_name + "_au"),
                    columns=columns_quoted,
                    old_cols=old_cols,
                    new_cols=new_cols,
                )
            )
            self.db.executescript(triggers)

    def populate(self, columns: Iterable[str]) -> None:
        """Populate the FTS index with data from the table.

        :param columns: Columns to copy into the FTS index.
        """
        columns_quoted = ", ".join(quote_identifier(c) for c in columns)
        sql = (
            textwrap.dedent("""
            INSERT INTO {table_fts} (rowid, {columns})
                SELECT rowid, {columns} FROM {table};
        """)
            .strip()
            .format(
                table=quote_identifier(self.table_name),
                table_fts=quote_identifier(self.table_name + "_fts"),
                columns=columns_quoted,
            )
        )
        self.db.executescript(sql)

    def disable(self) -> None:
        """Drop the FTS virtual table and any related triggers."""
        fts_table = self._detect()
        if fts_table:
            self.db.table(fts_table).drop()
        sql = textwrap.dedent("""
            SELECT name FROM sqlite_master
                WHERE type = 'trigger'
                AND (sql LIKE '% INSERT INTO [{}]%' OR sql LIKE '% INSERT INTO "{}"%')
        """).strip().format(fts_table, fts_table)
        trigger_names = []
        for row in self.db.execute(sql).fetchall():
            trigger_names.append(row[0])
        with self.db.conn:
            for trigger_name in trigger_names:
                self.db.execute(
                    "DROP TRIGGER IF EXISTS {}".format(quote_identifier(trigger_name))
                )

    def rebuild(self) -> None:
        """Run the ``rebuild`` operation against the FTS index."""
        fts_table = self._detect()
        if fts_table is None:
            fts_table = self.table_name
        self.db.execute(
            "INSERT INTO {table}({table}) VALUES('rebuild');".format(
                table=quote_identifier(fts_table)
            )
        )

    def optimize(self) -> None:
        """Run the ``optimize`` operation against the FTS index."""
        fts_table = self._detect()
        if fts_table is not None:
            self.db.execute(
                'INSERT INTO {table} ({table}) VALUES ("optimize");'.format(
                    table=quote_identifier(fts_table)
                )
            )

    def _detect(self) -> Optional[str]:
        """Detect and return the FTS virtual table name, or ``None``."""
        sql = textwrap.dedent("""
            SELECT name FROM sqlite_master
                WHERE rootpage = 0
                AND (
                    sql LIKE :like
                    OR sql LIKE :like2
                    OR (
                        tbl_name = :table
                        AND sql LIKE '%VIRTUAL TABLE%USING FTS%'
                    )
                )
        """).strip()
        args = {
            "like": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(self.table_name),
            "like2": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(self.table_name),
            "table": self.table_name,
        }
        rows = self.db.execute(sql, args).fetchall()
        if len(rows) == 0:
            return None
        return rows[0][0]

    def search_sql(
        self,
        columns: Optional[Iterable[str]] = None,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        where: Optional[str] = None,
        include_rank: bool = False,
    ) -> str:
        """Return the SQL query string for an FTS search.

        :param columns: Columns to return (default all).
        :param order_by: Sort expression (default rank).
        :param limit: Maximum rows.
        :param offset: Row offset.
        :param where: Extra WHERE clause fragment.
        :param include_rank: Include the rank column in output.
        """
        original = "original_" if self.table_name == "original" else "original"
        original_quoted = quote_identifier(original)
        columns_sql = "*"
        columns_with_prefix_sql = "{}.*".format(original_quoted)
        if columns:
            columns_sql = ",\n        ".join(quote_identifier(c) for c in columns)
            columns_with_prefix_sql = ",\n    ".join(
                "{}.{}".format(original_quoted, quote_identifier(c)) for c in columns
            )
        fts_table = self._detect()
        assert fts_table, "Full-text search is not configured for table '{}'".format(
            self.table_name
        )
        fts_table_quoted = quote_identifier(fts_table)
        virtual_table_using = self.db.table(fts_table).virtual_table_using
        sql = textwrap.dedent("""
        with {original} as (
            select
                rowid,
                {columns}
            from {dbtable}{where_clause}
        )
        select
            {columns_with_prefix}
        from
            {original}
            join {fts_table} on {original}.rowid = {fts_table}.rowid
        where
            {fts_table} match :query
        order by
            {order_by}
        {limit_offset}
        """).strip()
        if virtual_table_using == "FTS5":
            rank_implementation = "{}.rank".format(fts_table_quoted)
        else:
            self.db.register_fts4_bm25()
            rank_implementation = "rank_bm25(matchinfo({}, 'pcnalx'))".format(
                fts_table_quoted
            )
        if include_rank:
            columns_with_prefix_sql += ",\n    " + rank_implementation + " rank"
        limit_offset = ""
        if limit is not None:
            limit_offset += " limit {}".format(limit)
        if offset is not None:
            limit_offset += " offset {}".format(offset)
        return sql.format(
            dbtable=quote_identifier(self.table_name),
            where_clause="\n    where {}".format(where) if where else "",
            original=original_quoted,
            columns=columns_sql,
            columns_with_prefix=columns_with_prefix_sql,
            fts_table=fts_table_quoted,
            order_by=order_by or rank_implementation,
            limit_offset=limit_offset.strip(),
        ).strip()

    def search(
        self,
        q: str,
        order_by: Optional[str] = None,
        columns: Optional[Iterable[str]] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        where: Optional[str] = None,
        where_args: Optional[Union[Iterable[Any], Dict[str, Any]]] = None,
        include_rank: bool = False,
        quote: bool = False,
    ) -> Generator[dict, None, None]:
        """Execute an FTS search and yield result rows as dicts.

        :param q: Search terms.
        :param order_by: Sort expression.
        :param columns: Columns to return.
        :param limit: Max rows.
        :param offset: Row offset.
        :param where: Extra WHERE clause fragment.
        :param where_args: Bind parameters for the WHERE clause.
        :param include_rank: Include rank column.
        :param quote: Escape special characters in the query.
        """
        args: Dict[str, Any] = {"query": self.db.quote_fts(q) if quote else q}
        if where_args and "query" in where_args:
            raise ValueError(
                "'query' is a reserved key and cannot be passed to where_args for .search()"
            )
        if where_args:
            args.update(where_args)

        cursor = self.db.execute(
            self.search_sql(
                order_by=order_by,
                columns=columns,
                limit=limit,
                offset=offset,
                where=where,
                include_rank=include_rank,
            ),
            args,
        )
        columns = [c[0] for c in cursor.description]
        for row in cursor:
            yield dict(zip(columns, row))

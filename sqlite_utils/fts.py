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

if TYPE_CHECKING:
    from .db import Table


def quote_identifier(identifier: str) -> str:
    return '"{}"'.format(identifier.replace('"', '""'))


class FTSModule:
    def __init__(self, table: "Table") -> None:
        self._table = table

    def enable(
        self,
        columns: Iterable[str],
        fts_version: str = "FTS5",
        create_triggers: bool = False,
        tokenize: Optional[str] = None,
        replace: bool = False,
    ):
        create_fts_sql = (
            textwrap.dedent("""
            CREATE VIRTUAL TABLE {table_fts} USING {fts_version} (
                {columns},{tokenize}
                content={table}
            )
        """)
            .strip()
            .format(
                table=quote_identifier(self._table.name),
                table_fts=quote_identifier(self._table.name + "_fts"),
                columns=", ".join(quote_identifier(c) for c in columns),
                fts_version=fts_version,
                tokenize="\n    tokenize='{}',".format(tokenize) if tokenize else "",
            )
        )
        should_recreate = False
        if (
            replace
            and self._table.db["{}_fts".format(self._table.name)].exists()
        ):
            fts_schema = self._table.db[
                "{}_fts".format(self._table.name)
            ].schema
            if fts_schema != create_fts_sql:
                should_recreate = True
            expected_triggers = {
                self._table.name + suffix for suffix in ("_ai", "_ad", "_au")
            }
            existing_triggers = {t.name for t in self._table.triggers}
            has_triggers = existing_triggers.issuperset(expected_triggers)
            if has_triggers != create_triggers:
                should_recreate = True
            if not should_recreate:
                return self._table

        if should_recreate:
            self.disable()

        self._table.db.executescript(create_fts_sql)
        self.populate(columns)

        if create_triggers:
            old_cols = ", ".join(
                "old.{}".format(quote_identifier(c)) for c in columns
            )
            new_cols = ", ".join(
                "new.{}".format(quote_identifier(c)) for c in columns
            )
            columns_quoted = ", ".join(quote_identifier(c) for c in columns)
            tbl = quote_identifier(self._table.name)
            tbl_fts = quote_identifier(self._table.name + "_fts")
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
                    table=tbl,
                    table_fts=tbl_fts,
                    table_ai=quote_identifier(self._table.name + "_ai"),
                    table_ad=quote_identifier(self._table.name + "_ad"),
                    table_au=quote_identifier(self._table.name + "_au"),
                    columns=columns_quoted,
                    old_cols=old_cols,
                    new_cols=new_cols,
                )
            )
            self._table.db.executescript(triggers)
        return self._table

    def populate(self, columns: Iterable[str]):
        columns_quoted = ", ".join(quote_identifier(c) for c in columns)
        sql = (
            textwrap.dedent("""
            INSERT INTO {table_fts} (rowid, {columns})
                SELECT rowid, {columns} FROM {table};
        """)
            .strip()
            .format(
                table=quote_identifier(self._table.name),
                table_fts=quote_identifier(self._table.name + "_fts"),
                columns=columns_quoted,
            )
        )
        self._table.db.executescript(sql)
        return self._table

    def disable(self):
        fts_table = self.detect()
        if fts_table:
            self._table.db[fts_table].drop()
        if fts_table is None:
            return self._table
        sql = textwrap.dedent("""
            SELECT name FROM sqlite_master
                WHERE type = 'trigger'
                AND (sql LIKE '% INSERT INTO [{table}]%' OR sql LIKE '% INSERT INTO "{table}"%')
        """).strip()
        sql = sql.format(
            table=fts_table,
        )
        trigger_names = []
        for row in self._table.db.execute(sql).fetchall():
            trigger_names.append(row[0])
        with self._table.db.conn:
            for trigger_name in trigger_names:
                self._table.db.execute(
                    "DROP TRIGGER IF EXISTS {}".format(
                        quote_identifier(trigger_name)
                    )
                )
        return self._table

    def rebuild(self):
        fts_table = self.detect()
        if fts_table is None:
            fts_table = self._table.name
        self._table.db.execute(
            "INSERT INTO {table}({table}) VALUES('rebuild');".format(
                table=quote_identifier(fts_table)
            )
        )
        return self._table

    def detect(self) -> Optional[str]:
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
            "like": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(
                self._table.name
            ),
            "like2": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(
                self._table.name
            ),
            "table": self._table.name,
        }
        rows = self._table.db.execute(sql, args).fetchall()
        if len(rows) == 0:
            return None
        else:
            return rows[0][0]

    def optimize(self):
        fts_table = self.detect()
        if fts_table is not None:
            self._table.db.execute(
                'INSERT INTO {table} ({table}) VALUES ("optimize");'.format(
                    table=quote_identifier(fts_table)
                )
            )
        return self._table

    def search_sql(
        self,
        columns: Optional[Iterable[str]] = None,
        order_by: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        where: Optional[str] = None,
        include_rank: bool = False,
    ) -> str:
        original = (
            "original_" if self._table.name == "original" else "original"
        )
        original_quoted = quote_identifier(original)
        columns_sql = "*"
        columns_with_prefix_sql = "{}.*".format(original_quoted)
        if columns:
            columns_sql = ",\n        ".join(
                quote_identifier(c) for c in columns
            )
            columns_with_prefix_sql = ",\n    ".join(
                "{}.{}".format(original_quoted, quote_identifier(c))
                for c in columns
            )
        fts_table = self.detect()
        assert fts_table, "Full-text search is not configured for table '{}'".format(
            self._table.name
        )
        fts_table_quoted = quote_identifier(fts_table)
        virtual_table_using = self._table.db.table(
            fts_table
        ).virtual_table_using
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
            self._table.db.register_fts4_bm25()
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
            dbtable=quote_identifier(self._table.name),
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
        where_args: Optional[Union[Iterable, dict]] = None,
        include_rank: bool = False,
        quote: bool = False,
    ) -> Generator[dict, None, None]:
        args = {
            "query": self._table.db.quote_fts(q) if quote else q
        }
        if where_args and "query" in where_args:
            raise ValueError(
                "'query' is a reserved key and cannot be passed to where_args for .search()"
            )
        if where_args:
            args.update(where_args)

        cursor = self._table.db.execute(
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

import textwrap
from typing import Generator, Iterable, Optional, Union

from .db import Database, quote_identifier


def detect_fts(db: Database, table_name: str) -> Optional[str]:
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
        "like": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(table_name),
        "like2": '%VIRTUAL TABLE%USING FTS%content="{}"%'.format(table_name),
        "table": table_name,
    }
    rows = db.execute(sql, args).fetchall()
    if len(rows) == 0:
        return None
    else:
        return rows[0][0]


def populate_fts(db: Database, table_name: str, columns: Iterable[str]) -> None:
    columns_quoted = ", ".join(quote_identifier(c) for c in columns)
    sql = (
        textwrap.dedent("""
        INSERT INTO {table_fts} (rowid, {columns})
            SELECT rowid, {columns} FROM {table};
    """)
        .strip()
        .format(
            table=quote_identifier(table_name),
            table_fts=quote_identifier(table_name + "_fts"),
            columns=columns_quoted,
        )
    )
    db.executescript(sql)


def disable_fts(db: Database, table_name: str) -> None:
    fts_table = detect_fts(db, table_name)
    if fts_table:
        db[fts_table].drop()
    sql = textwrap.dedent("""
        SELECT name FROM sqlite_master
            WHERE type = 'trigger'
            AND (sql LIKE '% INSERT INTO [{}]%' OR sql LIKE '% INSERT INTO "{}"%')
    """).strip().format(fts_table, fts_table)
    trigger_names = []
    for row in db.execute(sql).fetchall():
        trigger_names.append(row[0])
    with db.conn:
        for trigger_name in trigger_names:
            db.execute(
                "DROP TRIGGER IF EXISTS {}".format(quote_identifier(trigger_name))
            )


def rebuild_fts(db: Database, table_name: str) -> None:
    fts_table = detect_fts(db, table_name)
    if fts_table is None:
        fts_table = table_name
    db.execute(
        "INSERT INTO {table}({table}) VALUES('rebuild');".format(
            table=quote_identifier(fts_table)
        )
    )


def optimize_fts(db: Database, table_name: str) -> None:
    fts_table = detect_fts(db, table_name)
    if fts_table is not None:
        db.execute("""
            INSERT INTO {table} ({table}) VALUES ("optimize");
        """.strip().format(table=quote_identifier(fts_table)))


def search_sql(
    db: Database,
    table_name: str,
    columns: Optional[Iterable[str]] = None,
    order_by: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    where: Optional[str] = None,
    include_rank: bool = False,
) -> str:
    original = "original_" if table_name == "original" else "original"
    original_quoted = quote_identifier(original)
    columns_sql = "*"
    columns_with_prefix_sql = "{}.*".format(original_quoted)
    if columns:
        columns_sql = ",\n        ".join(quote_identifier(c) for c in columns)
        columns_with_prefix_sql = ",\n    ".join(
            "{}.{}".format(original_quoted, quote_identifier(c)) for c in columns
        )
    fts_table = detect_fts(db, table_name)
    assert fts_table, "Full-text search is not configured for table '{}'".format(
        table_name
    )
    fts_table_quoted = quote_identifier(fts_table)
    virtual_table_using = db.table(fts_table).virtual_table_using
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
        db.register_fts4_bm25()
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
        dbtable=quote_identifier(table_name),
        where_clause="\n    where {}".format(where) if where else "",
        original=original_quoted,
        columns=columns_sql,
        columns_with_prefix=columns_with_prefix_sql,
        fts_table=fts_table_quoted,
        order_by=order_by or rank_implementation,
        limit_offset=limit_offset.strip(),
    ).strip()


def search(
    db: Database,
    table_name: str,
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
    args = {"query": db.quote_fts(q) if quote else q}
    if where_args and "query" in where_args:
        raise ValueError(
            "'query' is a reserved key and cannot be passed to where_args for .search()"
        )
    if where_args:
        args.update(where_args)

    cursor = db.execute(
        search_sql(
            db,
            table_name,
            order_by=order_by,
            columns=columns,
            limit=limit,
            offset=offset,
            where=where,
            include_rank=include_rank,
        ),
        args,
    )
    columns_ = [c[0] for c in cursor.description]
    for row in cursor:
        yield dict(zip(columns_, row))


def enable_fts(
    db: Database,
    table_name: str,
    columns: Iterable[str],
    fts_version: str = "FTS5",
    create_triggers: bool = False,
    tokenize: Optional[str] = None,
    replace: bool = False,
) -> None:
    create_fts_sql = (
        textwrap.dedent("""
        CREATE VIRTUAL TABLE {table_fts} USING {fts_version} (
            {columns},{tokenize}
            content={table}
        )
    """)
        .strip()
        .format(
            table=quote_identifier(table_name),
            table_fts=quote_identifier(table_name + "_fts"),
            columns=", ".join(quote_identifier(c) for c in columns),
            fts_version=fts_version,
            tokenize="\n    tokenize='{}',".format(tokenize) if tokenize else "",
        )
    )
    should_recreate = False
    fts_table_name = "{}_fts".format(table_name)
    if replace and fts_table_name in db.table_names():
        fts_schema = db.execute(
            "select sql from sqlite_master where name = ?", (fts_table_name,)
        ).fetchone()
        if fts_schema and fts_schema[0] != create_fts_sql:
            should_recreate = True
        expected_triggers = {table_name + suffix for suffix in ("_ai", "_ad", "_au")}
        existing_triggers = {
            row[0]
            for row in db.execute(
                "select name from sqlite_master where type = 'trigger' and tbl_name = ?",
                (table_name,),
            ).fetchall()
        }
        has_triggers = existing_triggers.issuperset(expected_triggers)
        if has_triggers != create_triggers:
            should_recreate = True
        if not should_recreate:
            return

    if should_recreate:
        disable_fts(db, table_name)

    db.executescript(create_fts_sql)
    populate_fts(db, table_name, columns)

    if create_triggers:
        old_cols = ", ".join("old.{}".format(quote_identifier(c)) for c in columns)
        new_cols = ", ".join("new.{}".format(quote_identifier(c)) for c in columns)
        columns_quoted = ", ".join(quote_identifier(c) for c in columns)
        table = quote_identifier(table_name)
        table_fts = quote_identifier(table_name + "_fts")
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
                table_ai=quote_identifier(table_name + "_ai"),
                table_ad=quote_identifier(table_name + "_ad"),
                table_au=quote_identifier(table_name + "_au"),
                columns=columns_quoted,
                old_cols=old_cols,
                new_cols=new_cols,
            )
        )
        db.executescript(triggers)

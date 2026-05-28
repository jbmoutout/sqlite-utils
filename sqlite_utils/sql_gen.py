from __future__ import annotations

import itertools
import os
import re
import textwrap
from collections.abc import Iterable, Sequence
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

SQLITE_MAX_VARS = 999

_quote_fts_re = re.compile(r'\s+|(".*?")')

_COUNTS_TABLE_CREATE_SQL = """\
CREATE TABLE IF NOT EXISTS "{}"(
   "table" TEXT PRIMARY KEY,
   count INTEGER DEFAULT 0
);"""


def quote_identifier(identifier: str) -> str:
    return '"{}"'.format(identifier.replace('"', '""'))


class SQLGenerator:
    def __init__(
        self,
        *,
        supports_strict: bool = False,
        supports_on_conflict: bool = False,
        use_old_upsert: bool = False,
        quote_str: Optional[Callable[[str], str]] = None,
    ):
        self.supports_strict = supports_strict
        self.supports_on_conflict = supports_on_conflict
        self.use_old_upsert = use_old_upsert
        self._quote_str = quote_str or (
            lambda v: "'{}'".format(str(v).replace("'", "''")) if not isinstance(v, (int, float))
            else str(v)
        )

    def quote_default_value(self, value: object) -> str:
        s = str(value)
        if any(
            [
                s.startswith("'") and s.endswith("'"),
                s.startswith('"') and s.endswith('"'),
            ]
        ):
            return s
        if s.upper() in ("CURRENT_TIME", "CURRENT_DATE", "CURRENT_TIMESTAMP"):
            return s
        if s.endswith(")"):
            return "({})".format(s)
        return self._quote_str(value)

    @staticmethod
    def quote_fts(query: str) -> str:
        if query.count('"') % 2:
            query += '"'
        bits = _quote_fts_re.split(query)
        bits = [b for b in bits if b and b != '""']
        return " ".join(
            '"{}"'.format(bit) if not bit.startswith('"') else bit for bit in bits
        )

    def create_table_sql(
        self,
        name: str,
        columns: Dict[str, Any],
        pk: Optional[Any] = None,
        foreign_keys: Optional[List[Any]] = None,
        column_order: Optional[List[str]] = None,
        not_null: Optional[Iterable[str]] = None,
        defaults: Optional[Dict[str, Any]] = None,
        hash_id: Optional[str] = None,
        hash_id_columns: Optional[Iterable[str]] = None,
        if_not_exists: bool = False,
        strict: bool = False,
        column_type_mapping: Optional[Dict[Any, str]] = None,
    ) -> str:
        if hash_id_columns and (hash_id is None):
            hash_id = "id"
        foreign_keys_by_column = {fk.column: fk for fk in (foreign_keys or [])}
        mapping = column_type_mapping or {}

        not_null = not_null or set()
        defaults = defaults or {}

        column_items = list(columns.items())
        if column_order is not None:
            def sort_key(p):
                return column_order.index(p[0]) if p[0] in column_order else 999
            column_items.sort(key=sort_key)

        if hash_id:
            column_items.insert(0, (hash_id, str))
            pk = hash_id

        column_defs = []
        single_pk = None
        if isinstance(pk, list) and len(pk) == 1 and isinstance(pk[0], str):
            pk = pk[0]
        if isinstance(pk, str):
            single_pk = pk
            if pk not in [c[0] for c in column_items]:
                column_items.insert(0, (pk, int))

        for column_name, column_type in column_items:
            column_extras = []
            if column_name == single_pk:
                column_extras.append("PRIMARY KEY")
            if column_name in not_null:
                column_extras.append("NOT NULL")
            if column_name in defaults and defaults[column_name] is not None:
                column_extras.append(
                    "DEFAULT {}".format(self.quote_default_value(defaults[column_name]))
                )
            if column_name in foreign_keys_by_column:
                fk = foreign_keys_by_column[column_name]
                column_extras.append(
                    "REFERENCES {}({})".format(
                        quote_identifier(fk.other_table),
                        quote_identifier(fk.other_column),
                    )
                )
            column_type_str = mapping.get(column_type, "TEXT")
            if strict and column_type_str == "FLOAT":
                column_type_str = "REAL"
            column_defs.append(
                "   {} {column_type}{column_extras}".format(
                    quote_identifier(column_name),
                    column_type=column_type_str,
                    column_extras=(
                        (" " + " ".join(column_extras)) if column_extras else ""
                    ),
                )
            )

        extra_pk = ""
        if single_pk is None and pk and len(pk) > 1:
            extra_pk = ",\n   PRIMARY KEY ({pks})".format(
                pks=", ".join([quote_identifier(p) for p in pk])
            )
        columns_sql = ",\n".join(column_defs)
        sql = """CREATE TABLE {if_not_exists}{table} (
{columns_sql}{extra_pk}
){strict};
        """.format(
            if_not_exists="IF NOT EXISTS " if if_not_exists else "",
            table=quote_identifier(name),
            columns_sql=columns_sql,
            extra_pk=extra_pk,
            strict=" STRICT" if strict and self.supports_strict else "",
        )
        return sql

    def build_insert_queries(
        self,
        table_name: str,
        all_columns: List[str],
        values: List[List[Any]],
        *,
        pk: Any = None,
        upsert: bool = False,
        replace: bool = False,
        ignore: bool = False,
        not_null: Optional[Iterable[str]] = None,
        conversions: Optional[Dict[str, str]] = None,
    ) -> List[Tuple[str, List[Any]]]:
        conversions = conversions or {}
        columns_sql = ", ".join(quote_identifier(c) for c in all_columns)
        placeholder_expr = ", ".join(conversions.get(c, "?") for c in all_columns)
        row_placeholders_sql = ", ".join(f"({placeholder_expr})" for _ in values)
        flat_params = list(itertools.chain.from_iterable(values))

        if replace:
            sql = (
                f"INSERT OR REPLACE INTO {quote_identifier(table_name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql}"
            )
            return [(sql, flat_params)]

        if not upsert:
            or_ignore = ""
            if ignore:
                or_ignore = " OR IGNORE"
            sql = (
                f"INSERT{or_ignore} INTO {quote_identifier(table_name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql}"
            )
            return [(sql, flat_params)]

        pk_cols = [pk] if isinstance(pk, str) else list(pk)
        non_pk_cols = [c for c in all_columns if c not in pk_cols]
        conflict_sql = ", ".join(quote_identifier(c) for c in pk_cols)

        if self.supports_on_conflict and not self.use_old_upsert:
            if non_pk_cols:
                assignments = []
                for c in non_pk_cols:
                    c_quoted = quote_identifier(c)
                    if c in conversions:
                        assignments.append(
                            f"{c_quoted} = {conversions[c].replace('?', f'excluded.{c_quoted}')}"
                        )
                    else:
                        assignments.append(f"{c_quoted} = excluded.{c_quoted}")
                do_clause = "DO UPDATE SET " + ", ".join(assignments)
            else:
                do_clause = "DO NOTHING"
            sql = (
                f"INSERT INTO {quote_identifier(table_name)} ({columns_sql}) "
                f"VALUES {row_placeholders_sql} "
                f"ON CONFLICT({conflict_sql}) {do_clause}"
            )
            return [(sql, flat_params)]

        queries_and_params = []
        if isinstance(pk, str):
            pks_list = [pk]
        else:
            pks_list = pk
        not_null_set = set(not_null) if not_null else set()
        for record_values in values:
            record = dict(zip(all_columns, record_values))
            placeholders = list(pks_list)
            if not_null_set:
                placeholders.extend(not_null_set)
            sql = (
                "INSERT OR IGNORE INTO {table}({cols}) VALUES({placeholders});".format(
                    table=quote_identifier(table_name),
                    cols=", ".join([quote_identifier(p) for p in placeholders]),
                    placeholders=", ".join(["?" for _ in placeholders]),
                )
            )
            queries_and_params.append(
                (sql, [record[col] for col in pks_list] + ["" for _ in not_null_set])
            )
            set_cols = [col for col in all_columns if col not in pks_list]
            if set_cols:
                sql2 = "UPDATE {} SET {pairs} WHERE {wheres}".format(
                    quote_identifier(table_name),
                    pairs=", ".join(
                        "{} = {}".format(
                            quote_identifier(col), conversions.get(col, "?")
                        )
                        for col in set_cols
                    ),
                    wheres=" AND ".join(
                        "{} = ?".format(quote_identifier(p)) for p in pks_list
                    ),
                )
                queries_and_params.append(
                    (
                        sql2,
                        [record[col] for col in set_cols]
                        + [record[p] for p in pks_list],
                    )
                )
        return queries_and_params

    def search_sql(
        self,
        table_name: str,
        fts_table: str,
        virtual_table_using: Optional[str],
        *,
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
        fts_table_quoted = quote_identifier(fts_table)
        if virtual_table_using == "FTS5":
            rank_implementation = "{}.rank".format(fts_table_quoted)
        else:
            rank_implementation = "rank_bm25(matchinfo({}, 'pcnalx'))".format(
                fts_table_quoted
            )
        sql_template = textwrap.dedent("""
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
        if include_rank:
            columns_with_prefix_sql += ",\n    " + rank_implementation + " rank"
        limit_offset = ""
        if limit is not None:
            limit_offset += " limit {}".format(limit)
        if offset is not None:
            limit_offset += " offset {}".format(offset)
        return sql_template.format(
            dbtable=quote_identifier(table_name),
            where_clause="\n    where {}".format(where) if where else "",
            original=original_quoted,
            columns=columns_sql,
            columns_with_prefix=columns_with_prefix_sql,
            fts_table=fts_table_quoted,
            order_by=order_by or rank_implementation,
            limit_offset=limit_offset.strip(),
        ).strip()

    def enable_fts_sql(
        self,
        table_name: str,
        columns: Iterable[str],
        fts_version: str = "FTS5",
        tokenize: Optional[str] = None,
    ) -> str:
        return textwrap.dedent("""
            CREATE VIRTUAL TABLE {table_fts} USING {fts_version} (
                {columns},{tokenize}
                content={table}
            )
        """).strip().format(
            table=quote_identifier(table_name),
            table_fts=quote_identifier(table_name + "_fts"),
            columns=", ".join(quote_identifier(c) for c in columns),
            fts_version=fts_version,
            tokenize="\n    tokenize='{}',".format(tokenize) if tokenize else "",
        )

    def enable_fts_triggers_sql(
        self,
        table_name: str,
        columns: Iterable[str],
    ) -> str:
        columns_list = list(columns)
        old_cols = ", ".join("old.{}".format(quote_identifier(c)) for c in columns_list)
        new_cols = ", ".join("new.{}".format(quote_identifier(c)) for c in columns_list)
        columns_quoted = ", ".join(quote_identifier(c) for c in columns_list)
        table = quote_identifier(table_name)
        table_fts = quote_identifier(table_name + "_fts")
        return textwrap.dedent("""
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
        """).strip().format(
            table=table,
            table_fts=table_fts,
            table_ai=quote_identifier(table_name + "_ai"),
            table_ad=quote_identifier(table_name + "_ad"),
            table_au=quote_identifier(table_name + "_au"),
            columns=columns_quoted,
            old_cols=old_cols,
            new_cols=new_cols,
        )

    def populate_fts_sql(
        self,
        table_name: str,
        columns: Iterable[str],
    ) -> str:
        columns_quoted = ", ".join(quote_identifier(c) for c in columns)
        return textwrap.dedent("""
            INSERT INTO {table_fts} (rowid, {columns})
                SELECT rowid, {columns} FROM {table};
        """).strip().format(
            table=quote_identifier(table_name),
            table_fts=quote_identifier(table_name + "_fts"),
            columns=columns_quoted,
        )

    def enable_counts_sql(
        self,
        table_name: str,
        counts_table_name: str = "_counts",
    ) -> str:
        table_quoted = quote_identifier(table_name)
        counts_table_quoted = quote_identifier(counts_table_name)
        table_quoted_str = self._quote_str(table_name)
        return textwrap.dedent("""
        {create_counts_table}
        CREATE TRIGGER IF NOT EXISTS {trigger_insert} AFTER INSERT ON {table}
        BEGIN
            INSERT OR REPLACE INTO {counts_table}
            VALUES (
                {table_quoted_str},
                COALESCE(
                    (SELECT count FROM {counts_table} WHERE "table" = {table_quoted_str}),
                0
                ) + 1
            );
        END;
        CREATE TRIGGER IF NOT EXISTS {trigger_delete} AFTER DELETE ON {table}
        BEGIN
            INSERT OR REPLACE INTO {counts_table}
            VALUES (
                {table_quoted_str},
                COALESCE(
                    (SELECT count FROM {counts_table} WHERE "table" = {table_quoted_str}),
                0
                ) - 1
            );
        END;
        INSERT OR REPLACE INTO _counts VALUES ({table_quoted_str}, (select count(*) from {table}));
        """).strip().format(
            create_counts_table=_COUNTS_TABLE_CREATE_SQL.format(counts_table_name),
            counts_table=counts_table_quoted,
            table=table_quoted,
            table_quoted_str=table_quoted_str,
            trigger_insert=quote_identifier(
                table_name + counts_table_name + "_insert"
            ),
            trigger_delete=quote_identifier(
                table_name + counts_table_name + "_delete"
            ),
        )

    def transform_sql(
        self,
        table_name: str,
        types: Optional[dict] = None,
        rename: Optional[dict] = None,
        drop: Optional[Iterable] = None,
        pk: Any = None,
        not_null: Optional[Iterable[str]] = None,
        defaults: Optional[Dict[str, Any]] = None,
        *,
        existing_columns_dict: Dict[str, Any],
        existing_foreign_keys: List[Any],
        existing_column_objects: List[Any],
        existing_indexes: List[Any],
        existing_strict: bool,
        column_order: Optional[List[str]] = None,
        tmp_suffix: Optional[str] = None,
        keep_table: Optional[str] = None,
        column_type_mapping: Optional[Dict[Any, str]] = None,
    ) -> List[str]:
        types = types or {}
        rename = rename or {}
        drop = drop or set()

        current_column_pairs = list(existing_columns_dict.items())
        new_column_pairs = []
        copy_from_to = {column: column for column, _ in current_column_pairs}
        for name, type_ in current_column_pairs:
            type_ = types.get(name) or type_
            if name in drop:
                del [copy_from_to[name]]
                continue
            new_name = rename.get(name) or name
            new_column_pairs.append((new_name, type_))
            copy_from_to[name] = new_name

        new_table_name = "{}_new_{}".format(
            table_name, tmp_suffix or os.urandom(6).hex()
        )

        pks_renamed = tuple(
            rename.get(p.name) or p.name for p in existing_column_objects if p.is_pk
        )
        if len(pks_renamed) == 1:
            transform_pk = pks_renamed[0]
        else:
            transform_pk = pks_renamed

        create_table_not_null = {
            rename.get(c.name) or c.name
            for c in existing_column_objects
            if c.notnull
            if c.name not in drop
        }
        if isinstance(not_null, dict):
            for key, value in not_null.items():
                key = rename.get(key) or key
                if value is False and key in create_table_not_null:
                    create_table_not_null.remove(key)
                else:
                    create_table_not_null.add(key)
        elif isinstance(not_null, set):
            create_table_not_null.update((rename.get(k) or k) for k in not_null)

        create_table_defaults = {
            (rename.get(c.name) or c.name): c.default_value
            for c in existing_column_objects
            if c.default_value is not None and c.name not in drop
        }
        if defaults is not None:
            create_table_defaults.update(
                {rename.get(c) or c: v for c, v in defaults.items()}
            )

        if column_order is not None:
            column_order = [rename.get(col) or col for col in column_order]

        sqls = []
        sqls.append(
            self.create_table_sql(
                new_table_name,
                dict(new_column_pairs),
                pk=transform_pk,
                not_null=create_table_not_null,
                defaults=create_table_defaults,
                foreign_keys=existing_foreign_keys,
                column_order=column_order,
                strict=existing_strict,
                column_type_mapping=column_type_mapping,
            ).strip()
        )

        new_cols = []
        old_cols = []
        for from_, to_ in copy_from_to.items():
            old_cols.append(from_)
            new_cols.append(to_)
        if "rowid" not in new_cols:
            new_cols.insert(0, "rowid")
            old_cols.insert(0, "rowid")
        copy_sql = "INSERT INTO {} ({new_cols})\n   SELECT {old_cols} FROM {};".format(
            quote_identifier(new_table_name),
            quote_identifier(table_name),
            old_cols=", ".join(quote_identifier(col) for col in old_cols),
            new_cols=", ".join(quote_identifier(col) for col in new_cols),
        )
        sqls.append(copy_sql)
        if keep_table:
            sqls.append(
                "ALTER TABLE {} RENAME TO {};".format(
                    quote_identifier(table_name), quote_identifier(keep_table)
                )
            )
        else:
            sqls.append("DROP TABLE {};".format(quote_identifier(table_name)))
        sqls.append(
            "ALTER TABLE {} RENAME TO {};".format(
                quote_identifier(new_table_name), quote_identifier(table_name)
            )
        )
        for index in existing_indexes:
            if index.origin != "pk":
                for col in index.columns:
                    if col in rename.keys() or col in drop:
                        raise ValueError(
                            f"Index '{index.name}' column '{col}' is not in updated table"
                        )
        return sqls

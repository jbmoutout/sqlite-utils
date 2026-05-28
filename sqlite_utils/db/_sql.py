import datetime
import decimal
import itertools
import os
import textwrap
import uuid
from collections import namedtuple
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    Union,
)

try:
    import numpy as np  # type: ignore
except ImportError:
    np = None  # type: ignore

try:
    import pandas as pd  # type: ignore
except ImportError:
    pd = None  # type: ignore


ForeignKey = namedtuple(
    "ForeignKey", ("table", "column", "other_table", "other_column")
)
Index = namedtuple("Index", ("seq", "name", "unique", "origin", "partial", "columns"))
XIndex = namedtuple("XIndex", ("name", "columns"))
XIndexColumn = namedtuple(
    "XIndexColumn", ("seqno", "cid", "name", "desc", "coll", "key")
)
Trigger = namedtuple("Trigger", ("name", "table", "sql"))


class TransformError(Exception):
    pass


class DescIndex(str):
    pass


class Default:
    pass


DEFAULT = Default()

ForeignKeyIndicator = Union[
    str,
    ForeignKey,
    Tuple[str, str],
    Tuple[str, str, str],
    Tuple[str, str, str, str],
]

ForeignKeysType = Union[Iterable[ForeignKeyIndicator], List[ForeignKeyIndicator]]


COLUMN_TYPE_MAPPING: Dict[Any, str] = {
    float: "REAL",
    int: "INTEGER",
    bool: "INTEGER",
    str: "TEXT",
    dict: "TEXT",
    tuple: "TEXT",
    list: "TEXT",
    bytes.__class__: "BLOB",
    bytes: "BLOB",
    memoryview: "BLOB",
    datetime.datetime: "TEXT",
    datetime.date: "TEXT",
    datetime.time: "TEXT",
    datetime.timedelta: "TEXT",
    decimal.Decimal: "REAL",
    None.__class__: "TEXT",
    uuid.UUID: "TEXT",
    "TEXT": "TEXT",
    "INTEGER": "INTEGER",
    "FLOAT": "FLOAT",
    "REAL": "REAL",
    "BLOB": "BLOB",
    "text": "TEXT",
    "str": "TEXT",
    "integer": "INTEGER",
    "int": "INTEGER",
    "float": "REAL",
    "real": "REAL",
    "blob": "BLOB",
    "bytes": "BLOB",
}
if np:
    try:
        COLUMN_TYPE_MAPPING.update(
            {
                np.int8: "INTEGER",
                np.int16: "INTEGER",
                np.int32: "INTEGER",
                np.int64: "INTEGER",
                np.uint8: "INTEGER",
                np.uint16: "INTEGER",
                np.uint32: "INTEGER",
                np.uint64: "INTEGER",
                np.float16: "REAL",
                np.float32: "REAL",
                np.float64: "REAL",
            }
        )
    except AttributeError:
        pass
if pd:
    COLUMN_TYPE_MAPPING.update({pd.Timestamp: "TEXT"})  # type: ignore


def quote_identifier(identifier: str) -> str:
    return '"{}"'.format(identifier.replace('"', '""'))


def fts_search_sql(
    table_name: str,
    columns: Optional[Iterable[str]] = None,
    order_by: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
    where: Optional[str] = None,
    include_rank: bool = False,
    fts_table: str = "",
    virtual_table_using: str = "FTS5",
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
    if include_rank:
        columns_with_prefix_sql += ",\n    " + rank_implementation + " rank"
    limit_offset = ""
    if limit is not None:
        limit_offset += " limit {}".format(limit)
    if offset is not None:
        limit_offset += " offset {}".format(offset)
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


def create_index_sql(
    table_name: str,
    columns: Iterable[Union[str, DescIndex]],
    index_name: Optional[str] = None,
    unique: bool = False,
    if_not_exists: bool = False,
) -> str:
    if index_name is None:
        index_name = "idx_{}_{}".format(
            table_name.replace(" ", "_"), "_".join(str(c) for c in columns)
        )
    columns_sql: List[str] = []
    for column in columns:
        if isinstance(column, DescIndex):
            columns_sql.append("{} desc".format(quote_identifier(column)))
        else:
            columns_sql.append(quote_identifier(column))
    created_index_name = index_name
    sql = (
        textwrap.dedent("""
        CREATE {unique}INDEX {if_not_exists}{index_name}
            ON {table_name} ({columns});
    """)
        .strip()
        .format(
            index_name=quote_identifier(created_index_name),
            table_name=quote_identifier(table_name),
            columns=", ".join(columns_sql),
            unique="UNIQUE " if unique else "",
            if_not_exists="IF NOT EXISTS " if if_not_exists else "",
        )
    )
    return sql


def create_table_sql(
    name: str,
    columns: Dict[str, Any],
    pk: Optional[Any] = None,
    foreign_keys: Optional[Iterable[ForeignKey]] = None,
    column_order: Optional[List[str]] = None,
    not_null: Optional[Iterable[str]] = None,
    defaults: Optional[Dict[str, Any]] = None,
    hash_id: Optional[str] = None,
    hash_id_columns: Optional[Iterable[str]] = None,
    if_not_exists: bool = False,
    strict: bool = False,
    supports_strict: bool = True,
    quote_default_value: Optional[Callable[[Any], str]] = None,
) -> str:
    if hash_id_columns and (hash_id is None):
        hash_id = "id"
    foreign_keys_by_column = {fk.column: fk for fk in (foreign_keys or [])}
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
    column_defs: List[str] = []
    single_pk = None
    if isinstance(pk, list) and len(pk) == 1 and isinstance(pk[0], str):
        pk = pk[0]
    if isinstance(pk, str):
        single_pk = pk
        if pk not in [c[0] for c in column_items]:
            column_items.insert(0, (pk, int))
    for column_name, column_type in column_items:
        column_extras: List[str] = []
        if column_name == single_pk:
            column_extras.append("PRIMARY KEY")
        if column_name in not_null:
            column_extras.append("NOT NULL")
        if column_name in defaults and defaults[column_name] is not None:
            dv = defaults[column_name]
            if quote_default_value:
                column_extras.append(
                    "DEFAULT {}".format(quote_default_value(dv))
                )
            else:
                column_extras.append("DEFAULT {}".format(dv))
        if column_name in foreign_keys_by_column:
            column_extras.append(
                "REFERENCES {}({})".format(
                    quote_identifier(
                        foreign_keys_by_column[column_name].other_table
                    ),
                    quote_identifier(
                        foreign_keys_by_column[column_name].other_column
                    ),
                )
            )
        column_type_str = COLUMN_TYPE_MAPPING[column_type]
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
        strict=" STRICT" if strict and supports_strict else "",
    )
    return sql


def transform_sql(
    name: str,
    current_columns: List[Tuple[str, Any]],
    current_foreign_keys: List[ForeignKey],
    current_pk_columns: List[str],
    current_not_null_cols: List[str],
    current_defaults: Dict[str, Any],
    is_strict: bool,
    *,
    types: Optional[Dict[str, Any]] = None,
    rename: Optional[Dict[str, str]] = None,
    drop: Optional[Iterable[str]] = None,
    pk: Optional[Any] = DEFAULT,
    not_null: Optional[Iterable[str]] = None,
    defaults: Optional[Dict[str, Any]] = None,
    drop_foreign_keys: Optional[Iterable[str]] = None,
    add_foreign_keys: Optional[List[ForeignKey]] = None,
    foreign_keys: Optional[Iterable[ForeignKey]] = None,
    column_order: Optional[List[str]] = None,
    tmp_suffix: Optional[str] = None,
    keep_table: Optional[str] = None,
    supports_strict: bool = True,
    quote_default_value: Optional[Callable[[Any], str]] = None,
) -> List[str]:
    types = types or {}
    rename = rename or {}
    drop = drop or set()

    create_table_foreign_keys: List[ForeignKey] = []

    if foreign_keys is not None:
        create_table_foreign_keys.extend(foreign_keys)
    else:
        for fk in current_foreign_keys:
            if (drop_foreign_keys is None) or (fk.column not in drop_foreign_keys):
                create_table_foreign_keys.append(
                    ForeignKey(
                        fk.table,
                        rename.get(fk.column) or fk.column,
                        fk.other_table,
                        fk.other_column,
                    )
                )
        if add_foreign_keys is not None:
            for fk in add_foreign_keys:
                create_table_foreign_keys.append(
                    ForeignKey(
                        name,
                        rename.get(fk.column) or fk.column,
                        fk.other_table,
                        fk.other_column,
                    )
                )

    new_table_name = "{}_new_{}".format(
        name, tmp_suffix or os.urandom(6).hex()
    )

    column_pairs: List[Tuple[str, Any]] = []
    copy_from_to: Dict[str, str] = {}
    for col_name, col_type in current_columns:
        resolved_type = types.get(col_name) or col_type
        if col_name in drop:
            continue
        new_name = rename.get(col_name) or col_name
        column_pairs.append((new_name, resolved_type))
        copy_from_to[col_name] = new_name

    resolved_pk = pk
    if resolved_pk is DEFAULT:
        pks_renamed = tuple(
            rename.get(p) or p for p in current_pk_columns
        )
        if len(pks_renamed) == 1:
            resolved_pk = pks_renamed[0]
        else:
            resolved_pk = pks_renamed

    create_table_not_null: set = set()
    for col_name in current_not_null_cols:
        if col_name not in drop:
            create_table_not_null.add(rename.get(col_name) or col_name)

    if isinstance(not_null, dict):
        for key, value in not_null.items():
            key = rename.get(key) or key
            if value is False and key in create_table_not_null:
                create_table_not_null.remove(key)
            else:
                create_table_not_null.add(key)
    elif isinstance(not_null, set):
        create_table_not_null.update((rename.get(k) or k) for k in not_null)
    elif not not_null:
        pass
    else:
        assert False, "not_null must be a dict or a set or None, it was {}".format(
            repr(not_null)
        )

    create_table_defaults: Dict[str, Any] = {}
    for col_name, dv in current_defaults.items():
        if col_name not in drop and dv is not None:
            create_table_defaults[rename.get(col_name) or col_name] = dv
    if defaults is not None:
        create_table_defaults.update(
            {rename.get(c) or c: v for c, v in defaults.items()}
        )

    if column_order is not None:
        column_order = [rename.get(col) or col for col in column_order]

    sqls: List[str] = []
    sqls.append(
        create_table_sql(
            new_table_name,
            dict(column_pairs),
            pk=resolved_pk,
            not_null=create_table_not_null,
            defaults=create_table_defaults,
            foreign_keys=create_table_foreign_keys,
            column_order=column_order,
            strict=is_strict,
            supports_strict=supports_strict,
            quote_default_value=quote_default_value,
        ).strip()
    )

    new_cols: List[str] = []
    old_cols: List[str] = []
    for from_, to_ in copy_from_to.items():
        old_cols.append(from_)
        new_cols.append(to_)
    if "rowid" not in new_cols:
        new_cols.insert(0, "rowid")
        old_cols.insert(0, "rowid")
    copy_sql = "INSERT INTO {} ({new_cols})\n   SELECT {old_cols} FROM {};".format(
        quote_identifier(new_table_name),
        quote_identifier(name),
        old_cols=", ".join(quote_identifier(col) for col in old_cols),
        new_cols=", ".join(quote_identifier(col) for col in new_cols),
    )
    sqls.append(copy_sql)

    if keep_table:
        sqls.append(
            "ALTER TABLE {} RENAME TO {};".format(
                quote_identifier(name), quote_identifier(keep_table)
            )
        )
    else:
        sqls.append("DROP TABLE {};".format(quote_identifier(name)))
    sqls.append(
        "ALTER TABLE {} RENAME TO {};".format(
            quote_identifier(new_table_name), quote_identifier(name)
        )
    )

    return sqls


def build_insert_sql(
    table_name: str,
    all_columns: List[str],
    values: List[List[Any]],
    conversions: Dict[str, str],
    pk: Any,
    replace: bool = False,
    ignore: bool = False,
    upsert: bool = False,
    supports_on_conflict: bool = True,
    use_old_upsert: bool = False,
) -> Optional[List[Tuple[str, List[Any]]]]:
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
        or_ignore = " OR IGNORE" if ignore else ""
        sql = (
            f"INSERT{or_ignore} INTO {quote_identifier(table_name)} "
            f"({columns_sql}) VALUES {row_placeholders_sql}"
        )
        return [(sql, flat_params)]

    pk_cols = [pk] if isinstance(pk, str) else list(pk)
    non_pk_cols = [c for c in all_columns if c not in pk_cols]
    conflict_sql = ", ".join(quote_identifier(c) for c in pk_cols)

    if supports_on_conflict and not use_old_upsert:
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

    return None

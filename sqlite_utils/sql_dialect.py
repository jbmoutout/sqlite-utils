from __future__ import annotations

import datetime
import decimal
import importlib
import itertools
import os
import re
import textwrap
import uuid
from collections import namedtuple
from typing import (
    AbstractSet,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

_UNSET = object()

SQLITE_MAX_VARS = 999

_quote_fts_re = re.compile(r'\s+|(".*?")')

_virtual_table_using_re = re.compile(
    r"""
^
\s*CREATE\s+VIRTUAL\s+TABLE\s+
(
    '(?P<squoted_table>[^']*(?:''[^']*)*)' |
    "(?P<dquoted_table>[^"]*(?:""[^"]*)*)" |
    `(?P<backtick_table>[^`]+)`          |
    \[(?P<squarequoted_table>[^\]]+)\]   |
    (?P<identifier>
        [A-Za-z_\u0080-\uffff]
        [A-Za-z_\u0080-\uffff0-9\$]*
    )
)
\s+(IF\s+NOT\s+EXISTS\s+)?
USING\s+(?P<using>\w+)
""",
    re.VERBOSE | re.IGNORECASE,
)


def quote_identifier(identifier: str) -> str:
    return '"{}"'.format(identifier.replace('"', '""'))


def quote_fts(query: str) -> str:
    if query.count('"') % 2:
        query += '"'
    bits = _quote_fts_re.split(query)
    bits = [b for b in bits if b and b != '""']
    return " ".join(
        '"{}"'.format(bit) if not bit.startswith('"') else bit for bit in bits
    )


def quote_default_value(value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, bytes):
        return "X'{}'".format(value.hex())
    if isinstance(value, (int, float)):
        return str(value)
    value_str = str(value)
    if any(
        [
            value_str.startswith("'") and value_str.endswith("'"),
            value_str.startswith('"') and value_str.endswith('"'),
        ]
    ):
        return value_str
    if value_str.upper() in ("CURRENT_TIME", "CURRENT_DATE", "CURRENT_TIMESTAMP"):
        return value_str
    if value_str.endswith(")"):
        return "({})".format(value_str)
    return "'{}'".format(value_str.replace("'", "''"))


def resolve_extracts(
    extracts: Optional[Union[Dict[str, str], List[str], Tuple[str]]],
) -> dict:
    if extracts is None:
        extracts = {}
    if isinstance(extracts, (list, tuple)):
        extracts = {item: item for item in extracts}
    return extracts


_COUNTS_TABLE_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS "{}"(
   "table" TEXT PRIMARY KEY,
   count INTEGER DEFAULT 0
);
""".strip()

Column = namedtuple(
    "Column", ("cid", "name", "type", "notnull", "default_value", "is_pk")
)
ForeignKey = namedtuple(
    "ForeignKey", ("table", "column", "other_table", "other_column")
)
Index = namedtuple("Index", ("seq", "name", "unique", "origin", "partial", "columns"))
XIndex = namedtuple("XIndex", ("name", "columns"))
XIndexColumn = namedtuple(
    "XIndexColumn", ("seqno", "cid", "name", "desc", "coll", "key")
)
Trigger = namedtuple("Trigger", ("name", "table", "sql"))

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

# If numpy is available, add more types
np: Any = None
try:
    np = importlib.import_module("numpy")
except ImportError:
    np = None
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

# If pandas is available, add more types
pd: Any = None
try:
    pd = importlib.import_module("pandas")
except ImportError:
    pd = None
if pd:
    COLUMN_TYPE_MAPPING.update({pd.Timestamp: "TEXT"})


class InsertResult:
    __slots__ = ("sql", "params")

    def __init__(self, sql: str, params: Sequence[Any]):
        self.sql = sql
        self.params = params

    def __repr__(self) -> str:
        return "InsertResult(sql={!r}, params={!r})".format(self.sql, self.params)


class SqlGenerator:
    """Pure-computation SQL dialect builder. No state, no I/O, no db imports."""

    @staticmethod
    def create_table(
        table: str,
        columns: Dict[str, str],
        *,
        pk: Optional[Union[str, Sequence[str]]] = None,
        foreign_keys: Sequence[ForeignKey] = (),
        column_order: Optional[Sequence[str]] = None,
        not_null: AbstractSet[str] = None,
        defaults: Dict[str, Any] = None,
        if_not_exists: bool = False,
        strict: bool = False,
    ) -> str:
        """Return one CREATE TABLE statement.

        Caller pre-resolves:
          - COLUMN_TYPE_MAPPING type resolution
          - foreign_keys via resolve_foreign_keys()
          - extracts (creates extract tables, updates columns/foreign_keys)
          - hash_id column injection
        """
        if not_null is None:
            not_null = set()
        if defaults is None:
            defaults = {}
        cols = list(columns.items())
        if column_order is not None:
            col_order_map = {c: i for i, c in enumerate(column_order)}

            def sort_key(p):
                return col_order_map.get(p[0], 999)

            cols.sort(key=sort_key)
        foreign_keys_by_column = {fk.column: fk for fk in foreign_keys}
        single_pk = None
        if isinstance(pk, str):
            single_pk = pk
        column_defs = []
        for col_name, col_type in cols:
            extras = []
            if col_name == single_pk:
                extras.append("PRIMARY KEY")
            if col_name in not_null:
                extras.append("NOT NULL")
            if col_name in defaults and defaults[col_name] is not None:
                extras.append(
                    "DEFAULT {}".format(quote_default_value(defaults[col_name]))
                )
            if col_name in foreign_keys_by_column:
                fk = foreign_keys_by_column[col_name]
                extras.append(
                    "REFERENCES {}({})".format(
                        quote_identifier(fk.other_table),
                        quote_identifier(fk.other_column),
                    )
                )
            if strict and col_type == "FLOAT":
                col_type = "REAL"
            extras_str = (" " + " ".join(extras)) if extras else ""
            column_defs.append(
                "   {} {}{}".format(quote_identifier(col_name), col_type, extras_str)
            )
        extra_pk = ""
        if single_pk is None and pk and len(pk) > 1:
            extra_pk = ",\n   PRIMARY KEY ({})".format(
                ", ".join(quote_identifier(p) for p in pk)
            )
        columns_sql = ",\n".join(column_defs)
        sql = """CREATE TABLE {if_not_exists}{table} (
{columns_sql}{extra_pk}
){strict};
        """.format(
            if_not_exists="IF NOT EXISTS " if if_not_exists else "",
            table=quote_identifier(table),
            columns_sql=columns_sql,
            extra_pk=extra_pk,
            strict=" STRICT" if strict else "",
        )
        return sql

    @staticmethod
    def transform(
        table: str,
        current_columns: Sequence[Tuple[str, str]],
        current_pks: Sequence[str],
        current_not_null: AbstractSet[str],
        current_defaults: Dict[str, Any],
        current_foreign_keys: Sequence[ForeignKey],
        current_indexes: Sequence[Index],
        current_strict: bool,
        *,
        types: Optional[Dict[str, str]] = None,
        rename: Optional[Dict[str, str]] = None,
        drop: AbstractSet[str] = None,
        pk: Any = _UNSET,
        not_null: Union[Dict[str, bool], AbstractSet[str], None] = None,
        defaults: Optional[Dict[str, Any]] = None,
        drop_foreign_keys: AbstractSet[str] = None,
        add_foreign_keys: Sequence[ForeignKey] = None,
        foreign_keys: Optional[Sequence[ForeignKey]] = None,
        column_order: Optional[Sequence[str]] = None,
        tmp_suffix: Optional[str] = None,
        keep_table: Optional[str] = None,
    ) -> List[str]:
        """Return ordered list of SQL statements for the copy/rename transform.

        Returns statements in execution order:
          1. CREATE TABLE new_table (...)
          2. INSERT INTO new_table SELECT ... FROM old_table
          3. DROP TABLE old_table  (or ALTER TABLE old_table RENAME TO keep_table)
          4. ALTER TABLE new_table RENAME TO old_table

        The caller is responsible for:
          - Index SQL retrieval from sqlite_master (I/O)
          - Actual execution in a transaction
          - PRAGMA foreign_keys toggling
          - foreign_keys consistency checks
        """
        if types is None:
            types = {}
        if rename is None:
            rename = {}
        if drop is None:
            drop = set()
        if tmp_suffix is None:
            tmp_suffix = os.urandom(6).hex()

        create_table_foreign_keys: List[ForeignKeyIndicator] = []
        if foreign_keys is not None:
            if add_foreign_keys is not None:
                raise ValueError(
                    "Cannot specify both foreign_keys and add_foreign_keys"
                )
            if drop_foreign_keys is not None:
                raise ValueError(
                    "Cannot specify both foreign_keys and drop_foreign_keys"
                )
            create_table_foreign_keys.extend(foreign_keys)
        else:
            create_table_foreign_keys = []
            for fk in current_foreign_keys:
                skip = drop_foreign_keys is not None and fk.column in drop_foreign_keys
                if not skip:
                    create_table_foreign_keys.append(
                        ForeignKey(
                            fk.table,
                            rename.get(fk.column) or fk.column,
                            fk.other_table,
                            fk.other_column,
                        )
                    )
            if add_foreign_keys is not None:
                create_table_foreign_keys.extend(add_foreign_keys)

        new_table_name = "{}_new_{}".format(table, tmp_suffix)
        current_column_pairs = list(current_columns)
        new_column_pairs = []
        copy_from_to = {col: col for col, _ in current_column_pairs}
        for name, type_ in current_column_pairs:
            type_ = types.get(name) or type_
            if name in drop:
                del copy_from_to[name]
                continue
            new_name = rename.get(name) or name
            new_column_pairs.append((new_name, type_))
            copy_from_to[name] = new_name

        if pk is _UNSET:
            pks_renamed = tuple(rename.get(p) or p for p in current_pks)
            if len(pks_renamed) == 1:
                pk = pks_renamed[0]
            else:
                pk = pks_renamed

        create_table_not_null = {
            rename.get(c) or c
            for c in current_not_null
            if c not in drop
        }
        if isinstance(not_null, dict):
            for key, value in not_null.items():
                resolved = rename.get(key) or key
                if value is False and resolved in create_table_not_null:
                    create_table_not_null.remove(resolved)
                else:
                    create_table_not_null.add(resolved)
        elif isinstance(not_null, set):
            create_table_not_null.update(rename.get(k) or k for k in not_null)
        elif not_null is not None:
            raise ValueError(
                "not_null must be a dict or a set or None, got {}".format(
                    repr(not_null)
                )
            )

        create_table_defaults = {}
        new_defaults = defaults or {}
        for c, v in current_defaults.items():
            if c not in drop:
                create_table_defaults[rename.get(c) or c] = v
        create_table_defaults.update(
            {rename.get(c) or c: v for c, v in new_defaults.items()}
        )

        if column_order is not None:
            column_order = [rename.get(col) or col for col in column_order]

        new_columns_dict = {col: typ for col, typ in new_column_pairs}
        sqls = []
        sqls.append(
            SqlGenerator.create_table(
                new_table_name,
                new_columns_dict,
                pk=pk,
                not_null=create_table_not_null,
                defaults=create_table_defaults,
                foreign_keys=create_table_foreign_keys,
                column_order=column_order,
                strict=current_strict,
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
            quote_identifier(table),
            old_cols=", ".join(quote_identifier(col) for col in old_cols),
            new_cols=", ".join(quote_identifier(col) for col in new_cols),
        )
        sqls.append(copy_sql)

        if keep_table:
            sqls.append(
                "ALTER TABLE {} RENAME TO {};".format(
                    quote_identifier(table), quote_identifier(keep_table)
                )
            )
        else:
            sqls.append("DROP TABLE {};".format(quote_identifier(table)))
        sqls.append(
            "ALTER TABLE {} RENAME TO {};".format(
                quote_identifier(new_table_name), quote_identifier(table)
            )
        )
        for index in current_indexes:
            if index.origin != "pk":
                for col in index.columns:
                    if col in rename or col in drop:
                        raise ValueError(
                            "Index '{}' column '{}' is not in updated table '{}'. "
                            "You must manually drop this index prior to running this "
                            "transformation".format(
                                index.name, col, table
                            )
                        )
        return sqls

    @staticmethod
    def insert(
        table: str,
        columns: Sequence[str],
        values: Sequence[Sequence[Any]],
        *,
        pk: Optional[Union[str, Sequence[str]]] = None,
        upsert: bool = False,
        replace: bool = False,
        ignore: bool = False,
        conversions: Optional[Dict[str, str]] = None,
        not_null: AbstractSet[str] = None,
        use_on_conflict: bool = True,
    ) -> List[InsertResult]:
        """Return list of InsertResult statements for INSERT/REPLACE/UPSERT.

        Caller pre-resolves:
          - jsonify_if_needed() on each value
          - extract lookups (caller does the I/O)
          - row padding for missing columns, hash_id injection
          - flat param sequence

        Caller owns last_pk tracking after execution.
        """
        if conversions is None:
            conversions = {}
        if not_null is None:
            not_null = set()

        columns_sql = ", ".join(quote_identifier(c) for c in columns)
        placeholder_expr = ", ".join(conversions.get(c, "?") for c in columns)
        row_placeholders_sql = ", ".join(
            "({})".format(placeholder_expr) for _ in values
        )
        flat_params = list(itertools.chain.from_iterable(values))

        if replace:
            sql = (
                "INSERT OR REPLACE INTO {} ({}) VALUES {}".format(
                    quote_identifier(table), columns_sql, row_placeholders_sql
                )
            )
            return [InsertResult(sql, flat_params)]

        if not upsert:
            or_ignore = " OR IGNORE" if ignore else ""
            sql = (
                "INSERT{} INTO {} ({}) VALUES {}".format(
                    or_ignore, quote_identifier(table), columns_sql, row_placeholders_sql
                )
            )
            return [InsertResult(sql, flat_params)]

        pk_cols = [pk] if isinstance(pk, str) else list(pk)
        non_pk_cols = [c for c in columns if c not in pk_cols]
        conflict_sql = ", ".join(quote_identifier(c) for c in pk_cols)

        if use_on_conflict:
            if non_pk_cols:
                assignments = []
                for c in non_pk_cols:
                    c_quoted = quote_identifier(c)
                    if c in conversions:
                        assignments.append(
                            "{} = {}".format(
                                c_quoted,
                                conversions[c].replace(
                                    "?", "excluded.{}".format(c_quoted)
                                ),
                            )
                        )
                    else:
                        assignments.append("{} = excluded.{}".format(c_quoted, c_quoted))
                do_clause = "DO UPDATE SET " + ", ".join(assignments)
            else:
                do_clause = "DO NOTHING"
            sql = (
                "INSERT INTO {} ({}) VALUES {} ON CONFLICT({}) {}".format(
                    quote_identifier(table),
                    columns_sql,
                    row_placeholders_sql,
                    conflict_sql,
                    do_clause,
                )
            )
            return [InsertResult(sql, flat_params)]

        # Legacy upsert (SQLite < 3.24.0): INSERT OR IGNORE + UPDATE per row
        pks = pk_cols
        results = []
        for record_values in values:
            record = dict(zip(columns, record_values))
            placeholders = list(pks)
            if not_null:
                placeholders.extend(not_null)
            sql_insert = (
                "INSERT OR IGNORE INTO {table}({cols}) VALUES({placeholders});".format(
                    table=quote_identifier(table),
                    cols=", ".join(quote_identifier(p) for p in placeholders),
                    placeholders=", ".join("?" for _ in placeholders),
                )
            )
            results.append(
                InsertResult(
                    sql_insert,
                    [record[col] for col in pks] + ["" for _ in not_null],
                )
            )
            set_cols = [col for col in columns if col not in pks]
            if set_cols:
                sql_update = (
                    "UPDATE {} SET {pairs} WHERE {wheres};".format(
                        quote_identifier(table),
                        pairs=", ".join(
                            "{} = {}".format(
                                quote_identifier(col), conversions.get(col, "?")
                            )
                            for col in set_cols
                        ),
                        wheres=" AND ".join(
                            "{} = ?".format(quote_identifier(p)) for p in pks
                        ),
                    )
                )
                results.append(
                    InsertResult(
                        sql_update,
                        [record[col] for col in set_cols]
                        + [record[pk] for pk in pks],
                    )
                )
        return results

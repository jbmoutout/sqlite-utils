from __future__ import annotations

import os
import textwrap
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    Union,
)

from .db import (
    AlterError,
    BadMultiValues,
    BadPrimaryKey,
    COLUMN_TYPE_MAPPING,
    DEFAULT,
    Default,
    DescIndex,
    ForeignKey,
    ForeignKeysType,
    InvalidColumns,
    NoObviousTable,
    NoTable,
    quote_identifier,
    TransformError,
)
from .utils import (
    sqlite3,
    OperationalError,
    suggest_column_types,
)


class SchemaManager:
    """
    Manages schema-alter operations on a Table.

    Accessed via ``table.schema``.
    """

    def __init__(self, table: "Table") -> None:
        self.table = table

    # -- convenience accessors --

    @property
    def name(self) -> str:
        return self.table.name

    @property
    def db(self) -> "Database":
        return self.table.db

    # -- public methods --

    def add_column(
        self,
        col_name: str,
        col_type: Optional[Any] = None,
        fk: Optional[str] = None,
        fk_col: Optional[str] = None,
        not_null_default: Optional[Any] = None,
    ):
        if fk is not None:
            if fk not in self.db.table_names():
                raise AlterError("table '{}' does not exist".format(fk))
            if fk_col is not None:
                if fk_col not in self.db[fk].columns_dict:
                    raise AlterError(
                        "table '{}' has no column {}".format(fk, fk_col)
                    )
            else:
                pks = [c for c in self.db[fk].columns if c.is_pk]
                if pks:
                    fk_col = pks[0].name
                    col_type = pks[0].type
                else:
                    fk_col = "rowid"
                    col_type = "INTEGER"
        if col_type is None:
            col_type = str
        not_null_sql = None
        if not_null_default is not None:
            not_null_sql = "NOT NULL DEFAULT {}".format(
                self.db.quote_default_value(not_null_default)
            )
        sql = "ALTER TABLE {} ADD COLUMN {} {col_type}{not_null_default};".format(
            quote_identifier(self.name),
            quote_identifier(col_name),
            col_type=COLUMN_TYPE_MAPPING[col_type],
            not_null_default=(" " + not_null_sql) if not_null_sql else "",
        )
        self.db.execute(sql)
        if fk is not None:
            self.add_foreign_key(col_name, fk, fk_col)
        return self.table

    def add_foreign_key(
        self,
        column: str,
        other_table: Optional[str] = None,
        other_column: Optional[str] = None,
        ignore: bool = False,
    ):
        if column not in self.table.columns_dict:
            raise AlterError("No such column: {}".format(column))
        if other_table is None:
            other_table = self.guess_foreign_table(column)
        if other_column is None:
            other_column = self.guess_foreign_column(other_table)
        if (
            not [c for c in self.db[other_table].columns if c.name == other_column]
            and other_column != "rowid"
        ):
            raise AlterError(
                "No such column: {}.{}".format(other_table, other_column)
            )
        if any(
            fk
            for fk in self.table.foreign_keys
            if fk.column == column
            and fk.other_table == other_table
            and fk.other_column == other_column
        ):
            if ignore:
                return self
            else:
                raise AlterError(
                    "Foreign key already exists for {} => {}.{}".format(
                        column, other_table, other_column
                    )
                )
        self.db.add_foreign_keys([(self.name, column, other_table, other_column)])
        return self.table

    def guess_foreign_table(self, column: str) -> str:
        column = column.lower()
        possibilities = [column]
        if column.endswith("_id"):
            column_without_id = column[:-3]
            possibilities.append(column_without_id)
            if not column_without_id.endswith("s"):
                possibilities.append(column_without_id + "s")
        elif not column.endswith("s"):
            possibilities.append(column + "s")
        existing_tables = {t.lower(): t for t in self.db.table_names()}
        for table in possibilities:
            if table in existing_tables:
                return existing_tables[table]
        raise NoObviousTable(
            "No obvious foreign key table for column '{}' - tried {}".format(
                column, repr(possibilities)
            )
        )

    def guess_foreign_column(self, other_table: str) -> str:
        pks = [c for c in self.db[other_table].columns if c.is_pk]
        if len(pks) != 1:
            raise BadPrimaryKey(
                "Could not detect single primary key for table '{}'".format(
                    other_table
                )
            )
        else:
            return pks[0].name

    def create_index(
        self,
        columns: Iterable[Union[str, DescIndex]],
        index_name: Optional[str] = None,
        unique: bool = False,
        if_not_exists: bool = False,
        find_unique_name: bool = False,
        analyze: bool = False,
    ):
        if index_name is None:
            index_name = "idx_{}_{}".format(
                self.name.replace(" ", "_"), "_".join(columns)
            )
        columns_sql = []
        for column in columns:
            if isinstance(column, DescIndex):
                columns_sql.append("{} desc".format(quote_identifier(column)))
            else:
                columns_sql.append(quote_identifier(column))

        suffix = None
        created_index_name = None
        while True:
            created_index_name = (
                "{}_{}".format(index_name, suffix) if suffix else index_name
            )
            sql = (
                textwrap.dedent("""
                CREATE {unique}INDEX {if_not_exists}{index_name}
                    ON {table_name} ({columns});
            """)
                .strip()
                .format(
                    index_name=quote_identifier(created_index_name),
                    table_name=quote_identifier(self.name),
                    columns=", ".join(columns_sql),
                    unique="UNIQUE " if unique else "",
                    if_not_exists="IF NOT EXISTS " if if_not_exists else "",
                )
            )
            try:
                self.db.execute(sql)
                break
            except OperationalError as e:
                arg = e.args[0]
                if (
                    find_unique_name
                    and arg.startswith("index ")
                    and arg.endswith(" already exists")
                ):
                    if suffix is None:
                        suffix = 2
                    else:
                        suffix += 1
                    continue
                else:
                    raise e
        if analyze:
            self.db.analyze(created_index_name)
        return self.table

    def drop(self, ignore: bool = False) -> None:
        try:
            self.db.execute(
                "DROP TABLE {}".format(quote_identifier(self.name))
            )
        except sqlite3.OperationalError:
            if not ignore:
                raise

    def duplicate(self, new_name: str) -> "Table":
        if not self.table.exists():
            raise NoTable(f"Table {self.name} does not exist")
        with self.db.conn:
            sql = "CREATE TABLE {} AS SELECT * FROM {};".format(
                quote_identifier(new_name),
                quote_identifier(self.name),
            )
            self.db.execute(sql)
        return self.db.table(new_name)

    def transform(
        self,
        *,
        types: Optional[dict] = None,
        rename: Optional[dict] = None,
        drop: Optional[Iterable] = None,
        pk: Optional[Any] = DEFAULT,
        not_null: Optional[Iterable[str]] = None,
        defaults: Optional[Dict[str, Any]] = None,
        drop_foreign_keys: Optional[Iterable[str]] = None,
        add_foreign_keys: Optional[ForeignKeysType] = None,
        foreign_keys: Optional[ForeignKeysType] = None,
        column_order: Optional[List[str]] = None,
        keep_table: Optional[str] = None,
    ) -> "Table":
        assert self.table.exists(), "Cannot transform a table that doesn't exist yet"
        sqls = self.transform_sql(
            types=types,
            rename=rename,
            drop=drop,
            pk=pk,
            not_null=not_null,
            defaults=defaults,
            drop_foreign_keys=drop_foreign_keys,
            add_foreign_keys=add_foreign_keys,
            foreign_keys=foreign_keys,
            column_order=column_order,
            keep_table=keep_table,
        )
        pragma_foreign_keys_was_on = self.db.execute(
            "PRAGMA foreign_keys"
        ).fetchone()[0]
        try:
            if pragma_foreign_keys_was_on:
                self.db.execute("PRAGMA foreign_keys=0;")
            with self.db.conn:
                for sql in sqls:
                    self.db.execute(sql)
                if pragma_foreign_keys_was_on:
                    self.db.execute("PRAGMA foreign_key_check;")
        finally:
            if pragma_foreign_keys_was_on:
                self.db.execute("PRAGMA foreign_keys=1;")
        return self.table

    def transform_sql(
        self,
        *,
        types: Optional[dict] = None,
        rename: Optional[dict] = None,
        drop: Optional[Iterable] = None,
        pk: Optional[Any] = DEFAULT,
        not_null: Optional[Iterable[str]] = None,
        defaults: Optional[Dict[str, Any]] = None,
        drop_foreign_keys: Optional[Iterable] = None,
        add_foreign_keys: Optional[ForeignKeysType] = None,
        foreign_keys: Optional[ForeignKeysType] = None,
        column_order: Optional[List[str]] = None,
        tmp_suffix: Optional[str] = None,
        keep_table: Optional[str] = None,
    ) -> List[str]:
        types = types or {}
        rename = rename or {}
        drop = drop or set()

        create_table_foreign_keys: List[
            Union[Tuple[str, str], Tuple[str, str, str, str], ForeignKey]
        ] = []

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
            for fk in self.table.foreign_keys:
                if (drop_foreign_keys is None) or (
                    fk.column not in drop_foreign_keys
                ):
                    create_table_foreign_keys.append(
                        ForeignKey(
                            fk.table,
                            rename.get(fk.column) or fk.column,
                            fk.other_table,
                            fk.other_column,
                        )
                    )
            if add_foreign_keys is not None:
                for fk in self.db.resolve_foreign_keys(
                    self.name, add_foreign_keys
                ):
                    create_table_foreign_keys.append(
                        ForeignKey(
                            self.name,
                            rename.get(fk.column) or fk.column,
                            fk.other_table,
                            fk.other_column,
                        )
                    )

        new_table_name = "{}_new_{}".format(
            self.name, tmp_suffix or os.urandom(6).hex()
        )
        current_column_pairs = list(self.table.columns_dict.items())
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

        if pk is DEFAULT:
            pks_renamed = tuple(
                rename.get(p.name) or p.name
                for p in self.table.columns
                if p.is_pk
            )
            if len(pks_renamed) == 1:
                pk = pks_renamed[0]
            else:
                pk = pks_renamed

        create_table_not_null = {
            rename.get(c.name) or c.name
            for c in self.table.columns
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
            create_table_not_null.update(
                (rename.get(k) or k) for k in not_null
            )
        elif not not_null:
            pass
        else:
            assert False, "not_null must be a dict or a set or None, it was {}".format(
                repr(not_null)
            )

        create_table_defaults = {
            (rename.get(c.name) or c.name): c.default_value
            for c in self.table.columns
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
            self.db.create_table_sql(
                new_table_name,
                dict(new_column_pairs),
                pk=pk,
                not_null=create_table_not_null,
                defaults=create_table_defaults,
                foreign_keys=create_table_foreign_keys,
                column_order=column_order,
                strict=self.table.strict,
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
            quote_identifier(self.name),
            old_cols=", ".join(quote_identifier(col) for col in old_cols),
            new_cols=", ".join(quote_identifier(col) for col in new_cols),
        )
        sqls.append(copy_sql)

        if keep_table:
            sqls.append(
                "ALTER TABLE {} RENAME TO {};".format(
                    quote_identifier(self.name),
                    quote_identifier(keep_table),
                )
            )
        else:
            sqls.append(
                "DROP TABLE {};".format(quote_identifier(self.name))
            )

        sqls.append(
            "ALTER TABLE {} RENAME TO {};".format(
                quote_identifier(new_table_name),
                quote_identifier(self.name),
            )
        )

        for index in self.table.indexes:
            if index.origin != "pk":
                index_sql = self.db.execute(
                    """SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :index_name;""",
                    {"index_name": index.name},
                ).fetchall()[0][0]
                if index_sql is None:
                    raise TransformError(
                        f"Index '{index.name}' on table '{self.name}' does not have a "
                        "CREATE INDEX statement. You must manually drop this index prior to running this "
                        "transformation and manually recreate the new index after running this transformation."
                    )
                if keep_table:
                    sqls.append(
                        f"DROP INDEX IF EXISTS {quote_identifier(index.name)};"
                    )
                for col in index.columns:
                    if col in rename.keys() or col in drop:
                        raise TransformError(
                            f"Index '{index.name}' column '{col}' is not in updated table '{self.name}'. "
                            f"You must manually drop this index prior to running this transformation "
                            f"and manually recreate the new index after running this transformation. "
                            f"The original index sql statement is: `{index_sql}`. No changes have been applied to this table."
                        )
                sqls.append(index_sql)
        return sqls

    def extract(
        self,
        columns: Union[str, Iterable[str]],
        table: Optional[str] = None,
        fk_column: Optional[str] = None,
        rename: Optional[Dict[str, str]] = None,
    ) -> "Table":
        rename = rename or {}
        if isinstance(columns, str):
            columns = [columns]
        if not set(columns).issubset(self.table.columns_dict.keys()):
            raise InvalidColumns(
                "Invalid columns {} for table with columns {}".format(
                    columns, list(self.table.columns_dict.keys())
                )
            )
        table = table or "_".join(columns)
        lookup_table = self.db.table(table)
        fk_column = fk_column or "{}_id".format(table)
        magic_lookup_column = "{}_{}".format(fk_column, os.urandom(6).hex())

        lookup_columns_definition = {
            (rename.get(col) or col): typ
            for col, typ in self.table.columns_dict.items()
            if col in columns
        }
        if lookup_table.exists():
            if not set(lookup_columns_definition.items()).issubset(
                lookup_table.columns_dict.items()
            ):
                raise InvalidColumns(
                    "Lookup table {} already exists but does not have columns {}".format(
                        table, lookup_columns_definition
                    )
                )
        else:
            lookup_table.create(
                {
                    **{
                        "id": int,
                    },
                    **lookup_columns_definition,
                },
                pk="id",
            )
        lookup_columns = [(rename.get(col) or col) for col in columns]
        lookup_table.schema.create_index(
            lookup_columns, unique=True, if_not_exists=True
        )
        self.db.execute(
            "INSERT OR IGNORE INTO {} ({lookup_columns}) SELECT DISTINCT {table_cols} FROM {}".format(
                quote_identifier(table),
                quote_identifier(self.name),
                lookup_columns=", ".join(
                    quote_identifier(c) for c in lookup_columns
                ),
                table_cols=", ".join(
                    quote_identifier(c) for c in columns
                ),
            )
        )

        self.add_column(magic_lookup_column, int)

        self.db.execute(
            "UPDATE {} SET {} = (SELECT id FROM {} WHERE {where})".format(
                quote_identifier(self.name),
                quote_identifier(magic_lookup_column),
                quote_identifier(table),
                where=" AND ".join(
                    "{}.{} IS {}.{}".format(
                        quote_identifier(self.name),
                        quote_identifier(column),
                        quote_identifier(table),
                        quote_identifier(rename.get(column) or column),
                    )
                    for column in columns
                ),
            )
        )

        column_order = []
        for c in self.table.columns:
            if c.name in columns and magic_lookup_column not in column_order:
                column_order.append(magic_lookup_column)
            elif c.name == magic_lookup_column:
                continue
            else:
                column_order.append(c.name)

        self.transform(
            drop=set(columns),
            rename={magic_lookup_column: fk_column},
            column_order=column_order,
        )

        self.add_foreign_key(fk_column, table, "id")
        return self.table

    def add_missing_columns(
        self, records: Iterable[Dict[str, Any]]
    ) -> "Table":
        needed_columns = suggest_column_types(records)
        current_columns = {c.lower() for c in self.table.columns_dict}
        for col_name, col_type in needed_columns.items():
            if col_name.lower() not in current_columns:
                self.add_column(col_name, col_type)
        return self.table

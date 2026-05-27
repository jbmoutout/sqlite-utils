import os
from typing import Any, Dict, Iterable, List, Optional

from .db import (
    Column,
    Database,
    ForeignKey,
    ForeignKeyIndicator,
    ForeignKeysType,
    Index,
    TransformError,
    quote_identifier,
    DEFAULT,
)


def transform_sql(
    db: Database,
    table_name: str,
    columns: List[Column],
    columns_dict: Dict[str, type],
    foreign_keys: List[ForeignKey],
    indexes: List[Index],
    strict: bool,
    *,
    types: Optional[dict] = None,
    rename: Optional[dict] = None,
    drop: Optional[Iterable] = None,
    pk: Optional[Any] = DEFAULT,
    not_null: Optional[Iterable[str]] = None,
    defaults: Optional[Dict[str, Any]] = None,
    drop_foreign_keys: Optional[Iterable] = None,
    add_foreign_keys: Optional[ForeignKeysType] = None,
    foreign_keys_param: Optional[ForeignKeysType] = None,
    column_order: Optional[List[str]] = None,
    tmp_suffix: Optional[str] = None,
    keep_table: Optional[str] = None,
) -> List[str]:
    types = types or {}
    rename = rename or {}
    drop = drop or set()

    create_table_foreign_keys: List[ForeignKeyIndicator] = []

    if foreign_keys_param is not None:
        if add_foreign_keys is not None:
            raise ValueError("Cannot specify both foreign_keys and add_foreign_keys")
        if drop_foreign_keys is not None:
            raise ValueError("Cannot specify both foreign_keys and drop_foreign_keys")
        create_table_foreign_keys.extend(foreign_keys_param)
    else:
        create_table_foreign_keys = []
        for fk in foreign_keys:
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
            for fk in db.resolve_foreign_keys(table_name, add_foreign_keys):
                create_table_foreign_keys.append(
                    ForeignKey(
                        table_name,
                        rename.get(fk.column) or fk.column,
                        fk.other_table,
                        fk.other_column,
                    )
                )

    new_table_name = "{}_new_{}".format(table_name, tmp_suffix or os.urandom(6).hex())
    current_column_pairs = list(columns_dict.items())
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
        pks_renamed = tuple(rename.get(p.name) or p.name for p in columns if p.is_pk)
        if len(pks_renamed) == 1:
            pk = pks_renamed[0]
        else:
            pk = pks_renamed

    create_table_not_null = {
        rename.get(c.name) or c.name for c in columns if c.notnull if c.name not in drop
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
    elif not not_null:
        pass
    else:
        assert False, "not_null must be a dict or a set or None, it was {}".format(
            repr(not_null)
        )
    create_table_defaults = {
        (rename.get(c.name) or c.name): c.default_value
        for c in columns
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
        db.create_table_sql(
            new_table_name,
            dict(new_column_pairs),
            pk=pk,
            not_null=create_table_not_null,
            defaults=create_table_defaults,
            foreign_keys=create_table_foreign_keys,
            column_order=column_order,
            strict=strict,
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
    for index in indexes:
        if index.origin != "pk":
            index_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :index_name;",
                {"index_name": index.name},
            ).fetchall()[0][0]
            if index_sql is None:
                raise TransformError(
                    f"Index '{index.name}' on table '{table_name}' does not have a "
                    "CREATE INDEX statement. You must manually drop this index prior to running this "
                    "transformation and manually recreate the new index after running this transformation."
                )
            if keep_table:
                sqls.append(f"DROP INDEX IF EXISTS {quote_identifier(index.name)};")
            for col in index.columns:
                if col in rename.keys() or col in drop:
                    raise TransformError(
                        f"Index '{index.name}' column '{col}' is not in updated table '{table_name}'. "
                        f"You must manually drop this index prior to running this transformation "
                        f"and manually recreate the new index after running this transformation. "
                        f"The original index sql statement is: `{index_sql}`. No changes have been applied to this table."
                    )
            sqls.append(index_sql)
    return sqls


def transform(
    db: Database,
    table_name: str,
    columns: List[Column],
    columns_dict: Dict[str, type],
    existing_foreign_keys: List[ForeignKey],
    indexes: List[Index],
    strict: bool,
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
) -> None:
    sqls = transform_sql(
        db,
        table_name,
        columns,
        columns_dict,
        existing_foreign_keys,
        indexes,
        strict,
        types=types,
        rename=rename,
        drop=drop,
        pk=pk,
        not_null=not_null,
        defaults=defaults,
        drop_foreign_keys=drop_foreign_keys,
        add_foreign_keys=add_foreign_keys,
        foreign_keys_param=foreign_keys,
        column_order=column_order,
        keep_table=keep_table,
    )
    pragma_foreign_keys_was_on = db.execute("PRAGMA foreign_keys").fetchone()[0]
    try:
        if pragma_foreign_keys_was_on:
            db.execute("PRAGMA foreign_keys=0;")
        with db.conn:
            for sql in sqls:
                db.execute(sql)
            if pragma_foreign_keys_was_on:
                db.execute("PRAGMA foreign_key_check;")
    finally:
        if pragma_foreign_keys_was_on:
            db.execute("PRAGMA foreign_keys=1;")

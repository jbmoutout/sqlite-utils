import itertools

from .db import Database, quote_identifier, jsonify_if_needed, resolve_extracts
from .utils import OperationalError, hash_record


def build_insert_queries_and_params(
    db: Database,
    table_name: str,
    extracts,
    chunk,
    all_columns,
    hash_id,
    hash_id_columns,
    upsert,
    pk,
    not_null,
    conversions,
    num_records_processed,
    replace,
    ignore,
    list_mode=False,
):
    if hash_id_columns and hash_id is None:
        hash_id = "id"

    extracts = resolve_extracts(extracts)

    values = []

    if list_mode:
        num_columns = len(all_columns)
        has_extracts = bool(extracts)
        for record in chunk:
            record_len = len(record)
            if record_len < num_columns:
                record_values = [jsonify_if_needed(v) for v in record] + [None] * (
                    num_columns - record_len
                )
            else:
                record_values = [jsonify_if_needed(v) for v in record[:num_columns]]
            if has_extracts:
                for i, key in enumerate(all_columns):
                    if key in extracts:
                        record_values[i] = db.table(extracts[key]).lookup(
                            {"value": record_values[i]}
                        )
            values.append(record_values)
    else:
        for record in chunk:
            record_values = []
            for key in all_columns:
                value = jsonify_if_needed(
                    record.get(
                        key,
                        (
                            None
                            if key != hash_id
                            else hash_record(record, hash_id_columns)
                        ),
                    )
                )
                if key in extracts:
                    extract_table = extracts[key]
                    value = db.table(extract_table).lookup({"value": value})
                record_values.append(value)
            values.append(record_values)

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

    if db.supports_on_conflict and not db.use_old_upsert:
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
        pks = [pk]
    else:
        pks = pk
    for record_values in values:
        record = dict(zip(all_columns, record_values))
        placeholders = list(pks)
        if not_null:
            placeholders.extend(not_null)
        sql = "INSERT OR IGNORE INTO {table}({cols}) VALUES({placeholders});".format(
            table=quote_identifier(table_name),
            cols=", ".join([quote_identifier(p) for p in placeholders]),
            placeholders=", ".join(["?" for p in placeholders]),
        )
        queries_and_params.append(
            (sql, [record[col] for col in pks] + ["" for _ in (not_null or [])])
        )
        set_cols = [col for col in all_columns if col not in pks]
        if set_cols:
            sql2 = "UPDATE {} SET {pairs} WHERE {wheres}".format(
                quote_identifier(table_name),
                pairs=", ".join(
                    "{} = {}".format(quote_identifier(col), conversions.get(col, "?"))
                    for col in set_cols
                ),
                wheres=" AND ".join(
                    "{} = ?".format(quote_identifier(pk)) for pk in pks
                ),
            )
            queries_and_params.append(
                (
                    sql2,
                    [record[col] for col in set_cols] + [record[pk] for pk in pks],
                )
            )
        return queries_and_params


def insert_chunk(
    db: Database,
    table_name: str,
    add_missing_columns_fn,
    alter,
    extracts,
    chunk,
    all_columns,
    hash_id,
    hash_id_columns,
    upsert,
    pk,
    not_null,
    conversions,
    num_records_processed,
    replace,
    ignore,
    list_mode=False,
):
    queries_and_params = build_insert_queries_and_params(
        db,
        table_name,
        extracts,
        chunk,
        all_columns,
        hash_id,
        hash_id_columns,
        upsert,
        pk,
        not_null,
        conversions,
        num_records_processed,
        replace,
        ignore,
        list_mode,
    )
    result = None
    with db.conn:
        for query, params in queries_and_params:
            try:
                result = db.execute(query, params)
            except OperationalError as e:
                if alter and (" column" in e.args[0]):
                    add_missing_columns_fn(chunk)
                    result = db.execute(query, params)
                elif e.args[0] == "too many SQL variables":
                    first_half = chunk[: len(chunk) // 2]
                    second_half = chunk[len(chunk) // 2 :]

                    insert_chunk(
                        db,
                        table_name,
                        add_missing_columns_fn,
                        alter,
                        extracts,
                        first_half,
                        all_columns,
                        hash_id,
                        hash_id_columns,
                        upsert,
                        pk,
                        not_null,
                        conversions,
                        num_records_processed,
                        replace,
                        ignore,
                        list_mode,
                    )

                    result = insert_chunk(
                        db,
                        table_name,
                        add_missing_columns_fn,
                        alter,
                        extracts,
                        second_half,
                        all_columns,
                        hash_id,
                        hash_id_columns,
                        upsert,
                        pk,
                        not_null,
                        conversions,
                        num_records_processed,
                        replace,
                        ignore,
                        list_mode,
                    )
                else:
                    raise
    return result

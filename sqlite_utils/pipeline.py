from dataclasses import dataclass, field
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)
import itertools

from .utils import (
    chunks,
    sqlite3,
    OperationalError,
    suggest_column_types,
    ValueTracker,
    hash_record,
)
from .db import (
    Database,
    Table,
    quote_identifier,
    resolve_extracts,
    jsonify_if_needed,
    SQLITE_MAX_VARS,
    PrimaryKeyRequired,
)


@dataclass
class IngestConfig:
    pk: Optional[Union[str, List[str]]] = None
    batch_size: int = 100
    stop_after: Optional[int] = None
    alter: bool = False
    upsert: bool = False
    ignore: bool = False
    replace: bool = False
    truncate: bool = False
    not_null: Optional[Iterable[str]] = None
    defaults: Optional[Dict[str, Any]] = None
    detect_types: bool = False
    hash_id: Optional[str] = None
    hash_id_columns: Optional[Iterable[str]] = None
    extracts: Optional[Union[Dict[str, str], List[str]]] = None
    conversions: Optional[Dict[str, str]] = None
    columns: Optional[Dict[str, Any]] = None
    foreign_keys: Optional = None
    column_order: Optional[List[str]] = None
    strict: bool = False
    analyze: bool = False
    silent: bool = False


class InsertPipeline:
    def __init__(self, config: IngestConfig):
        self.config = config
        self.last_rowid = None
        self.last_pk = None

    def ingest(
        self, table: Table, records: Iterable[Dict[str, Any]]
    ):
        config = self.config
        db = table.db

        hash_id = config.hash_id
        hash_id_columns = config.hash_id_columns
        if hash_id_columns and hash_id is None:
            hash_id = "id"

        if config.upsert and (not config.pk and not hash_id):
            raise PrimaryKeyRequired("upsert() requires a pk")

        pk = config.pk
        if hash_id:
            pk = hash_id

        resolved_not_null = set(config.not_null) if config.not_null else set()
        resolved_defaults = config.defaults or {}
        resolved_conversions = config.conversions or {}

        all_columns: List[str] = []
        first = True
        num_records_processed = 0
        list_mode = False
        column_names: List[str] = []

        records_iter: Iterator[Any] = iter(records)
        try:
            first_record = next(records_iter)
        except StopIteration:
            return

        if isinstance(first_record, (list, tuple)):
            list_mode = True
            if not all(isinstance(col, str) for col in first_record):
                raise ValueError(
                    "When using list-based iteration, "
                    "the first yielded value must be a list of column name strings"
                )
            column_names = cast(List[str], list(first_record))
            all_columns = column_names
            num_columns = len(column_names)
            try:
                first_record = next(records_iter)
            except StopIteration:
                return
            if not isinstance(first_record, (list, tuple)):
                raise ValueError(
                    "After column names list, all subsequent records must also be lists"
                )
        else:
            records_iter = itertools.chain(
                cast(Iterator[Dict[str, Any]], [first_record]), records_iter
            )
            try:
                first_record = next(records_iter)
            except StopIteration:
                return
            first_record = cast(Dict[str, Any], first_record)
            num_columns = len(first_record.keys())

        assert (
            num_columns <= SQLITE_MAX_VARS
        ), "Rows can have a maximum of {} columns".format(SQLITE_MAX_VARS)

        batch_size = max(1, min(config.batch_size, SQLITE_MAX_VARS // num_columns))

        if config.truncate and table.exists():
            db.execute("DELETE FROM {};".format(quote_identifier(table.name)))

        result = None
        first_record_for_pk: Any = None

        for chunk in chunks(
            itertools.chain([first_record], records_iter), batch_size
        ):
            chunk = list(chunk)
            num_records_processed += len(chunk)

            if first:
                first_record_for_pk = chunk[0]
                if not table.exists():
                    if list_mode:
                        chunk_as_dicts = [
                            dict(zip(column_names, row)) for row in chunk
                        ]
                        column_types = suggest_column_types(chunk_as_dicts)
                    else:
                        column_types = suggest_column_types(
                            cast(List[Dict[str, Any]], chunk)
                        )

                    if config.detect_types:
                        source = cast(
                            List[Dict[str, Any]],
                            chunk_as_dicts if list_mode else chunk,
                        )
                        value_trackers: Dict[str, ValueTracker] = {}
                        for row_dict in source:
                            for k, v in row_dict.items():
                                if isinstance(v, str):
                                    value_trackers.setdefault(
                                        k, ValueTracker()
                                    ).evaluate(v)
                        for col, vt in value_trackers.items():
                            if col in column_types and column_types[col] is str:
                                gt = vt.guessed_type
                                if gt == "integer":
                                    column_types[col] = int
                                elif gt == "float":
                                    column_types[col] = float
                                elif gt == "text":
                                    pass

                    if config.extracts:
                        resolved_extracts = resolve_extracts(config.extracts)
                        for col in resolved_extracts:
                            if col in column_types:
                                column_types[col] = int

                    column_types.update(config.columns or {})

                    table.create(
                        column_types,
                        pk,
                        config.foreign_keys,
                        column_order=config.column_order,
                        not_null=resolved_not_null,
                        defaults=resolved_defaults,
                        hash_id=hash_id,
                        hash_id_columns=hash_id_columns,
                        extracts=config.extracts,
                        strict=config.strict,
                    )

                if list_mode:
                    all_columns = list(column_names)
                    if hash_id:
                        all_columns.insert(0, hash_id)
                else:
                    all_columns_set: Set[str] = set()
                    for record in cast(List[Dict[str, Any]], chunk):
                        all_columns_set.update(record.keys())
                    all_columns = sorted(all_columns_set)
                    if hash_id:
                        all_columns.insert(0, hash_id)
            else:
                if not list_mode:
                    for record in cast(List[Dict[str, Any]], chunk):
                        all_columns += [
                            col for col in record if col not in all_columns
                        ]

            first = False

            result = self._insert_chunk(
                table,
                chunk,
                all_columns,
                hash_id,
                hash_id_columns,
                config.upsert,
                pk,
                resolved_not_null,
                resolved_conversions,
                num_records_processed,
                config.replace,
                config.ignore,
                list_mode,
            )

        if num_records_processed == 1:
            if not config.upsert and result is not None:
                self.last_rowid = result.lastrowid
                if (hash_id or pk) and self.last_rowid:
                    row = list(
                        table.rows_where("rowid = ?", [self.last_rowid])
                    )[0]
                    if hash_id:
                        self.last_pk = row[hash_id]
                    elif isinstance(pk, str):
                        self.last_pk = row[pk]
                    else:
                        self.last_pk = tuple(row[p] for p in pk)
                else:
                    self.last_pk = self.last_rowid
            else:
                if list_mode:
                    first_record_list = cast(Sequence[Any], first_record_for_pk)
                    if hash_id:
                        pass
                    elif isinstance(pk, str):
                        pk_index = column_names.index(pk)
                        self.last_pk = first_record_list[pk_index]
                    else:
                        self.last_pk = tuple(
                            first_record_list[column_names.index(p)] for p in pk
                        )
                else:
                    first_record_dict = cast(
                        Dict[str, Any], first_record_for_pk
                    )
                    if hash_id:
                        self.last_pk = hash_record(
                            first_record_dict, hash_id_columns
                        )
                    else:
                        self.last_pk = (
                            first_record_dict[pk]
                            if isinstance(pk, str)
                            else tuple(first_record_dict[p] for p in pk)
                        )

        if config.analyze:
            table.analyze()

    def _insert_chunk(
        self,
        table: Table,
        chunk: List[Any],
        all_columns: List[str],
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        upsert: bool,
        pk: Optional[Union[str, List[str]]],
        not_null: Set[str],
        conversions: Dict[str, str],
        num_records_processed: int,
        replace: bool,
        ignore: bool,
        list_mode: bool = False,
    ):
        queries_and_params = self._build_queries(
            table,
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
        with table.db.conn:
            for query, params in queries_and_params:
                try:
                    result = table.db.execute(query, params)
                except OperationalError as e:
                    if self.config.alter and (" column" in e.args[0]):
                        table.add_missing_columns(chunk)
                        result = table.db.execute(query, params)
                    elif e.args[0] == "too many SQL variables":
                        first_half = chunk[: len(chunk) // 2]
                        second_half = chunk[len(chunk) // 2 :]

                        self._insert_chunk(
                            table,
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

                        result = self._insert_chunk(
                            table,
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

    def _build_queries(
        self,
        table: Table,
        chunk: List[Any],
        all_columns: List[str],
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        upsert: bool,
        pk: Optional[Union[str, List[str]]],
        not_null: Set[str],
        conversions: Dict[str, str],
        num_records_processed: int,
        replace: bool,
        ignore: bool,
        list_mode: bool = False,
    ):
        if hash_id_columns and hash_id is None:
            hash_id = "id"

        extracts = resolve_extracts(self.config.extracts)

        values = []

        if list_mode:
            num_columns = len(all_columns)
            has_extracts = bool(extracts)
            for record in chunk:
                record_len = len(record)
                if record_len < num_columns:
                    record_values = [jsonify_if_needed(v) for v in record] + [
                        None
                    ] * (num_columns - record_len)
                else:
                    record_values = [
                        jsonify_if_needed(v) for v in record[:num_columns]
                    ]
                if has_extracts:
                    for i, key in enumerate(all_columns):
                        if key in extracts:
                            record_values[i] = table.db.table(
                                extracts[key]
                            ).lookup({"value": record_values[i]})
                values.append(record_values)
        else:
            for record in cast(List[Dict[str, Any]], chunk):
                record_values = []
                for key in all_columns:
                    value = jsonify_if_needed(
                        record.get(
                            key,
                            (
                                None
                                if key != hash_id
                                else hash_record(
                                    record, hash_id_columns
                                )
                            ),
                        )
                    )
                    if key in extracts:
                        extract_table = extracts[key]
                        value = table.db.table(extract_table).lookup(
                            {"value": value}
                        )
                    record_values.append(value)
                values.append(record_values)

        columns_sql = ", ".join(quote_identifier(c) for c in all_columns)
        placeholder_expr = ", ".join(
            conversions.get(c, "?") for c in all_columns
        )
        row_placeholders_sql = ", ".join(
            f"({placeholder_expr})" for _ in values
        )
        flat_params = list(itertools.chain.from_iterable(values))

        if replace:
            sql = (
                f"INSERT OR REPLACE INTO {quote_identifier(table.name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql}"
            )
            return [(sql, flat_params)]

        if not upsert:
            or_ignore = ""
            if ignore:
                or_ignore = " OR IGNORE"
            sql = (
                f"INSERT{or_ignore} INTO {quote_identifier(table.name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql}"
            )
            return [(sql, flat_params)]

        pk_cols = [pk] if isinstance(pk, str) else list(pk)
        non_pk_cols = [c for c in all_columns if c not in pk_cols]
        conflict_sql = ", ".join(quote_identifier(c) for c in pk_cols)

        if table.db.supports_on_conflict and not table.db.use_old_upsert:
            if non_pk_cols:
                assignments = []
                for c in non_pk_cols:
                    c_quoted = quote_identifier(c)
                    if c in conversions:
                        assignments.append(
                            f"{c_quoted} = {conversions[c].replace('?', f'excluded.{c_quoted}')}"
                        )
                    else:
                        assignments.append(
                            f"{c_quoted} = excluded.{c_quoted}"
                        )
                do_clause = "DO UPDATE SET " + ", ".join(assignments)
            else:
                do_clause = "DO NOTHING"

            sql = (
                f"INSERT INTO {quote_identifier(table.name)} ({columns_sql}) "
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
            sql = (
                "INSERT OR IGNORE INTO {table}({cols}) VALUES({placeholders});".format(
                    table=quote_identifier(table.name),
                    cols=", ".join(
                        [quote_identifier(p) for p in placeholders]
                    ),
                    placeholders=", ".join(["?" for p in placeholders]),
                )
            )
            queries_and_params.append(
                (
                    sql,
                    [record[col] for col in pks]
                    + ["" for _ in (not_null or [])],
                )
            )
            set_cols = [col for col in all_columns if col not in pks]
            if set_cols:
                sql2 = "UPDATE {} SET {pairs} WHERE {wheres}".format(
                    quote_identifier(table.name),
                    pairs=", ".join(
                        "{} = {}".format(
                            quote_identifier(col),
                            conversions.get(col, "?"),
                        )
                        for col in set_cols
                    ),
                    wheres=" AND ".join(
                        "{} = ?".format(quote_identifier(pk)) for pk in pks
                    ),
                )
                queries_and_params.append(
                    (
                        sql2,
                        [record[col] for col in set_cols]
                        + [record[pk] for pk in pks],
                    )
                )

        return queries_and_params

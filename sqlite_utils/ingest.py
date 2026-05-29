"""Ingest pipeline — prepared records through to SQL execution.

Owns mode detection (list vs dict), column accumulation, batch chunking, SQL
generation, extract-table FK lookups, backpressure binary-split, SQL execution,
truncate, and analyze.
"""

from __future__ import annotations

import itertools
from typing import (
    Any,
    cast,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    TYPE_CHECKING,
    Union,
)

from .utils import (
    chunks,
    hash_record,
    suggest_column_types,
    OperationalError,
)

if TYPE_CHECKING:
    from .db import Database, Table

SQLITE_MAX_VARS = 999


class Ingest:
    """Base ingest pipeline. Holds shared orchestration and record handling.

    Subclasses override ``_build_queries`` to provide the conflict-resolution
    strategy. Never instantiated directly — use ``InsertIngest`` or ``UpsertIngest``.
    """

    _upsert = False

    def __init__(
        self,
        table: Table,
        records: Iterable[Union[Dict[str, Any], Sequence[Any]]],
        **config: Any,
    ) -> None:
        self.table = table
        self.db: Database = table.db
        self.records = records
        self._config = config

    # ------------------------------------------------------------------
    # Orchestration
    # ------------------------------------------------------------------
    def run(self) -> Table:
        from .db import quote_identifier, resolve_extracts

        pk = self._config["pk"]
        foreign_keys = self._config.get("foreign_keys")
        column_order = self._config.get("column_order")
        not_null = self._config.get("not_null")
        defaults = self._config.get("defaults")
        batch_size = self._config.get("batch_size", 100)
        hash_id = self._config.get("hash_id")
        hash_id_columns = self._config.get("hash_id_columns")
        alter = self._config.get("alter", False)
        ignore = self._config.get("ignore", False)
        replace = self._config.get("replace", False)
        extracts = self._config.get("extracts")
        conversions = self._config.get("conversions") or {}
        columns_cfg = self._config.get("columns")
        strict = self._config.get("strict", False)
        truncate = self._config.get("truncate", False)
        analyze = self._config.get("analyze", False)
        table_exists = self._config.get("table_exists", True)

        extracts = resolve_extracts(extracts)

        # Peek at first record to determine mode ---------------------------
        records_iter = iter(self.records)
        try:
            first_record = next(records_iter)
        except StopIteration:
            return self.table

        list_mode = False
        column_names: List[str] = []

        if isinstance(first_record, (list, tuple)):
            list_mode = True
            if not all(isinstance(col, str) for col in first_record):
                raise ValueError(
                    "When using list-based iteration, the first yielded value "
                    "must be a list of column name strings"
                )
            column_names = cast(List[str], list(first_record))
            all_columns = column_names
            num_columns = len(column_names)
            try:
                first_record = next(records_iter)
            except StopIteration:
                return self.table
            if not isinstance(first_record, (list, tuple)):
                raise ValueError(
                    "After column names list, all subsequent records must also be lists"
                )
        else:
            records_iter = itertools.chain([first_record], records_iter)
            try:
                first_record = next(records_iter)
            except StopIteration:
                return self.table
            first_record = cast(Dict[str, Any], first_record)
            num_columns = len(first_record.keys())

        assert (
            num_columns <= SQLITE_MAX_VARS
        ), "Rows can have a maximum of {} columns".format(SQLITE_MAX_VARS)
        batch_size = max(1, min(batch_size, SQLITE_MAX_VARS // num_columns))

        self.table.last_rowid = None
        self.table.last_pk = None

        if truncate and table_exists:
            self.db.execute("DELETE FROM {};".format(quote_identifier(self.table.name)))

        num_records_processed = 0
        first = True
        result = None

        for chunk in chunks(itertools.chain([first_record], records_iter), batch_size):
            chunk = list(chunk)
            num_records_processed += len(chunk)

            if first:
                if not table_exists:
                    if list_mode:
                        chunk_as_dicts = [dict(zip(column_names, row)) for row in chunk]
                        column_types = suggest_column_types(chunk_as_dicts)
                    else:
                        dict_chunk = cast(List[Dict[str, Any]], chunk)
                        column_types = suggest_column_types(dict_chunk)
                    if extracts:
                        for col in extracts:
                            if col in column_types:
                                column_types[col] = int
                    column_types.update(columns_cfg or {})
                    self.table.create(
                        column_types,
                        pk,
                        foreign_keys,
                        column_order=column_order,
                        not_null=not_null,
                        defaults=defaults,
                        hash_id=hash_id,
                        hash_id_columns=hash_id_columns,
                        extracts=extracts,
                        strict=strict,
                    )
                    table_exists = True
                if list_mode:
                    all_columns = list(column_names)
                    if hash_id:
                        all_columns.insert(0, hash_id)
                else:
                    all_columns_set: Set[str] = set()
                    for record in cast(List[Dict[str, Any]], chunk):
                        all_columns_set.update(record.keys())
                    all_columns = list(sorted(all_columns_set))
                    if hash_id:
                        all_columns.insert(0, hash_id)
            else:
                if not list_mode:
                    for record in cast(List[Dict[str, Any]], chunk):
                        all_columns += [col for col in record if col not in all_columns]

            first = False

            try:
                result = self._execute_chunk(
                    chunk,
                    all_columns,
                    list_mode,
                    hash_id,
                    hash_id_columns,
                    extracts,
                    conversions,
                    num_records_processed,
                    pk,
                    not_null,
                    ignore,
                    replace,
                )
            except OperationalError as e:
                if alter and (" column" in e.args[0]):
                    self.table.add_missing_columns(cast(List[Dict[str, Any]], chunk))
                    result = self._execute_chunk(
                        chunk,
                        all_columns,
                        list_mode,
                        hash_id,
                        hash_id_columns,
                        extracts,
                        conversions,
                        num_records_processed,
                        pk,
                        not_null,
                        ignore,
                        replace,
                    )
                else:
                    raise

        # last_pk / last_rowid side-channel --------------------------------
        if num_records_processed == 1:
            self._set_last_pk(
                first_record,
                list_mode,
                column_names,
                hash_id,
                hash_id_columns,
                pk,
                result,
            )

        if analyze:
            self.table.analyze()

        return self.table

    # ------------------------------------------------------------------
    # Chunk execution (with backpressure binary-split)
    # ------------------------------------------------------------------
    def _execute_chunk(
        self,
        chunk: List[Any],
        all_columns: List[str],
        list_mode: bool,
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        extracts: Dict[str, str],
        conversions: Dict[str, str],
        num_records_processed: int,
        pk: Any,
        not_null: Optional[Iterable[str]],
        ignore: bool,
        replace: bool,
    ):
        queries_and_params = self._build_queries(
            chunk,
            all_columns,
            list_mode,
            hash_id,
            hash_id_columns,
            extracts,
            conversions,
            num_records_processed,
            pk,
            not_null,
            ignore,
            replace,
        )
        result = None
        with self.db.conn:
            for query, params in queries_and_params:
                try:
                    result = self.db.execute(query, params)
                except OperationalError as e:
                    if e.args and e.args[0] == "too many SQL variables":
                        mid = len(chunk) // 2
                        first_half = chunk[:mid]
                        second_half = chunk[mid:]
                        self._execute_chunk(
                            first_half,
                            all_columns,
                            list_mode,
                            hash_id,
                            hash_id_columns,
                            extracts,
                            conversions,
                            num_records_processed,
                            pk,
                            not_null,
                            ignore,
                            replace,
                        )
                        result = self._execute_chunk(
                            second_half,
                            all_columns,
                            list_mode,
                            hash_id,
                            hash_id_columns,
                            extracts,
                            conversions,
                            num_records_processed,
                            pk,
                            not_null,
                            ignore,
                            replace,
                        )
                    else:
                        raise
        return result

    # ------------------------------------------------------------------
    # Record flattening (shared between InsertIngest and UpsertIngest)
    # ------------------------------------------------------------------
    def _flatten_records(
        self,
        chunk: List[Any],
        all_columns: List[str],
        list_mode: bool,
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        extracts: Dict[str, str],
    ) -> List[List[Any]]:
        from .db import jsonify_if_needed, resolve_extracts

        extracts = resolve_extracts(extracts)
        values: List[List[Any]] = []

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
                            record_values[i] = self.db.table(extracts[key]).lookup(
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
                        value = self.db.table(extracts[key]).lookup({"value": value})
                    record_values.append(value)
                values.append(record_values)

        return values

    # ------------------------------------------------------------------
    # SQL generation — overridden by subclasses
    # ------------------------------------------------------------------
    def _build_queries(
        self,
        chunk: List[Any],
        all_columns: List[str],
        list_mode: bool,
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        extracts: Dict[str, str],
        conversions: Dict[str, str],
        num_records_processed: int,
        pk: Any,
        not_null: Optional[Iterable[str]],
        ignore: bool,
        replace: bool,
    ) -> List:
        raise NotImplementedError

    # ------------------------------------------------------------------
    # last_pk side-channel
    # ------------------------------------------------------------------
    def _set_last_pk(
        self,
        first_record: Any,
        list_mode: bool,
        column_names: List[str],
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        pk: Any,
        result: Any,
    ) -> None:
        if not self._upsert:
            if result is not None:
                self.table.last_rowid = result.lastrowid
                if (hash_id or pk) and self.table.last_rowid:
                    row = list(
                        self.table.rows_where("rowid = ?", [self.table.last_rowid])
                    )[0]
                    if hash_id:
                        self.table.last_pk = row[hash_id]
                    elif isinstance(pk, str):
                        self.table.last_pk = row[pk]
                    else:
                        self.table.last_pk = tuple(row[p] for p in pk)
                else:
                    self.table.last_pk = self.table.last_rowid
        else:
            if list_mode:
                first_record_list = cast(Sequence[Any], first_record)
                if hash_id:
                    pass
                elif isinstance(pk, str):
                    pk_index = column_names.index(pk)
                    self.table.last_pk = first_record_list[pk_index]
                else:
                    self.table.last_pk = tuple(
                        first_record_list[column_names.index(p)] for p in pk
                    )
            else:
                first_record_dict = cast(Dict[str, Any], first_record)
                if hash_id:
                    self.table.last_pk = hash_record(first_record_dict, hash_id_columns)
                else:
                    self.table.last_pk = (
                        first_record_dict[pk]
                        if isinstance(pk, str)
                        else tuple(first_record_dict[p] for p in pk)
                    )


class InsertIngest(Ingest):
    """Ingest pipeline for INSERT (with OR IGNORE / OR REPLACE)."""

    def _build_queries(
        self,
        chunk: List[Any],
        all_columns: List[str],
        list_mode: bool,
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        extracts: Dict[str, str],
        conversions: Dict[str, str],
        num_records_processed: int,
        pk: Any,
        not_null: Optional[Iterable[str]],
        ignore: bool,
        replace: bool,
    ) -> List:
        from .db import quote_identifier

        values = self._flatten_records(
            chunk,
            all_columns,
            list_mode,
            hash_id,
            hash_id_columns,
            extracts,
        )

        columns_sql = ", ".join(quote_identifier(c) for c in all_columns)
        placeholder_expr = ", ".join(conversions.get(c, "?") for c in all_columns)
        row_placeholders_sql = ", ".join(f"({placeholder_expr})" for _ in values)
        flat_params = list(itertools.chain.from_iterable(values))

        if replace:
            sql = (
                f"INSERT OR REPLACE INTO {quote_identifier(self.table.name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql}"
            )
            return [(sql, flat_params)]

        or_ignore = ""
        if ignore:
            or_ignore = " OR IGNORE"
        sql = (
            f"INSERT{or_ignore} INTO {quote_identifier(self.table.name)} "
            f"({columns_sql}) VALUES {row_placeholders_sql}"
        )
        return [(sql, flat_params)]


class UpsertIngest(Ingest):
    """Ingest pipeline for UPSERT (ON CONFLICT DO UPDATE or old-SQLite fallback)."""

    _upsert = True

    def run(self) -> Table:
        if not self._config.get("pk") and not self._config.get("hash_id"):
            from .db import PrimaryKeyRequired

            raise PrimaryKeyRequired("upsert() requires a pk")
        return super().run()

    def _build_queries(
        self,
        chunk: List[Any],
        all_columns: List[str],
        list_mode: bool,
        hash_id: Optional[str],
        hash_id_columns: Optional[Iterable[str]],
        extracts: Dict[str, str],
        conversions: Dict[str, str],
        num_records_processed: int,
        pk: Any,
        not_null: Optional[Iterable[str]],
        ignore: bool,
        replace: bool,
    ) -> List:
        from .db import quote_identifier

        values = self._flatten_records(
            chunk,
            all_columns,
            list_mode,
            hash_id,
            hash_id_columns,
            extracts,
        )

        columns_sql = ", ".join(quote_identifier(c) for c in all_columns)
        placeholder_expr = ", ".join(conversions.get(c, "?") for c in all_columns)
        row_placeholders_sql = ", ".join(f"({placeholder_expr})" for _ in values)
        flat_params = list(itertools.chain.from_iterable(values))

        # Modern SQLite: ON CONFLICT DO UPDATE
        if self.db.supports_on_conflict and not self.db.use_old_upsert:
            pk_cols = [pk] if isinstance(pk, str) else list(pk)
            non_pk_cols = [c for c in all_columns if c not in pk_cols]
            conflict_sql = ", ".join(quote_identifier(c) for c in pk_cols)

            if non_pk_cols:
                assignments = []
                for c in non_pk_cols:
                    c_quoted = quote_identifier(c)
                    if c in conversions:
                        assignments.append(
                            f"{c_quoted} = "
                            f"{conversions[c].replace('?', f'excluded.{c_quoted}')}"
                        )
                    else:
                        assignments.append(f"{c_quoted} = excluded.{c_quoted}")
                do_clause = "DO UPDATE SET " + ", ".join(assignments)
            else:
                do_clause = "DO NOTHING"

            sql = (
                f"INSERT INTO {quote_identifier(self.table.name)} "
                f"({columns_sql}) VALUES {row_placeholders_sql} "
                f"ON CONFLICT({conflict_sql}) {do_clause}"
            )
            return [(sql, flat_params)]

        # Old SQLite fallback: INSERT OR IGNORE + UPDATE per row -----------
        queries_and_params = []
        if isinstance(pk, str):
            pks = [pk]
        else:
            pks = pk
        self.table.last_pk = None
        for record_values in values:
            record = dict(zip(all_columns, record_values))
            placeholders = list(pks)
            if not_null:
                placeholders.extend(not_null)
            sql = (
                "INSERT OR IGNORE INTO {table}({cols}) VALUES({placeholders});".format(
                    table=quote_identifier(self.table.name),
                    cols=", ".join([quote_identifier(p) for p in placeholders]),
                    placeholders=", ".join(["?" for _ in placeholders]),
                )
            )
            queries_and_params.append(
                (
                    sql,
                    [record[col] for col in pks] + ["" for _ in (not_null or [])],
                )
            )
            set_cols = [col for col in all_columns if col not in pks]
            if set_cols:
                sql2 = "UPDATE {} SET {pairs} WHERE {wheres}".format(
                    quote_identifier(self.table.name),
                    pairs=", ".join(
                        "{} = {}".format(
                            quote_identifier(col), conversions.get(col, "?")
                        )
                        for col in set_cols
                    ),
                    wheres=" AND ".join(
                        "{} = ?".format(quote_identifier(pk_col)) for pk_col in pks
                    ),
                )
                queries_and_params.append(
                    (
                        sql2,
                        [record[col] for col in set_cols]
                        + [record[pk_col] for pk_col in pks],
                    )
                )
            if num_records_processed == 1:
                pk_values = tuple(record[pk_col] for pk_col in pks)
                if len(pk_values) == 1:
                    self.table.last_pk = pk_values[0]
                else:
                    self.table.last_pk = pk_values
        return queries_and_params

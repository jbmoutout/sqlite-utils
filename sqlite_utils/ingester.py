from __future__ import annotations

import csv as csv_std
import io
import itertools
import json
from dataclasses import dataclass, field
from typing import (
    Any,
    BinaryIO,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
    Union,
)

from .utils import (
    TypeTracker,
    _compile_code,
    _flatten,
    decode_base64_values,
    Row,
)


class IngestionError(Exception):
    """Base exception for ingestion errors."""


class BadJSONError(IngestionError):
    """JSON input was not a list or a dict."""


class ConvertError(IngestionError):
    """--convert code did not return a dict or iterator."""


@dataclass
class IngestResult:
    rows: Iterable[Dict[str, Any]]
    _tracker: Optional[TypeTracker] = field(repr=False)

    @property
    def detected_types(self) -> Optional[Dict[str, str]]:
        """Column types detected during ingestion.

        Only populated after the ``rows`` iterator has been fully consumed.
        Returns ``None`` if type detection was not enabled.
        """
        if self._tracker is None:
            return None
        return self._tracker.types

    def close(self) -> None:
        if hasattr(self.rows, "close"):
            self.rows.close()


class _CloseableIterator(Iterator[Row]):
    def __init__(
        self, source: Iterator[Row], cleanup: Callable[[], None]
    ) -> None:
        self._source = source
        self._cleanup = cleanup

    def __iter__(self) -> _CloseableIterator:
        return self

    def __next__(self) -> Row:
        try:
            return next(self._source)
        except StopIteration:
            self._cleanup()
            raise

    def close(self) -> None:
        self._cleanup()


def _resolve_format(
    fmt: Optional[str], lines: bool, text: bool
) -> str:
    specified = sum([fmt is not None, lines, text])
    if specified > 1:
        raise IngestionError(
            "Use just one of format=, lines=True or text=True"
        )
    if lines:
        return "lines"
    if text:
        return "text"
    return fmt or "json"


def _parse_csv_rows(
    reader: Iterable[List[str]],
    no_headers: bool,
    empty_null: bool,
) -> Iterator[Dict[str, Any]]:
    it = iter(reader)
    first_row = next(it)
    if no_headers:
        headers = [
            "untitled_{}".format(i + 1) for i in range(len(first_row))
        ]
        it = itertools.chain([first_row], it)
    else:
        headers = first_row
    if empty_null:
        for row in it:
            yield dict(
                zip(headers, [None if cell == "" else cell for cell in row])
            )
    else:
        for row in it:
            yield dict(zip(headers, row))


def _apply_convert(
    rows: Iterable[Dict[str, Any]],
    code: str,
    imports: Iterable[str],
    lines: bool,
    text: bool,
) -> Iterable[Dict[str, Any]]:
    variable = "row"
    if lines:
        variable = "line"
    elif text:
        variable = "text"
    fn = _compile_code(code, imports, variable=variable)
    if lines:
        return (fn(doc["line"]) for doc in rows)
    elif text:
        text_value = list(rows)[0]["text"]
        fn_return = fn(text_value)
        if isinstance(fn_return, dict):
            return iter([fn_return])
        try:
            return iter(fn_return)
        except TypeError:
            raise ConvertError(
                "--convert must return dict or iterator"
            )
    else:
        return (fn(doc) or doc for doc in rows)


def _verify_is_dict(doc: object) -> Dict[str, Any]:
    if not isinstance(doc, dict):
        raise IngestionError(
            "Rows must all be dictionaries, got: {}".format(
                repr(doc)[:1000]
            )
        )
    return doc


def ingest(
    source: Union[BinaryIO, io.TextIOBase],
    *,
    encoding: str = "utf-8-sig",
    format: Optional[str] = None,
    flatten: bool = False,
    empty_null: bool = False,
    lines: bool = False,
    text: bool = False,
    convert: Optional[str] = None,
    imports: Optional[Iterable[str]] = None,
    detect_types: bool = True,
    delimiter: Optional[str] = None,
    quotechar: Optional[str] = None,
    no_headers: bool = False,
    stop_after: Optional[int] = None,
) -> IngestResult:
    """Parse structured data from *source* into an iterable of row dicts.

    *source* can be a binary stream (``BinaryIO``) or an already-decoded
    text stream (``TextIOBase``). When it is binary the format can be
    auto-detected from the first 2048 bytes. When it is text the caller
    must specify *format* or *lines*/*text*.

    Supports CSV, TSV, JSON, newline-delimited JSON, ``--lines`` and
    ``--text`` modes.
    """
    is_text = isinstance(source, io.TextIOBase)
    if not is_text and hasattr(source, "read"):
        sample = source.read(0)
        is_text = isinstance(sample, str)
    fmt = _resolve_format(format, lines, text)
    imports = imports or []

    tracker: Optional[TypeTracker] = None
    tw: io.TextIOBase
    raw_rows: Iterable[Dict[str, Any]]
    close_tw_on_exhaustion: bool = False

    # ---------- open / peek / decode ----------
    if is_text:
        tw = source
    else:
        src: BinaryIO = source
        if format is None and not lines and not text:
            buf = io.BufferedReader(src, buffer_size=4096)
            first_bytes = buf.peek(2048).strip()
            if first_bytes.startswith(b"[") or first_bytes.startswith(b"{"):
                fmt = "json"
            else:
                sniff_dialect = csv_std.Sniffer().sniff(
                    first_bytes.decode(encoding, "ignore")
                )
                fmt = "tsv" if sniff_dialect.delimiter == "\t" else "csv"
                if delimiter is None:
                    delimiter = sniff_dialect.delimiter
            tw = io.TextIOWrapper(buf, encoding=encoding)
        else:
            tw = io.TextIOWrapper(src, encoding=encoding)
        close_tw_on_exhaustion = True

    # ---------- parse format-specific rows ----------
    if fmt == "csv" or fmt == "tsv":
        dialect = csv_std.excel_tab if fmt == "tsv" else csv_std.excel
        csv_args: dict[str, Any] = {"dialect": dialect}
        if delimiter:
            csv_args["delimiter"] = delimiter
        if quotechar:
            csv_args["quotechar"] = quotechar
        reader = csv_std.reader(tw, **csv_args)
        raw_rows = _parse_csv_rows(reader, no_headers, empty_null)

    elif fmt == "json":
        try:
            decoded = json.load(tw)
        except json.decoder.JSONDecodeError as ex:
            raise BadJSONError(str(ex))
        finally:
            if close_tw_on_exhaustion:
                tw.close()
                close_tw_on_exhaustion = False
        if isinstance(decoded, dict):
            decoded = [decoded]
        if not isinstance(decoded, list):
            raise BadJSONError("JSON must be a list or a dictionary")
        raw_rows = decoded

    elif fmt == "nl":
        raw_rows = (json.loads(line) for line in tw if line.strip())

    elif fmt == "lines":
        raw_rows = ({"line": line.strip()} for line in tw)

    elif fmt == "text":
        try:
            text_content = tw.read()
        finally:
            if close_tw_on_exhaustion:
                tw.close()
                close_tw_on_exhaustion = False
        raw_rows = iter(({"text": text_content},))

    else:
        if close_tw_on_exhaustion:
            tw.close()
        raise IngestionError("Unknown format: {}".format(fmt))

    # wrap in closeable iterator if streaming and we own the text wrapper
    if close_tw_on_exhaustion and fmt in ("csv", "tsv", "nl", "lines"):
        rows: Iterable[Dict[str, Any]] = _CloseableIterator(
            iter(raw_rows), tw.close
        )
    else:
        rows = raw_rows

    # ---------- post-processing pipeline ----------
    # TypeTracker (CSV/TSV only)
    if detect_types and fmt in ("csv", "tsv"):
        tracker = TypeTracker()
        rows = tracker.wrap(rows)

    # Flatten (JSON/NL only)
    if flatten and fmt in ("json", "nl"):
        rows = (dict(_flatten(doc)) for doc in rows)

    # Convert
    if convert:
        rows = _apply_convert(rows, convert, imports, lines, text)

    # Dict verification
    rows = (_verify_is_dict(doc) for doc in rows)

    # Base64 decode (only reached if all rows are dicts)
    rows = (decode_base64_values(doc) for doc in rows)

    # Stop-after
    if stop_after:
        rows = itertools.islice(rows, stop_after)

    return IngestResult(rows=rows, _tracker=tracker)

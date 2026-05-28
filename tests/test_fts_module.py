import pytest
from sqlite_utils import Database
from sqlite_utils.utils import sqlite3

search_records = [
    {
        "text": "tanuki are running tricksters",
        "country": "Japan",
        "not_searchable": "foo",
    },
    {
        "text": "racoons are biting trash pandas",
        "country": "USA",
        "not_searchable": "bar",
    },
]


def test_fts_enable(fresh_db):
    table = fresh_db["searchable"]
    table.insert_all(search_records)
    assert ["searchable"] == fresh_db.table_names()
    table.fts.enable(["text", "country"], fts_version="FTS4")
    assert [
        "searchable",
        "searchable_fts",
        "searchable_fts_segments",
        "searchable_fts_segdir",
        "searchable_fts_docsize",
        "searchable_fts_stat",
    ] == fresh_db.table_names()
    assert [
        {
            "rowid": 1,
            "text": "tanuki are running tricksters",
            "country": "Japan",
            "not_searchable": "foo",
        }
    ] == list(table.fts.search("tanuki"))
    assert [
        {
            "rowid": 2,
            "text": "racoons are biting trash pandas",
            "country": "USA",
            "not_searchable": "bar",
        }
    ] == list(table.fts.search("usa"))
    assert [] == list(table.fts.search("bar"))


def test_fts_enable_escape_table_names(fresh_db):
    table = fresh_db["http://example.com"]
    table.insert_all(search_records)
    assert ["http://example.com"] == fresh_db.table_names()
    table.fts.enable(["text", "country"], fts_version="FTS4")
    assert [
        "http://example.com",
        "http://example.com_fts",
        "http://example.com_fts_segments",
        "http://example.com_fts_segdir",
        "http://example.com_fts_docsize",
        "http://example.com_fts_stat",
    ] == fresh_db.table_names()
    assert [
        {
            "rowid": 1,
            "text": "tanuki are running tricksters",
            "country": "Japan",
            "not_searchable": "foo",
        }
    ] == list(table.fts.search("tanuki"))
    assert [
        {
            "rowid": 2,
            "text": "racoons are biting trash pandas",
            "country": "USA",
            "not_searchable": "bar",
        }
    ] == list(table.fts.search("usa"))
    assert [] == list(table.fts.search("bar"))


def test_fts_search_limit_offset(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS4")
    assert len(list(table.fts.search("are"))) == 2
    assert len(list(table.fts.search("are", limit=1))) == 1
    assert list(table.fts.search("are", limit=1, order_by="rowid"))[0]["rowid"] == 1
    assert (
        list(table.fts.search("are", limit=1, offset=1, order_by="rowid"))[0][
            "rowid"
        ]
        == 2
    )


@pytest.mark.parametrize("fts_version", ("FTS4", "FTS5"))
def test_fts_search_where(fresh_db, fts_version):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version=fts_version)
    rows = list(
        table.fts.search("are", where='country = :country', where_args={"country": "Japan"})
    )
    assert len(rows) == 1
    assert rows[0]["country"] == "Japan"


@pytest.mark.parametrize("fts_version", ("FTS4", "FTS5"))
def test_fts_search_columns(fresh_db, fts_version):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version=fts_version)
    rows = list(table.fts.search("tanuki", columns=["text"]))
    assert len(rows) == 1
    assert list(rows[0].keys()) == ["text"]


def test_fts_search_quote(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5")
    rows = list(table.fts.search("tanuki running", quote=True))
    assert len(rows) == 1
    assert "tanuki" in rows[0]["text"]


@pytest.mark.parametrize("fts_version", ("FTS4", "FTS5"))
def test_fts_disable(fresh_db, fts_version):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version=fts_version)
    fts_table = table.fts.detect()
    assert fts_table is not None
    table.fts.disable()
    assert table.fts.detect() is None


def test_fts_rebuild(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5")
    table.fts.rebuild()
    rows = list(table.fts.search("tanuki"))
    assert len(rows) == 1


def test_fts_optimize(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5")
    table.fts.optimize()
    rows = list(table.fts.search("tanuki"))
    assert len(rows) == 1


def test_fts_populate(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5", create_triggers=True)
    table.insert({"text": "foxes are sly", "country": "UK"})
    rows = list(table.fts.search("sly"))
    assert len(rows) == 1


def test_fts_search_sql(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5")
    sql = table.fts.search_sql(columns=["text"], limit=10)
    assert "select" in sql.lower()
    assert "limit 10" in sql
    assert "match :query" in sql


def test_fts_detect(fresh_db):
    table = fresh_db["t"]
    assert table.fts.detect() is None
    table.insert_all(search_records)
    table.fts.enable(["text", "country"], fts_version="FTS5")
    detected = table.fts.detect()
    assert detected == "t_fts"


def test_fts_enable_with_triggers(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(
        ["text", "country"], fts_version="FTS5", create_triggers=True
    )
    trigger_names = {t.name for t in table.triggers}
    assert "t_ai" in trigger_names
    assert "t_ad" in trigger_names
    assert "t_au" in trigger_names


def test_fts_enable_with_tokenize(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(
        ["text", "country"], fts_version="FTS5", tokenize="porter"
    )
    rows = list(table.fts.search("running"))
    assert len(rows) == 1


def test_fts_enable_replace(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text"], fts_version="FTS5")
    table.fts.enable(["text", "country"], fts_version="FTS5", replace=True)
    rows = list(table.fts.search("Japan"))
    assert len(rows) == 1


def test_fts_disable_no_fts(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.disable()


def test_fts_search_include_rank(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text"], fts_version="FTS5")
    rows = list(table.fts.search("tanuki", include_rank=True))
    assert len(rows) == 1
    assert "rank" in rows[0]


def test_fts_search_with_order(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text"], fts_version="FTS5")
    rows = list(table.fts.search("are", order_by="rowid desc"))
    assert [r["rowid"] for r in rows] == [2, 1]


def test_fts_search_query_reserved(fresh_db):
    table = fresh_db["t"]
    table.insert_all(search_records)
    table.fts.enable(["text"], fts_version="FTS5")
    with pytest.raises(ValueError, match="reserved key"):
        list(table.fts.search("tanuki", where_args={"query": "bad"}))


def test_fts_lazy_property(fresh_db):
    table = fresh_db["t"]
    fts1 = table.fts
    fts2 = table.fts
    assert fts1 is fts2
    assert fts1._table is table

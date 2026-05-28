from sqlite_utils import Database
from sqlite_utils.pipeline import IngestConfig, InsertPipeline
import pytest


def test_pipeline_basic_insert(fresh_db):
    config = IngestConfig()
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    assert list(fresh_db["test"].rows) == [
        {"id": 1, "name": "Alice"},
        {"id": 2, "name": "Bob"},
    ]


def test_pipeline_insert_with_pk(fresh_db):
    config = IngestConfig(pk="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    rows = {r["id"]: r["name"] for r in fresh_db["test"].rows}
    assert rows == {1: "Alice", 2: "Bob"}


def test_pipeline_empty(fresh_db):
    config = IngestConfig()
    InsertPipeline(config).ingest(fresh_db["test"], [])
    assert fresh_db["test"].exists() is False


def test_pipeline_upsert(fresh_db):
    config = IngestConfig(pk="id", upsert=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alicia"}, {"id": 3, "name": "Charlie"}],
    )
    rows = {r["id"]: r["name"] for r in fresh_db["test"].rows}
    assert rows == {1: "Alicia", 2: "Bob", 3: "Charlie"}


def test_pipeline_replace(fresh_db):
    config = IngestConfig(pk="id", replace=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alicia"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "Alicia"}]


def test_pipeline_ignore(fresh_db):
    config = IngestConfig(pk="id", ignore=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alicia"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "Alice"}]


def test_pipeline_truncate(fresh_db):
    config = IngestConfig(pk="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    config2 = IngestConfig(pk="id", truncate=True)
    InsertPipeline(config2).ingest(
        fresh_db["test"],
        [{"id": 3, "name": "Charlie"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 3, "name": "Charlie"}]


def test_pipeline_hash_id(fresh_db):
    config = IngestConfig(hash_id="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"name": "Alice"}, {"name": "Bob"}],
    )
    assert fresh_db["test"].count == 2
    rows = list(fresh_db["test"].rows)
    assert rows[0]["id"] is not None
    assert rows[1]["id"] is not None
    assert rows[0]["id"] != rows[1]["id"]


def test_pipeline_hash_id_columns(fresh_db):
    config = IngestConfig(hash_id="id", hash_id_columns=["name"])
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"name": "Alice"}, {"name": "Bob"}],
    )
    assert fresh_db["test"].count == 2


def test_pipeline_conversions(fresh_db):
    config = IngestConfig(conversions={"name": "upper(?)"}, pk="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "alice"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "ALICE"}]


def test_pipeline_extracts(fresh_db):
    config = IngestConfig(extracts=["category"])
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"name": "Alice", "category": "cat1"}],
    )
    rows = list(fresh_db["test"].rows)
    assert isinstance(rows[0]["category"], int)
    assert list(fresh_db["category"].rows) == [{"id": 1, "value": "cat1"}]


def test_pipeline_batch_size(fresh_db):
    config = IngestConfig(pk="id", batch_size=2)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": i, "n": i} for i in range(10)],
    )
    assert fresh_db["test"].count == 10


def test_pipeline_list_mode(fresh_db):
    config = IngestConfig(pk="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [("id", "name"), (1, "Alice"), (2, "Bob")],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]


def test_pipeline_type_detection_csv_strings(fresh_db):
    """When detect_types=True, string '1' should be stored as integer."""
    config = IngestConfig(detect_types=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": "1", "name": "Alice"}, {"id": "2", "name": "Bob"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]


def test_pipeline_type_detection_off_by_default(fresh_db):
    """When detect_types=False (default), string '1' stays as string."""
    config = IngestConfig()
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": "1", "name": "Alice"}],
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": "1", "name": "Alice"}]


def test_pipeline_not_null(fresh_db):
    config = IngestConfig(pk="id", not_null=["name"])
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    col_info = fresh_db["test"].columns
    name_col = [c for c in col_info if c.name == "name"][0]
    assert name_col.notnull == 1


def test_pipeline_defaults(fresh_db):
    """Verify defaults are applied to the column schema."""
    config = IngestConfig(pk="id", defaults={"name": "unnamed"})
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    col_info = fresh_db["test"].columns
    name_col = [c for c in col_info if c.name == "name"][0]
    assert name_col.default_value == "'unnamed'"


def test_pipeline_alter(fresh_db):
    config = IngestConfig(pk="id")
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    config2 = IngestConfig(pk="id", alter=True)
    InsertPipeline(config2).ingest(
        fresh_db["test"],
        [{"id": 2, "name": "Bob", "extra": "newcol"}],
    )
    rows = {r["id"]: r for r in fresh_db["test"].rows}
    assert rows[2]["extra"] == "newcol"
    assert rows[1]["extra"] is None


def test_pipeline_strict(fresh_db):
    config = IngestConfig(pk="id", strict=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    assert fresh_db["test"].count == 1


def test_pipeline_analyze(fresh_db):
    config = IngestConfig(analyze=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [{"name": "Alice"}],
    )
    assert fresh_db["test"].count == 1


def test_pipeline_last_pk_insert(fresh_db):
    config = IngestConfig(pk="id")
    pipeline = InsertPipeline(config)
    pipeline.ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}],
    )
    assert pipeline.last_pk == 1


def test_pipeline_last_pk_multiple(fresh_db):
    """last_pk is only set for single-record inserts."""
    config = IngestConfig(pk="id")
    pipeline = InsertPipeline(config)
    pipeline.ingest(
        fresh_db["test"],
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
    )
    assert pipeline.last_pk is None


def test_pipeline_upsert_requires_pk(fresh_db):
    config = IngestConfig(upsert=True)
    with pytest.raises(Exception):
        InsertPipeline(config).ingest(
            fresh_db["test"],
            [{"name": "Alice"}],
        )


def test_pipeline_insert_reconcile_column_types(fresh_db):
    """suggest_column_types + ValueTracker together produce correct types."""
    config = IngestConfig(detect_types=True)
    InsertPipeline(config).ingest(
        fresh_db["test"],
        [
            {"name": "Alice", "age": "30", "score": "95.5"},
            {"name": "Bob", "age": "25", "score": "88.0"},
        ],
    )
    rows = list(fresh_db["test"].rows)
    assert rows[0] == {"name": "Alice", "age": 30, "score": 95.5}
    assert rows[1] == {"name": "Bob", "age": 25, "score": 88.0}


def test_pipeline_through_insert_all_backward_compat(fresh_db):
    fresh_db["test"].insert_all(
        [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}],
        pk="id",
    )
    assert fresh_db["test"].count == 2
    assert list(fresh_db["test"].rows) == [
        {"id": 1, "name": "Alice"},
        {"id": 2, "name": "Bob"},
    ]


def test_pipeline_upsert_through_insert_all_backward_compat(fresh_db):
    fresh_db["test"].insert_all(
        [{"id": 1, "name": "Alice"}], pk="id"
    )
    fresh_db["test"].insert_all(
        [{"id": 1, "name": "Alicia"}], pk="id", upsert=True
    )
    rows = list(fresh_db["test"].rows)
    assert rows == [{"id": 1, "name": "Alicia"}]


def test_pipeline_default_sentinel_resolution(fresh_db):
    table = fresh_db.table("test", pk="id")
    table.insert({"id": 1, "name": "Alice"})
    table.upsert({"id": 1, "name": "Alicia"})
    rows = list(table.rows)
    assert rows == [{"id": 1, "name": "Alicia"}]

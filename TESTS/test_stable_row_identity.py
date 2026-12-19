# File: TESTS/test_stable_row_identity.py
"""Feature 004 — composite keys, occurrence identity, ignored columns, recipe guard."""

from collections import Counter
from datetime import datetime, timedelta, timezone

import polars as pl
import pytest

import reconstruct
from changelog import ChangeLogStore, compose_key

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _t(n):
    return T0 + timedelta(days=n)


def _store(tmp_path):
    return ChangeLogStore(tmp_path / "s.flux")


def _multiset(df, cols):
    return Counter(map(tuple, df.select(cols).iter_rows()))


def _view(store, n):
    return reconstruct.build_mirror_view(store, _t(n))


# --- composite keys --------------------------------------------------------- #
def test_composition_null_vs_empty_and_separator():
    df = pl.DataFrame(
        {"a": [None, "", "a|b", "a"], "b": ["", "", "c", "b|c"]}, schema={"a": pl.Utf8, "b": pl.Utf8}
    )
    keys = compose_key(df, ["a", "b"], "k")["k"].to_list()
    assert len(set(keys)) == 4


def test_composite_key_null_and_empty_are_distinct_entities(tmp_path):
    s = _store(tmp_path)
    df = pl.DataFrame({"a": [None, ""], "b": ["x", "x"], "v": [1, 2]})
    s.capture(df, key_columns=["a", "b"], captured_at=_t(0))
    view = _view(s, 0)
    assert view.height == 2
    assert _multiset(view, ["a", "b", "v"]) == _multiset(df, ["a", "b", "v"])


def test_composite_key_separator_inside_values(tmp_path):
    s = _store(tmp_path)
    df = pl.DataFrame({"a": ["a|b", "a"], "b": ["c", "b|c"], "v": [1, 2]})
    s.capture(df, key_columns=["a", "b"], captured_at=_t(0))
    assert _view(s, 0).height == 2


def test_composite_key_mixed_dtypes_round_trip_and_update(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame(
        {"order": [1, 1, 2], "line": ["a", "b", "a"], "qty": [5, 6, 7], "price": [1.5, 2.5, None]}
    )
    s.capture(d1, key_columns=["order", "line"], captured_at=_t(0))
    v = _view(s, 0)
    assert v.schema["order"] == pl.Int64 and v.schema["price"] == pl.Float64
    assert _multiset(v, ["order", "line", "qty", "price"]) == _multiset(
        d1, ["order", "line", "qty", "price"]
    )
    d2 = d1.with_columns(pl.when(pl.col("line") == "b").then(60).otherwise(pl.col("qty")).alias("qty"))
    r = s.capture(d2, key_columns=["order", "line"], captured_at=_t(1))
    assert r["events_added"] == 1
    assert _multiset(_view(s, 1), ["order", "line", "qty"]) == _multiset(d2, ["order", "line", "qty"])


def test_composite_key_duplicates_rejected_by_default(tmp_path):
    s = _store(tmp_path)
    with pytest.raises(ValueError, match="duplicate"):
        s.capture(pl.DataFrame({"a": [1, 1], "b": ["x", "x"], "v": [1, 2]}), key_columns=["a", "b"])


def test_cli_compose_key_matches_library():
    from flux_cli import _compose_key

    df = pl.DataFrame({"a": [None, ""], "b": ["", ""]}, schema={"a": pl.Utf8, "b": pl.Utf8})
    assert _compose_key(df, ["a", "b"], "k")["k"].n_unique() == 2


def test_single_key_column_keyword_unchanged(tmp_path):
    s = _store(tmp_path)
    s.capture(pl.DataFrame({"id": [1, 2], "v": [1, 2]}), key_column="id", captured_at=_t(0))
    m = s.read_manifest()
    assert m["key_column"] == "id" and "identity" not in m
    assert _view(s, 0).columns == ["id", "v"]


# --- occurrence ------------------------------------------------------------- #
def _dups():
    return pl.DataFrame(
        {"k": ["a", "a", "a", "b", "c"], "v": [1, 1, 2, 9, 5], "w": ["x", "x", "y", "z", "q"]}
    )


def _occ(s, df, n):
    return s.capture(df, key_columns=["k"], duplicates="occurrence", captured_at=_t(n))


def test_occurrence_roundtrip_and_shuffle_is_noop(tmp_path):
    s = _store(tmp_path)
    df = _dups()
    r = _occ(s, df, 0)
    assert r["events_added"] > 0
    assert _multiset(_view(s, 0), ["k", "v", "w"]) == _multiset(df, ["k", "v", "w"])
    r2 = _occ(s, df.sample(fraction=1.0, shuffle=True, seed=3), 1)
    assert r2["noop"]
    r3 = _occ(s, df.reverse(), 2)
    assert r3["noop"]


def test_occurrence_add_and_remove_one_duplicate(tmp_path):
    s = _store(tmp_path)
    df = _dups()
    _occ(s, df, 0)
    added = pl.concat([df, pl.DataFrame({"k": ["a"], "v": [7], "w": ["n"]})])
    r = _occ(s, added, 1)
    inserts = {"k", "v", "w"}
    ev = pl.read_parquet(s.read_manifest()["events"][-1]["file"].replace("events/", str(s.events_dir) + "/"))
    assert ev["entity_id"].n_unique() == 1
    assert set(ev["field"]) <= inserts
    assert _multiset(_view(s, 1), ["k", "v", "w"]) == _multiset(added, ["k", "v", "w"])
    r = _occ(s, df, 2)
    ev = pl.read_parquet(s.read_manifest()["events"][-1]["file"].replace("events/", str(s.events_dir) + "/"))
    assert ev["entity_id"].n_unique() == 1
    assert ev["field"].to_list() == ["__deleted__"]
    assert _multiset(_view(s, 2), ["k", "v", "w"]) == _multiset(df, ["k", "v", "w"])


def test_occurrence_identical_duplicate_count_change(tmp_path):
    s = _store(tmp_path)
    two = pl.DataFrame({"k": ["a", "a"], "v": [1, 1]})
    three = pl.DataFrame({"k": ["a", "a", "a"], "v": [1, 1, 1]})
    _occ(s, two, 0)
    r = _occ(s, three, 1)
    assert not r["noop"]
    assert _view(s, 1).height == 3
    _occ(s, two, 2)
    assert _view(s, 2).height == 2


def test_occurrence_changed_duplicate_is_delete_plus_insert(tmp_path):
    s = _store(tmp_path)
    df = pl.DataFrame({"k": ["a", "a"], "v": [1, 2]})
    _occ(s, df, 0)
    changed = pl.DataFrame({"k": ["a", "a"], "v": [1, 3]})
    _occ(s, changed, 1)
    ev = pl.read_parquet(s.read_manifest()["events"][-1]["file"].replace("events/", str(s.events_dir) + "/"))
    assert ev.filter(pl.col("field") == "__deleted__").height == 1
    assert ev.filter(pl.col("field") != "__deleted__")["entity_id"].n_unique() == 1
    assert _multiset(_view(s, 1), ["k", "v"]) == _multiset(changed, ["k", "v"])
    assert _multiset(_view(s, 0), ["k", "v"]) == _multiset(df, ["k", "v"])


def test_occurrence_with_composite_key_and_null_parts(tmp_path):
    s = _store(tmp_path)
    df = pl.DataFrame(
        {"a": [None, None, "x"], "b": ["", "", "y"], "v": [1, 1, 2]}, schema_overrides={"a": pl.Utf8}
    )
    _occ_c = lambda d, n: s.capture(  # noqa: E731
        d, key_columns=["a", "b"], duplicates="occurrence", captured_at=_t(n)
    )
    _occ_c(df, 0)
    assert _occ_c(df.reverse(), 1)["noop"]
    assert _view(s, 0).height == 3


def test_default_still_rejects_duplicates(tmp_path):
    s = _store(tmp_path)
    with pytest.raises(ValueError, match="duplicate"):
        s.capture(_dups(), key_column="k")


# --- ignored columns -------------------------------------------------------- #
def test_ignored_only_change_is_noop(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame({"id": [1, 2], "v": [1, 2], "loaded": ["t1", "t1"]})
    s.capture(d1, key_column="id", ignore_columns=["loaded"], captured_at=_t(0))
    r = s.capture(
        d1.with_columns(pl.lit("t2").alias("loaded")),
        key_column="id",
        ignore_columns=["loaded"],
        captured_at=_t(1),
    )
    assert r["noop"]


def test_ignored_and_tracked_change_emits_tracked_and_current_ignored(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame({"id": [1, 2], "v": [1, 2], "loaded": ["t1", "t1"]})
    s.capture(d1, key_column="id", ignore_columns=["loaded"], captured_at=_t(0))
    d2 = pl.DataFrame({"id": [1, 2], "v": [1, 20], "loaded": ["t2", "t2"]})
    r = s.capture(d2, key_column="id", ignore_columns=["loaded"], captured_at=_t(1))
    assert r["events_added"] == 2
    v = _view(s, 1).sort("id")
    assert v["loaded"].to_list() == ["t1", "t2"]


def test_ignored_columns_stored_on_insert_and_listed_in_manifest(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame({"id": [1], "v": [1], "loaded": ["t1"]})
    s.capture(d1, key_column="id", ignore_columns=["loaded"], captured_at=_t(0))
    d2 = pl.DataFrame({"id": [1, 2], "v": [1, 2], "loaded": ["t2", "t2"]})
    s.capture(d2, key_column="id", ignore_columns=["loaded"], captured_at=_t(1))
    v = _view(s, 1).sort("id")
    assert v["loaded"].to_list() == ["t1", "t2"]
    assert s.read_manifest()["identity"]["ignore_columns"] == ["loaded"]


def test_ignored_column_excluded_from_occurrence_hash(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame({"k": ["a", "a", "b"], "v": [1, 2, 3], "loaded": ["t1"] * 3})
    kw = dict(key_columns=["k"], duplicates="occurrence", ignore_columns=["loaded"])
    s.capture(d1, captured_at=_t(0), **kw)
    d2 = d1.with_columns(pl.lit("t2").alias("loaded")).reverse()
    assert s.capture(d2, captured_at=_t(1), **kw)["noop"]


# --- recipe guard ----------------------------------------------------------- #
def test_recipe_recorded_in_manifest(tmp_path):
    s = _store(tmp_path)
    _occ(s, _dups(), 0)
    ident = s.read_manifest()["identity"]
    assert ident["key_columns"] == ["k"]
    assert ident["duplicates"] == "occurrence"
    assert ident["hash_version"]


def test_recipe_mismatch_refused_and_recipe_change_recorded(tmp_path):
    s = _store(tmp_path)
    df = pl.DataFrame({"a": [1, 2], "b": ["x", "y"], "v": [1, 2]})
    s.capture(df, key_columns=["a"], captured_at=_t(0))
    with pytest.raises(ValueError, match="recipe"):
        s.capture(df, key_columns=["a", "b"], captured_at=_t(1))
    with pytest.raises(ValueError, match="recipe"):
        s.capture(df, key_columns=["a"], ignore_columns=["v"], captured_at=_t(1))
    s.capture(df, key_columns=["a", "b"], recipe_change=True, captured_at=_t(2))
    ident = s.read_manifest()["identity"]
    assert ident["key_columns"] == ["a", "b"]
    assert len(ident["changes"]) == 1
    assert _view(s, 2).height == 2
    assert s.capture(df, key_columns=["a", "b"], captured_at=_t(3))["noop"]


def test_legacy_store_accepts_same_single_key(tmp_path):
    s = _store(tmp_path)
    s.capture(pl.DataFrame({"id": [1], "v": [1]}), key_column="id", captured_at=_t(0))
    assert s.capture(pl.DataFrame({"id": [1], "v": [2]}), key_columns=["id"], captured_at=_t(1))["events_added"] == 1


# --- scale ------------------------------------------------------------------ #
def test_scale_1m_rows_1pct_duplicates(tmp_path):
    n = 1_000_000
    base = pl.DataFrame(
        {
            "a": pl.int_range(0, n, eager=True) % (n - n // 100),
            "b": ["x"] * n,
            "v": pl.int_range(0, n, eager=True) % 97,
        }
    )
    s = _store(tmp_path)
    kw = dict(key_columns=["a", "b"], duplicates="occurrence")
    assert s.capture(base, captured_at=_t(0), **kw)["events_added"] > 0
    shuffled = base.sample(fraction=1.0, shuffle=True, seed=1)
    assert s.capture(shuffled, captured_at=_t(1), **kw)["noop"]


# --- audit fixes ------------------------------------------------------------ #
_OCC = dict(key_columns=["k"], duplicates="occurrence")


def test_fa_added_column_does_not_rekey_repeated_rows(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"k": [1, 1, 2], "a": ["x", "x", "y"]})
    s.capture(d, captured_at=_t(0), **_OCC)
    assert s.read_manifest()["identity"]["hash_columns"] == ["a", "k"]
    r = s.capture(d.with_columns(pl.lit("n").alias("new")), captured_at=_t(1), **_OCC)
    ev = pl.read_parquet(s.list_events()).filter(pl.col("timestamp") > _t(0))
    assert set(ev["field"]) == {"new"} and r["events_added"] == 3
    assert _view(s, 1).height == 3


def test_fa_dropped_hashed_column_needs_recipe_change(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"k": [1, 1], "a": ["x", "y"]})
    s.capture(d, captured_at=_t(0), **_OCC)
    with pytest.raises(ValueError, match="hashed column"):
        s.capture(d.drop("a"), captured_at=_t(1), **_OCC)


def test_fa_int_float_drift_does_not_rekey(tmp_path):
    s = _store(tmp_path)
    s.capture(pl.DataFrame({"k": [1, 1], "n": [3, 3]}), captured_at=_t(0), **_OCC)
    r = s.capture(pl.DataFrame({"k": [1.0, 1.0], "n": [3.0, 3.0]}), captured_at=_t(1), **_OCC)
    ev = pl.read_parquet(s.list_events()).filter(pl.col("timestamp") > _t(0))
    assert "__deleted__" not in set(ev["field"])
    k1 = compose_key(pl.DataFrame({"a": [1]}), ["a"], "x")["x"][0]
    k2 = compose_key(pl.DataFrame({"a": [1.0]}), ["a"], "x")["x"][0]
    k3 = compose_key(pl.DataFrame({"a": [-0.0]}), ["a"], "x")["x"][0]
    k4 = compose_key(pl.DataFrame({"a": [0]}), ["a"], "x")["x"][0]
    assert k1 == k2 and k3 == k4
    assert r is not None


def test_fa_hash_columns_explicit_and_change_guarded(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"k": [1, 1], "a": ["x", "y"], "b": [1, 1]})
    s.capture(d, hash_columns=["a"], captured_at=_t(0), **_OCC)
    assert s.read_manifest()["identity"]["hash_columns"] == ["a"]
    assert s.capture(d.with_columns(pl.lit(9).alias("b")), captured_at=_t(1), **_OCC)["events_added"] == 2
    with pytest.raises(ValueError, match="recipe"):
        s.capture(d, hash_columns=["a", "b"], captured_at=_t(2), **_OCC)


def test_fb_ignored_refreshed_on_tracked_update_only(tmp_path):
    s = _store(tmp_path)
    d1 = pl.DataFrame({"id": [1, 2], "v": [1, 2], "loaded": ["t1", "t1"]})
    kw = dict(key_column="id", ignore_columns=["loaded"])
    s.capture(d1, captured_at=_t(0), **kw)
    d2 = pl.DataFrame({"id": [1, 2], "v": [1, 20], "loaded": ["t2", "t2"]})
    r = s.capture(d2, captured_at=_t(1), **kw)
    assert r["events_added"] == 2
    assert _view(s, 1).sort("id")["loaded"].to_list() == ["t1", "t2"]
    assert s.ignored_columns() == ["loaded"]


def test_fc_legacy_composite_store_refused_then_kept(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"a": ["x", "y"], "b": ["1", "2"], "v": [1, 2]})
    legacy = compose_key(d, ["a", "b"], "row_key", legacy=True)
    assert legacy["row_key"].to_list() == ["x|1", "y|2"]
    s.capture(legacy, key_column="row_key", captured_at=_t(0))
    with pytest.raises(ValueError, match="legacy composite key format"):
        s.capture(d, key_columns=["a", "b"], captured_at=_t(1))
    r = s.capture(d, key_columns=["a", "b"], legacy_key_format=True, captured_at=_t(2))
    assert r["noop"]
    assert s.read_manifest()["identity"]["key_format_version"] == 1


def test_fc_cli_compare_on_legacy_store(tmp_path):
    from flux_cli import main

    d = pl.DataFrame({"a": ["x", "y"], "b": ["1", "2"], "v": [1, 2]})
    s = _store(tmp_path)
    s.capture(compose_key(d, ["a", "b"], "row_key", legacy=True), key_column="row_key")
    d.write_parquet(tmp_path / "b.parquet")
    d.write_parquet(tmp_path / "a.parquet")
    args = ["compare", str(tmp_path / "s.flux"), str(tmp_path / "b.parquet"),
            str(tmp_path / "a.parquet"), "--key", "a", "b"]
    assert main(args) == 2
    assert main(args + ["--legacy-key-format"]) == 0


def test_fe_view_before_recipe_change_backfills_old_key(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"id": [1, 2], "a": ["x", "y"]})
    s.capture(d, key_column="id", captured_at=_t(0))
    s.capture(d, key_columns=["id"], duplicates="occurrence", recipe_change=True, captured_at=_t(2))
    old = _view(s, 0).sort("a")
    assert old["id"].to_list() == [1, 2]
    assert _view(s, 2).sort("a")["id"].to_list() == [1, 2]


def test_ff_recipe_mismatch_reported_before_duplicates(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"k": [1, 1], "v": [1, 2]})
    s.capture(d, captured_at=_t(0), **_OCC)
    with pytest.raises(ValueError, match="identity recipe differs"):
        s.capture(d, key_column="k", captured_at=_t(1))


def test_fg_resurrection_with_nulls_is_faithful(tmp_path):
    s = _store(tmp_path)
    sc = {"id": pl.Int64, "a": pl.Utf8, "b": pl.Utf8}
    mk = lambda rows: pl.DataFrame(rows, schema=sc, orient="row")  # noqa: E731
    s.capture(mk([(1, "x", "p"), (2, "y", "q")]), key_column="id", captured_at=_t(0))
    s.capture(mk([(2, "y", "q")]), key_column="id", captured_at=_t(1))
    s.capture(mk([(1, "x", None), (2, "y", "q")]), key_column="id", captured_at=_t(2))
    v = _view(s, 2).sort("id")
    assert v["b"].to_list() == [None, "q"]


def test_fg_all_null_resurrection_is_present(tmp_path):
    s = _store(tmp_path)
    sc = {"id": pl.Int64, "a": pl.Utf8}
    mk = lambda rows: pl.DataFrame(rows, schema=sc, orient="row")  # noqa: E731
    s.capture(mk([(1, "x"), (2, "y")]), key_column="id", captured_at=_t(0))
    s.capture(mk([(2, "y")]), key_column="id", captured_at=_t(1))
    s.capture(mk([(1, None), (2, "y")]), key_column="id", captured_at=_t(2))
    v = _view(s, 2).sort("id")
    assert v["id"].to_list() == [1, 2] and v["a"].to_list() == [None, "y"]


def test_fa_nan_and_inf_in_hashed_columns(tmp_path):
    s = _store(tmp_path)
    d = pl.DataFrame({"k": [1, 1, 1], "f": [float("nan"), float("inf"), -0.0]})
    s.capture(d, captured_at=_t(0), **_OCC)
    assert s.capture(d.reverse(), captured_at=_t(1), **_OCC)["noop"]

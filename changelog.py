# File: changelog.py
"""Append-only change-log writer for the ``<name>.flux/`` store.

This module is the single *writer* for the changelog-first storage pivot
(feature ``001-changelog-first-pivot``). It owns:

- the dtype codec (``encode_value`` / ``decode_value``)
- UTC normalization (``to_utc``)
- the Change Event Polars schema
- the row-hash prefilter (``hash_rows``) and content-derived ``snapshot_id``
- the ``ChangeLogStore`` substrate: manifest I/O, atomic events writer,
  file listing/pruning, current-state read-back, the keyed diff, and
  idempotent ``capture``.

Reads/reconstruction live in ``reconstruct.py``. See
``specs/001-changelog-first-pivot/contracts/changelog-store.md``.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

import polars as pl

if TYPE_CHECKING:  # pragma: no cover - type-checking only, no runtime import
    from storage.base import StorageBackend

SCHEMA_VERSION = 1

# Reserved field name for a deletion-marker row (one per vanished entity).
DELETED_FIELD = "__deleted__"

# Manifest the reader treats as authoritative (only listed files are valid history).
MANIFEST_NAME = "manifest.json"
EVENTS_DIR = "events"


# --------------------------------------------------------------------------- #
# dtype codec (T004)                                                          #
# --------------------------------------------------------------------------- #
# Canonical type tags stored in the `dtype` column. A genuine SQL null is the
# Python value None in the `value` column (NEVER the literal string "NULL") —
# `dtype="null"` marks a deletion-marker row.
NULL_DTYPE = "null"


def dtype_tag(dtype: pl.DataType) -> str:
    """Canonicalize a Polars dtype to the stored ``dtype`` tag.

    Single source of truth shared by the schema (T006), the diff (T014), and
    the codec, so encode/decode always agree with what produced the tag.
    """
    if dtype == pl.Int64:
        return "int64"
    if dtype == pl.Float64:
        return "float64"
    if dtype == pl.Boolean:
        return "bool"
    if dtype == pl.Utf8:  # pl.String alias
        return "utf8"
    if isinstance(dtype, pl.Datetime):
        # e.g. datetime[us, UTC]
        tz = dtype.time_zone or "UTC"
        return f"datetime[{dtype.time_unit}, {tz}]"
    if dtype == pl.Null:
        return NULL_DTYPE
    # Fallback: lower-cased polars repr (keeps the codec total without guessing).
    return str(dtype).lower()


def _norm(dtype: str) -> str:
    return (dtype or "").strip().lower()


def tag_to_dtype(tag: str) -> pl.DataType:
    """Inverse of :func:`dtype_tag`: a stored type tag → the Polars dtype.

    Lets the reader rebuild a typed schema from the manifest (which stores tags),
    so reconstruction restores original types (API-4).
    """
    d = _norm(tag)
    if d.startswith("int"):
        return pl.Int64
    if d.startswith("float"):
        return pl.Float64
    if d in ("bool", "boolean"):
        return pl.Boolean
    if d == NULL_DTYPE:
        return pl.Null
    if d.startswith("datetime"):
        # parse "datetime[<unit>, <tz>]"; default to (us, UTC)
        unit, tz = "us", "UTC"
        inside = tag[tag.find("[") + 1 : tag.rfind("]")] if "[" in tag else ""
        if inside:
            parts = [p.strip() for p in inside.split(",")]
            if parts and parts[0]:
                unit = parts[0]
            if len(parts) > 1 and parts[1]:
                tz = parts[1]
        return pl.Datetime(unit, tz)
    return pl.Utf8


def encode_value(v: Any, dtype: str) -> Optional[str]:
    """Encode a Python value to its string cell representation (T004).

    Returns ``None`` for a genuine null (so the parquet ``value`` column holds a
    real null, not the string ``"NULL"``). ``dtype`` is a canonical type tag.
    """
    if v is None:
        return None
    d = _norm(dtype)
    if d == NULL_DTYPE:
        return None
    if d.startswith("int"):
        return str(int(v))
    if d.startswith("float"):
        return repr(float(v))  # repr round-trips float64 losslessly
    if d in ("bool", "boolean"):
        return "true" if bool(v) else "false"
    if d.startswith("datetime"):
        # tz-aware ISO 8601; preserves microseconds when present
        return v.isoformat()
    # utf8 / str / string / any other tag → string form
    return str(v)


def decode_value(value: Optional[str], dtype: str) -> Any:
    """Decode a stored string cell back to its original typed value (T004)."""
    d = _norm(dtype)
    if value is None or d == NULL_DTYPE:
        return None
    if d.startswith("int"):
        return int(value)
    if d.startswith("float"):
        return float(value)
    if d in ("bool", "boolean"):
        return value.strip().lower() == "true"
    if d.startswith("datetime"):
        dt = datetime.fromisoformat(value)
        return to_utc(dt)
    return value


# --------------------------------------------------------------------------- #
# UTC normalization (T005)                                                    #
# --------------------------------------------------------------------------- #
def to_utc(ts: datetime) -> datetime:
    """Normalize a timestamp to UTC (FR-008).

    tz-aware → convert to UTC; tz-naive → *declare* it UTC (no shift). Every
    event ``timestamp`` flows through here so the store is timezone-uniform.
    """
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


# --------------------------------------------------------------------------- #
# Change Event schema (T006)                                                  #
# --------------------------------------------------------------------------- #
def change_event_schema() -> dict[str, pl.DataType]:
    """Return the ordered Polars schema for a Change Event frame (T006).

    Mirrors ``contracts/changelog-store.md`` → ``events/<ts>.parquet`` columns.
    ``value`` is a nullable Utf8 (a genuine null / deletion marker is a real
    null, decoded back to its type via ``dtype``). ``timestamp`` is UTC.
    """
    return {
        "entity_id": pl.Utf8,
        "timestamp": pl.Datetime("us", "UTC"),
        "field": pl.Utf8,
        "value": pl.Utf8,  # nullable; decoded via `dtype`
        "dtype": pl.Utf8,
        "snapshot_id": pl.Utf8,
    }


# --------------------------------------------------------------------------- #
# Row-hash prefilter (T012) + content-derived snapshot id (T013)             #
# --------------------------------------------------------------------------- #
def _non_key_columns(df: pl.DataFrame, key_column: str) -> list[str]:
    """Non-key columns in a stable (sorted) order — the canonicalization for hashing."""
    return sorted(c for c in df.columns if c != key_column)


def hash_rows(df: pl.DataFrame, key_column: str, exclude: tuple[str, ...] = ()) -> pl.Series:
    """Per-row content hash over the canonicalized non-key columns (T012 / R1, R2).

    Used as a cheap prefilter: a row whose non-key hash is unchanged between the
    prior and new frame cannot have any changed cell, so it never reaches the
    (expensive) melt+compare. Column order is stabilized (sorted) so the hash is
    canonical regardless of input column order.
    """
    non_key = [c for c in _non_key_columns(df, key_column) if c not in exclude]
    if not non_key:
        # Key-only table: no content to hash; all rows hash identically.
        return pl.Series("row_hash", [0] * df.height, dtype=pl.UInt64)
    return df.select(non_key).hash_rows().alias("row_hash")


def snapshot_id(df: pl.DataFrame, key_column: str) -> str:
    """Content-derived id of a snapshot (T013 / R3).

    Deterministic across processes for identical content: rows are canonicalized
    (sorted by key, columns sorted) and folded — via per-row hashes — into a
    sha256 digest. Re-capturing the same snapshot yields the same id, which the
    capture idempotency anti-join uses to recognise an already-recorded batch.
    """
    cols = [key_column] + _non_key_columns(df, key_column)
    canon = df.select(cols).sort(key_column)
    h = hashlib.sha256()
    for v in canon.hash_rows().to_list():
        h.update(int(v).to_bytes(8, "little", signed=False))
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Composite keys and occurrence identity (feature 004)                        #
# --------------------------------------------------------------------------- #
# Written to the manifest with an occurrence recipe. Bump when the canonical text
# form or the hash function changes: ranks computed under another version are not
# comparable.
HASH_VERSION = "sha256-lenprefix-v2-canonnum+h16-occ1"
KEY_FORMAT_VERSION = 2
DUPLICATES_MODES = ("reject", "occurrence")
DEFAULT_KEY_NAME = "row_key"


def _text_expr(col: str, dtype: pl.DataType) -> pl.Expr:
    """Canonical text of a key or hashed cell.

    A float that is a whole number below 9e15 in magnitude is written as its integer
    (so ``1`` and ``1.0``, or ``-0.0`` and ``0``, are the same text). Any other float
    uses Polars' shortest round-trip text. Every other dtype uses its Utf8 cast, so
    Int32 and Int64 agree.
    """
    x = pl.col(col)
    if dtype.is_float():
        whole = x.is_finite() & (x == x.round(0)) & (x.abs() < 9e15)
        return pl.when(whole).then(x.cast(pl.Int64, strict=False).cast(pl.Utf8)).otherwise(x.cast(pl.Utf8))
    return x.cast(pl.Utf8)


def _part_expr(col: str, dtype: pl.DataType = pl.Utf8) -> pl.Expr:
    """One key part: ``~`` for NULL, else ``<chars>:<text>``.

    Length-prefixing makes the composition collision-free whatever the values
    contain, and ``~`` cannot start a length-prefixed part, so NULL differs from
    the empty string (``0:``).
    """
    text = _text_expr(col, dtype)
    return (
        pl.when(text.is_null())
        .then(pl.lit("~"))
        .otherwise(pl.concat_str([text.str.len_chars().cast(pl.Utf8), pl.lit(":"), text]))
    )


def compose_key(
    df: pl.DataFrame, keys: list[str] | tuple[str, ...], dest: str, *, legacy: bool = False
) -> pl.DataFrame:
    """Add ``dest``: one null-safe, collision-free Utf8 key built from ``keys``.

    ``legacy=True`` writes the pre-004 form (``a|b``, NULL as empty text), which
    collides for some values; it exists only to keep appending to an older store.
    """
    if legacy:
        return df.with_columns(
            pl.concat_str(
                [pl.col(k).cast(pl.Utf8).fill_null("") for k in keys], separator="|"
            ).alias(dest)
        )
    return df.with_columns(
        pl.concat_str([_part_expr(k, df.schema[k]) for k in keys], separator="|").alias(dest)
    )


def _content_hashes(df: pl.DataFrame, columns: list[str]) -> list[str]:
    """Stable sha256 of each row over ``columns`` (sorted by name), canonical text form."""
    cols = sorted(columns)
    if not cols or df.is_empty():
        return ["" for _ in range(df.height)]
    text = df.select(
        pl.concat_str([_part_expr(c, df.schema[c]) for c in cols], separator="|").alias("t")
    )["t"]
    return [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in text.to_list()]


def occurrence_key(
    df: pl.DataFrame,
    keys: list[str],
    dest: str,
    hash_columns: list[str],
    *,
    legacy: bool = False,
) -> pl.DataFrame:
    """Add ``dest``, the identity of each row when keys may repeat.

    A row with a unique key gets ``<key>|#0``. Rows sharing a key get
    ``<key>|h<content-hash>|#<n>``: the hash covers the tracked columns, and ``n``
    counts rows with the same key and the same hash. Neither depends on source row
    order. Adding, removing or changing one duplicate then touches only that row's
    identity, never the others'. The hash is computed only for repeated keys.
    """
    tracked = list(hash_columns)
    d = compose_key(df.with_row_index("__row"), keys, "__k", legacy=legacy)
    dup = d.filter(d["__k"].is_duplicated())
    if dup.is_empty():
        suffix = pl.lit("|#0")
        ranked = d
    else:
        hashes = [h[:16] for h in _content_hashes(dup.select(tracked), tracked)]
        dup = (
            dup.select("__row", "__k")
            .with_columns(pl.Series("__h", hashes))
            .with_columns(
                pl.int_range(pl.len(), dtype=pl.UInt32).over(["__k", "__h"]).alias("__n")
            )
            .with_columns(
                pl.concat_str(
                    [pl.lit("|h"), pl.col("__h"), pl.lit("|#"), pl.col("__n").cast(pl.Utf8)]
                ).alias("__s")
            )
            .select("__row", "__s")
        )
        ranked = d.join(dup, on="__row", how="left")
        suffix = pl.col("__s").fill_null("|#0")
    return (
        ranked.sort("__row")
        .with_columns(pl.concat_str([pl.col("__k"), suffix]).alias(dest))
        .drop([c for c in ("__row", "__k", "__s") if c in ranked.columns])
    )


def identity_recipe(
    keys: list[str],
    effective_key: str,
    duplicates: str,
    ignore: tuple[str, ...],
    hash_columns: Optional[list[str]] = None,
    key_format_version: Optional[int] = None,
) -> dict:
    """The row-identity recipe recorded in the manifest."""
    return {
        "key_columns": list(keys),
        "key_column": effective_key,
        "duplicates": duplicates,
        "ignore_columns": sorted(ignore),
        "hash_columns": sorted(hash_columns) if hash_columns is not None else None,
        "hash_version": HASH_VERSION if duplicates == "occurrence" else None,
        "key_format_version": key_format_version,
    }


_RECIPE_KEYS = (
    "key_columns",
    "key_column",
    "duplicates",
    "ignore_columns",
    "hash_columns",
    "hash_version",
    "key_format_version",
)


def _is_default_recipe(r: dict) -> bool:
    return (
        len(r["key_columns"]) == 1
        and r["key_columns"][0] == r["key_column"]
        and r["duplicates"] == "reject"
        and not r["ignore_columns"]
    )


def _stored_recipe(manifest: dict) -> Optional[dict]:
    """The recipe a store was written under; legacy stores read as the default recipe."""
    ident = manifest.get("identity")
    if ident:
        return {k: ident.get(k) for k in _RECIPE_KEYS}
    if manifest.get("events") and manifest.get("key_column"):
        k = manifest["key_column"]
        return identity_recipe([k], k, "reject", ())
    return None


class ChangeLogStore:
    """Append-only store backed by a ``<name>.flux/`` folder.

    Glob-readable (``SELECT * FROM '<name>.flux/events/*.parquet'``); the
    ``manifest.json`` is the authoritative commit point. See the store contract.
    """

    _deleted_ids: set = frozenset()

    def __init__(self, path: str | Path, *, backend: Optional["StorageBackend"] = None):
        self.path = Path(path)
        self.events_dir = self.path / EVENTS_DIR
        self.manifest_path = self.path / MANIFEST_NAME

        # Storage-backend seam (feature 003, T007/T008). Additive keyword:
        # existing `ChangeLogStore(path)` calls are unaffected (G3) and now
        # default to `LocalFolderStore(path)` — behavior-identical to the old
        # inline local-filesystem I/O, just moved behind the seam. Imported
        # lazily to avoid a module-load-time cycle (`storage.local_folder`
        # imports helpers from this module).
        if backend is None:
            from storage.local_folder import LocalFolderStore

            backend = LocalFolderStore(self.path)
        self.backend = backend

    # --- manifest I/O (T007) — delegates to the storage backend ------------- #
    def read_manifest(self) -> dict:
        """Return the manifest dict (FR-014 / STORE-4).

        Delegates to the storage backend (default ``LocalFolderStore``, which
        returns the exact same on-disk shape this method always has): only
        files listed under ``events`` are valid history; an orphan parquet on
        disk but absent here is ignored. Returns a fresh empty manifest when
        the store does not exist yet.
        """
        return self.backend.read_manifest()

    def write_manifest(self, manifest: dict) -> None:
        """Atomically write the manifest — the commit point (delegates to the backend)."""
        self.backend.write_manifest(manifest)

    # --- atomic events writer (T008) — delegates to the storage backend ---- #
    def _append_events(
        self,
        events: pl.DataFrame,
        snapshot_id: str,
        key_column: str,
        schema: dict,
        stamp: Optional[datetime] = None,
        identity: Optional[dict] = None,
    ) -> dict:
        """Atomically append one immutable events file and commit the manifest (FR-013).

        Delegates to the storage backend, which performs the exact same
        crash-safe protocol this method always has: write
        ``events/.<ts>.parquet.tmp`` → fsync → atomic rename to
        ``events/<ts>.parquet`` → recompute manifest in memory → atomic
        manifest rewrite (STORE-4/STORE-5, R5 file-skip).
        """
        if identity is None:
            return self.backend._append_events(
                events, snapshot_id, key_column, schema, stamp=stamp
            )
        return self.backend._append_events(
            events, snapshot_id, key_column, schema, stamp=stamp, identity=identity
        )

    # --- file listing / pruning (T009) — delegates to the storage backend -- #
    def list_events(self, as_of: Optional[datetime] = None, window=None) -> list[Path]:
        """Return manifest-valid event files (chronological), with file-skip pruning (R5).

        Delegates to the storage backend. Only files listed in the manifest
        are considered (orphan parquet ignored, STORE-4). A file is pruned
        when its ``[ts_min, ts_max]`` range cannot contain any event in scope:

        - ``as_of`` (a UTC datetime): drop files whose ``ts_min`` is strictly after
          ``as_of`` (they lie entirely in the future relative to the query).
        - ``window`` (``(lo, hi)``, either bound optional): drop files whose range
          lies entirely outside ``[lo, hi]``.
        """
        return self.backend.list_events(as_of=as_of, window=window)

    # --- store read-back: current state (generalized by reconstruct T020) -- #
    def _read_all_events(self, as_of: Optional[datetime] = None) -> pl.DataFrame:
        """All change events (for reconstruction).

        For TABLE backends (Delta/Iceberg/Parquet-dataset) read via the backend's
        LIVE table scan (`read_events`) rather than a capture-time file ledger:
        table maintenance (Delta OPTIMIZE/VACUUM, Iceberg rewrite/expire) physically
        replaces/removes the data files a static ledger references, which would raise
        FileNotFoundError on reconstruction (audit H3). The live scan always reflects
        the table's current files. Folder/object backends keep the file-skip-pruned
        path (their event files are FluxState-owned and immutable).
        """
        caps = getattr(self.backend, "capabilities", None)
        if caps is not None and getattr(caps, "is_table", False):
            df = self.backend.read_events()
            if df is None or df.is_empty():
                return pl.DataFrame(schema=change_event_schema())
            return df
        files = self.list_events(as_of=as_of)
        if not files:
            return pl.DataFrame(schema=change_event_schema())
        return pl.concat([pl.read_parquet(f) for f in files], how="vertical")

    def _materialize_current(
        self, pl_schema: dict, key_column: str, as_of: Optional[datetime] = None
    ) -> Optional[pl.DataFrame]:
        """Reconstruct the live wide table state (latest value per cell, typed).

        Returns ``None`` for an empty store. Entities whose most recent lifecycle
        event is a ``__deleted__`` marker are excluded (US3 refines the resurrection
        chain in T024; with no deletions this is a no-op). Used by ``capture`` to
        obtain the prior frame to diff; ``reconstruct.build_mirror_view`` (T020)
        generalizes this with arbitrary ``as_of``.
        """
        self._deleted_ids = set()
        events = self._read_all_events(as_of=as_of)
        if events.is_empty():
            return None
        if as_of is not None:
            events = events.filter(pl.col("timestamp") <= to_utc(as_of))
        if events.is_empty():
            return None

        # Latest event per (entity_id, field) by timestamp.
        latest = (
            events.sort("timestamp")
            .group_by(["entity_id", "field"], maintain_order=True)
            .last()
        )

        # Drop entities currently deleted (latest event of the entity is __deleted__).
        entity_last = (
            events.sort("timestamp").group_by("entity_id", maintain_order=True).last()
        )
        deleted_ids = entity_last.filter(pl.col("field") == DELETED_FIELD)["entity_id"].to_list()
        self._deleted_ids = set(deleted_ids)
        latest = latest.filter(
            (pl.col("field") != DELETED_FIELD) & (~pl.col("entity_id").is_in(deleted_ids))
        )
        if latest.is_empty():
            return None

        fields = [c for c in pl_schema if c != key_column]
        wide = latest.pivot(
            on="field", index="entity_id", values="value", aggregate_function="first"
        )
        for f in fields:
            if f not in wide.columns:
                wide = wide.with_columns(pl.lit(None, dtype=pl.Utf8).alias(f))

        # Decode entity_id → key dtype and each field → its dtype.
        key_dtype = pl_schema[key_column]
        cols = [
            wide["entity_id"]
            .map_elements(
                lambda v, _t=dtype_tag(key_dtype): decode_value(v, _t), return_dtype=key_dtype
            )
            .alias(key_column)
        ]
        for f in fields:
            pdt = pl_schema[f]
            cols.append(
                wide[f]
                .map_elements(
                    lambda v, _t=dtype_tag(pdt): decode_value(v, _t), return_dtype=pdt
                )
                .alias(f)
            )
        return pl.DataFrame(cols).select([key_column, *fields])

    def _schema_tags(self, df: pl.DataFrame, key_column: str) -> dict:
        """Full column → dtype-tag map (INCLUDING the key) stamped into the manifest,
        so a reader can rebuild the typed schema without the original frame (T020)."""
        return {c: dtype_tag(df.schema[c]) for c in df.columns}

    # --- keyed diff (T014) -------------------------------------------------- #
    def _diff(
        self,
        prev: Optional[pl.DataFrame],
        new: pl.DataFrame,
        key_column: str,
        *,
        timestamp: datetime,
        snap_id: str,
        ignore: tuple[str, ...] = (),
        resurrect_ids: frozenset = frozenset(),
    ) -> pl.DataFrame:
        """Keyed full-outer diff → INSERT/UPDATE Change Events (T014 / R1).

        Row-hash prefilter (T012) gates the expensive melt so only the rows that
        actually changed (or exist on a single side) are unpivoted — keeping the
        work proportional to the *changed* rows, not rows × columns. Per-cell
        comparison is null-safe (Polars ``ne_missing``), so ``None``-vs-``None``
        is not a change and a value→null transition IS recorded.

        Emits INSERT (new key, incl. resurrection), UPDATE (changed cell), and
        DELETE (one ``__deleted__`` marker per vanished entity) events (T014 + T023).

        ``ignore`` columns take no part in change detection, so a row whose only
        difference is an ignored column is unchanged. When a row does change in a
        tracked column, its ignored cells that differ are written too. A row
        re-inserted after a delete (``resurrect_ids``) gets an event for every cell,
        NULL included, so values from before the delete cannot show through.
        """
        timestamp = to_utc(timestamp)
        fields = _non_key_columns(new, key_column)
        dtypes = {c: dtype_tag(new.schema[c]) for c in fields}

        new_keys = set(new[key_column].to_list())
        prev_keys = (
            set() if prev is None or prev.is_empty() else set(prev[key_column].to_list())
        )
        insert_keys = new_keys - prev_keys
        common_keys = new_keys & prev_keys
        delete_keys = prev_keys - new_keys  # in prior LIVE state, gone from snapshot

        long_parts: list[pl.DataFrame] = []

        # --- INSERTs (incl. RESURRECTION): non-null cells of a (re)appearing row.
        # `prev` is the live state (deleted entities excluded by _materialize_current),
        # so a previously-deleted id reappearing is a new key here → SET events under
        # the SAME entity_id, giving a continuous trail (U1 / resurrection).
        if insert_keys:
            ins = new.filter(pl.col(key_column).is_in(list(insert_keys)))
            ins_long = self._encode_long(ins, key_column, dtypes)
            if resurrect_ids:
                ins_long = ins_long.filter(
                    pl.col("value").is_not_null() | pl.col("entity_id").is_in(list(resurrect_ids))
                )
            else:
                ins_long = ins_long.filter(pl.col("value").is_not_null())
            long_parts.append(ins_long)

        # --- DELETEs: ONE __deleted__ marker row per vanished entity (U1), not a
        # null row per column. value=None / dtype="null" (set in the select below).
        if delete_keys:
            del_long = pl.DataFrame(
                {"entity_id": [str(k) for k in sorted(delete_keys)]}
            ).with_columns(
                pl.lit(DELETED_FIELD).alias("field"),
                pl.lit(None, dtype=pl.Utf8).alias("value"),
            )
            long_parts.append(del_long.select("entity_id", "field", "value"))

        # --- UPDATEs: prefilter common keys by row-hash, melt only changed ---
        if common_keys:
            common = sorted(common_keys)
            ph = prev.filter(pl.col(key_column).is_in(common)).sort(key_column)
            nh = new.filter(pl.col(key_column).is_in(common)).sort(key_column)
            changed_mask = hash_rows(ph, key_column, ignore) != hash_rows(nh, key_column, ignore)
            if changed_mask.any():
                new_changed = nh.filter(changed_mask)
                prev_changed = ph.filter(changed_mask)
                new_long = self._encode_long(new_changed, key_column, dtypes)
                prev_long = self._encode_long(prev_changed, key_column, dtypes)
                merged = new_long.join(
                    prev_long, on=["entity_id", "field"], how="left", suffix="_old"
                )
                upd_long = merged.filter(
                    pl.col("value").ne_missing(pl.col("value_old"))  # null-safe inequality
                ).select("entity_id", "field", "value")
                long_parts.append(upd_long)

        if not long_parts:
            return pl.DataFrame(schema=change_event_schema())

        combined = pl.concat(long_parts, how="vertical")
        events = combined.select(
            pl.col("entity_id"),
            pl.lit(timestamp).cast(pl.Datetime("us", "UTC")).alias("timestamp"),
            pl.col("field"),
            pl.col("value").cast(pl.Utf8),
            # __deleted__ marker → dtype "null"; tracked fields → their tag.
            pl.col("field")
            .replace_strict(dtypes, default=NULL_DTYPE, return_dtype=pl.Utf8)
            .alias("dtype"),
            pl.lit(snap_id).alias("snapshot_id"),
        )
        return events.cast(change_event_schema())

    @staticmethod
    def _encode_long(df: pl.DataFrame, key_column: str, dtypes: dict) -> pl.DataFrame:
        """Encode non-key cells to their string form and unpivot to (entity_id, field, value)."""
        encoded = [
            pl.col(c)
            .map_elements(lambda v, _t=dtypes[c]: encode_value(v, _t), return_dtype=pl.Utf8)
            .alias(c)
            for c in dtypes
        ]
        wide = df.select(
            [pl.col(key_column).cast(pl.Utf8).alias("entity_id"), *encoded]
        )
        return wide.unpivot(
            index="entity_id", on=list(dtypes), variable_name="field", value_name="value"
        )

    # --- schema-evolution tombstones (column drop) -------------------------- #
    def _dropped_field_events(
        self,
        df: pl.DataFrame,
        key_column: str,
        prior_schema: dict,
        timestamp: datetime,
        snap_id: str,
    ) -> pl.DataFrame:
        """Field-level null events for columns dropped from the monitored schema.

        A column in the store's union schema but absent from the incoming snapshot
        is being dropped. For each currently-live entity still holding a non-null
        value for that column, emit one null-value event so reconstruction returns
        NULL (not the stale last value) for the column at/after ``timestamp``.
        Idempotent: once tombstoned the live value is null, so re-capturing a snapshot
        that still omits the column finds nothing to tombstone.
        """
        dropped = [c for c in prior_schema if c != key_column and c not in df.columns]
        if not dropped:
            return pl.DataFrame(schema=change_event_schema())

        # Materialize the current live state for just the dropped columns (+ key).
        # decode types here are irrelevant (we only test null-ness) — but a valid
        # typed schema is required, so map each stored tag back to a Polars dtype.
        sub_schema: dict = {key_column: tag_to_dtype(prior_schema[key_column])}
        for c in dropped:
            sub_schema[c] = tag_to_dtype(prior_schema[c])
        prev = self._materialize_current(sub_schema, key_column)
        if prev is None or prev.is_empty():
            return pl.DataFrame(schema=change_event_schema())

        parts: list[pl.DataFrame] = []
        for c in dropped:
            live = prev.filter(pl.col(c).is_not_null())
            if live.is_empty():
                continue
            parts.append(
                pl.DataFrame({"entity_id": live[key_column].cast(pl.Utf8)}).with_columns(
                    pl.lit(c).alias("field"),
                    pl.lit(None, dtype=pl.Utf8).alias("value"),
                    pl.lit(prior_schema[c]).alias("dtype"),
                )
            )
        if not parts:
            return pl.DataFrame(schema=change_event_schema())

        combined = pl.concat(parts, how="vertical")
        return combined.select(
            pl.col("entity_id"),
            pl.lit(to_utc(timestamp)).cast(pl.Datetime("us", "UTC")).alias("timestamp"),
            pl.col("field"),
            pl.col("value").cast(pl.Utf8),
            pl.col("dtype").cast(pl.Utf8),
            pl.lit(snap_id).alias("snapshot_id"),
        ).cast(change_event_schema())

    def ignored_columns(self) -> list[str]:
        """Columns this store leaves out of change detection (from the manifest).

        Their values date from the row's insert or its last change in a tracked
        column; a change to an ignored column alone is never recorded.
        """
        return list((self.read_manifest().get("identity") or {}).get("ignore_columns") or [])

    # --- capture (T015) ----------------------------------------------------- #
    def capture(
        self,
        df: pl.DataFrame,
        key_column: Optional[str] = None,
        captured_at: Optional[datetime] = None,
        *,
        key_columns: Optional[list[str]] = None,
        duplicates: str = "reject",
        ignore_columns: Optional[list[str]] = None,
        recipe_change: bool = False,
        key_name: str = DEFAULT_KEY_NAME,
        hash_columns: Optional[list[str]] = None,
        legacy_key_format: bool = False,
    ) -> dict:
        """Diff ``df`` against current state and append one immutable events file (T015).

        Idempotent: re-capturing an already-recorded snapshot (same content-derived
        ``snapshot_id``) is a no-op, as is a capture with no detected changes. On a
        real change, exactly one new ``events/*.parquet`` is appended and the
        manifest committed atomically (FR-002, FR-004).

        Row identity (feature 004). ``key_column`` is one key column; ``key_columns``
        is a list. More than one column composes a null-safe, collision-free Utf8
        key stored as ``key_name``; the source columns stay as tracked columns.
        ``duplicates="reject"`` (default) refuses a repeated key.
        ``duplicates="occurrence"`` identifies the rows of a repeated key by key plus
        content hash plus a count of identical rows, independent of row order.
        The hash covers ``hash_columns``, frozen in the manifest at the first
        occurrence capture (default: every column except ``ignore_columns``);
        columns added later are tracked as cells but do not enter the hash.
        ``ignore_columns`` are left out of change detection; their values are
        written when a row is inserted and refreshed whenever the row changes in a
        tracked column. The recipe is recorded in the manifest; a later capture
        with another recipe is refused unless ``recipe_change=True``.
        ``legacy_key_format=True`` composes keys in the pre-004 ``a|b`` form, to
        keep appending to a store written by an older CLI.
        """
        if key_columns is not None and key_column is not None and list(key_columns) != [key_column]:
            raise ValueError("pass key_column or key_columns, not both with different values")
        keys = list(key_columns) if key_columns is not None else (
            [key_column] if key_column is not None else []
        )
        if not keys:
            raise ValueError("key_column or key_columns is required")
        if duplicates not in DUPLICATES_MODES:
            raise ValueError(f"duplicates must be one of {DUPLICATES_MODES}, got {duplicates!r}")
        ignore = tuple(ignore_columns or ())
        for c in keys:
            if c not in df.columns:
                raise ValueError(f"key column {c!r} not in frame columns {df.columns}")
        for c in ignore:
            if c not in df.columns:
                raise ValueError(f"ignore column {c!r} not in frame columns {df.columns}")
            if c in keys:
                raise ValueError(f"ignore column {c!r} is also a key column")

        composed = len(keys) > 1 or duplicates == "occurrence"
        if legacy_key_format and not composed:
            raise ValueError("legacy_key_format applies only to composed keys")
        if composed:
            if key_name in df.columns:
                raise ValueError(f"key_name {key_name!r} collides with a frame column")
            key_column = key_name
        else:
            key_column = keys[0]
            # A null key value is committed to parquet but is never reconstructable:
            # entity_id is cast to "null" on write and the reader filters by the string
            # key, so the row is silently lost. Reject it up front (each entity needs a
            # non-null key). A composed key is never null: NULL parts encode as "~".
            if df.height and df[key_column].null_count() > 0:
                raise ValueError(
                    f"key_column {key_column!r} has null value(s) — a null key cannot be "
                    f"reconstructed; every entity must have a non-null key"
                )

        captured_at = to_utc(captured_at or datetime.now(timezone.utc))
        manifest = self.read_manifest()
        prior_ident = manifest.get("identity") or {}

        hashed = None
        if duplicates == "occurrence":
            if hash_columns is not None:
                hashed = sorted(hash_columns)
                bad = [c for c in hashed if c not in df.columns or c in ignore]
                if bad:
                    raise ValueError(f"hash_columns {bad} are missing or also ignored")
            elif prior_ident.get("duplicates") == "occurrence" and prior_ident.get("hash_columns"):
                hashed = list(prior_ident["hash_columns"])
                missing = [c for c in hashed if c not in df.columns]
                if missing:
                    raise ValueError(
                        f"hashed column(s) {missing} are missing from the frame; the identity "
                        f"of repeated-key rows depends on them. Pass hash_columns with "
                        f"recipe_change=True to change the list."
                    )
            else:
                hashed = sorted(c for c in df.columns if c not in ignore)

        kfv = (1 if legacy_key_format else KEY_FORMAT_VERSION) if composed else None
        recipe = identity_recipe(keys, key_column, duplicates, ignore, hashed, kfv)
        stored = _stored_recipe(manifest)
        adopt = False
        legacy_store = (
            not prior_ident
            and bool(manifest.get("events"))
            and composed
            and manifest.get("key_column") == key_column
        )
        if legacy_store and duplicates == "reject":
            if legacy_key_format:
                stored = None
                adopt = True
            elif not recipe_change:
                raise ValueError(
                    f"store was written with the legacy composite key format (a|b) under "
                    f"{key_column!r}; capturing now would re-key every entity. Pass "
                    f"legacy_key_format=True to keep appending in that format, or "
                    f"recipe_change=True to re-key."
                )
        recipe_differs = stored is not None and stored != recipe
        if recipe_differs and not recipe_change:
            raise ValueError(
                f"identity recipe differs from the store's: stored {stored}, got {recipe}. "
                f"Pass recipe_change=True to record a recipe change."
            )
        identity = None
        if not _is_default_recipe(recipe) or prior_ident:
            identity = dict(recipe)
            changes = list(prior_ident.get("changes") or [])
            if recipe_differs:
                changes.append(
                    {"at": captured_at.isoformat(), "from": stored, "to": recipe}
                )
            if changes:
                identity["changes"] = changes

        if composed:
            if duplicates == "occurrence":
                df = occurrence_key(df, keys, key_column, hashed, legacy=legacy_key_format)
            else:
                df = compose_key(df, keys, key_column, legacy=legacy_key_format)
            df = df.select([key_column, *[c for c in df.columns if c != key_column]])

        # A snapshot is a keyed wide table: each entity must appear at most once.
        # Duplicate keys silently emit conflicting events for the same cell at the
        # same timestamp, and the reconstructed value would depend on row order.
        if df.height and df[key_column].is_duplicated().any():
            dupes = df[key_column].filter(df[key_column].is_duplicated()).unique().to_list()
            label = keys[0] if len(keys) == 1 else keys
            raise ValueError(
                f"key_column {label!r} has duplicate values {sorted(dupes)[:10]} "
                f"({len(dupes)} distinct) — each entity must appear at most once per snapshot"
            )

        snap = snapshot_id(df, key_column)

        # Detect a column-set change vs the store's known (union) schema. snapshot_id
        # hashes row VALUES only (column NAMES are excluded so a pure reorder stays
        # idempotent), which means a column RENAME with identical values produces the
        # SAME id. When the column set drifts we must NOT take the idempotency
        # shortcut below, or the rename/drop is silently dropped.
        prior_schema = manifest.get("schema") or {}
        same_key = manifest.get("key_column") == key_column
        prior_cols = {c for c in prior_schema if c != key_column}
        new_cols = {c for c in df.columns if c != key_column}
        schema_changed = bool(manifest["events"]) and same_key and prior_cols != new_cols

        # Idempotency is decided by the DIFF against the CURRENT state (the
        # `events.is_empty()` no-op below), NOT by matching a snapshot_id anywhere
        # in history. A content hash matching an OLD capture does NOT mean this
        # capture is a no-op: e.g. an empty snapshot always hashes the same, so
        # "delete everything" after an intervening insert must still emit deletes.
        # (Audit F2: the prior anti-join silently dropped the 2nd such capture.)
        prev = self._materialize_current(df.schema, key_column)
        resurrect = frozenset(self._deleted_ids)
        events = self._diff(
            prev,
            df,
            key_column,
            timestamp=captured_at,
            snap_id=snap,
            ignore=ignore,
            resurrect_ids=resurrect,
        )

        # A column present in history (union schema) but absent from this snapshot is
        # being dropped. Without a field-level tombstone its last value would persist
        # as a ghost in every as-of view AT/AFTER this capture (the A1 union schema
        # keeps the column resolvable in PAST views; this stops it leaking forward).
        if same_key:
            tombstones = self._dropped_field_events(
                df, key_column, prior_schema, captured_at, snap
            )
            if not tombstones.is_empty():
                events = (
                    tombstones
                    if events.is_empty()
                    else pl.concat([events, tombstones], how="vertical")
                )

        if events.is_empty():
            if recipe_differs or adopt:
                manifest["identity"] = identity
                self.write_manifest(manifest)
            return {"events_added": 0, "snapshot_id": snap, "noop": True}

        entry = self._append_events(
            events,
            snap,
            key_column,
            self._schema_tags(df, key_column),
            stamp=captured_at,
            identity=identity,
        )
        return {
            "events_added": events.height,
            "snapshot_id": snap,
            "file": entry["file"],
            "noop": False,
        }

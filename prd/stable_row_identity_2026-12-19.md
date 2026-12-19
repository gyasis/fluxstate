---
tags: [repo:fluxstate]
---

# FluxState — Stable row identity: composite keys, non-unique keys, ignored columns

**Ephemeral PRD** — delete when: feature 004 is merged to fluxstate `master` and the full test suite passes.

- **Status:** DRAFT (design from a 2026-12-19 working session; ready for `/speckit-specify`)
- **Created:** 2026-12-19
- **Trigger:** a real use case tracks large upstream tables (100M+ rows) that have no row id. Their natural keys are
  composite (2 to 5 columns) and not quite unique (0.001% to 1% duplicate rows). Each weekly reload rewrites the rows
  with new values in a few load-time columns (load timestamps, batch numbers) and leaves every other value identical.
  FluxState today rejects duplicate keys (audit fix A2), takes one key column in `capture()`, and composes keys only
  in the CLI.
- **Related:** `specs/001-changelog-first-pivot`, `specs/003-pluggable-storage-backends`, `TESTS/test_audit_regressions.py`
  (A2), `flux_cli.py` `_compose_key`.

**Branch:** feat/004-stable-row-identity
**Repo:** fluxstate
**Branch_at_creation:** master

---

## 1. Goals

1. **Composite keys in the library.** `capture(df, key_columns=[...])` (one column still works as `key_column`).
   The composed key is null-safe and collision-free: NULL is distinct from the empty string, and a separator
   inside a value cannot make two different keys equal (escape it, or encode each part with its length).
   The CLI's `_compose_key` uses the same function. Today `(NULL, '')` and `('', '')` compose to the same key, and
   `('a|b', 'c')` collides with `('a', 'b|c')`.
2. **Non-unique keys, opt in.** `duplicates="reject"` (default, A2 unchanged) or `duplicates="occurrence"`. With
   occurrence, each duplicate row's identity is `key` + its rank among the rows of that key ordered by a content hash
   of the tracked columns. The identity does not depend on the source row order, so the same rows keep the same ids
   between runs. Identical duplicates are interchangeable; a change in their count shows as an insert or a
   `__deleted__` of the highest rank.
3. **Ignored columns, opt in.** `ignore_columns=[...]`: these columns are left out of change detection and of the
   content hash. They are stored as-is when a row is inserted or changes for another reason. This is a declared
   exception to the "faithful recorder" principle and must be written in the store manifest, so a reader knows which
   columns are not tracked.
4. **The manifest records the identity recipe**: key columns, duplicates mode, ignored columns, hash version. A
   capture whose recipe differs from the manifest is refused unless the caller passes `recipe_change=True`, which
   records a recipe-change event.

## 2. Trade-offs to document

- Occurrence identity is multiset-correct, not row-lineage-correct. When one of several duplicates changes content,
  its rank can move; FluxState then records a delete and an insert, not an update. Say so in the docs.
- The content hash must be stable across runs: canonical column order, canonical text form per dtype (the same text
  form FluxState already stores), the hash function and its version written in the manifest.

## 3. Tests (all new, plus the existing suite green)

- Composite key: NULL vs empty string, separator inside values, mixed dtypes, a round trip through reconstruct.
- Occurrence: the same multiset in shuffled order → `noop`; a duplicate added → one insert; a duplicate removed →
  one delete; one duplicate's value changed → a delete + an insert; reconstruct as of each capture equals the input as
  a multiset.
- Ignored columns: only ignored columns change → `noop`; an ignored column and a tracked column change → one change
  event for the tracked column; the manifest lists the ignored columns.
- Recipe guard: a different key list or mode is refused; `recipe_change=True` records it.
- A2: the default still rejects duplicates.
- Scale smoke test: 1M rows with 1% duplicates, two captures, within the memory of a small box (Polars lazy where
  possible).

## 4. Out of scope

- Databricks-side capture at 100M+ rows (the Delta sidecar validation is a separate feature).
- Any change to the viewer beyond reading the new manifest fields.

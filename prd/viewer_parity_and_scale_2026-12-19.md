---
tags: [repo:fluxstate]
---

# FluxState — Viewer parity with feature 004, one canonical JS reconstruct, large-store compare

**Ephemeral PRD** — delete when: feature 005 is merged to fluxstate `master`, the viewer parity gate passes on the
004 ground truth, and the Pharos copy is synced and checked.

- **Status:** DRAFT (2026-12-19; ready to build)
- **Created:** 2026-12-19
- **Trigger:** feature 004 (stable row identity, PR #17) changed Python reconstruct semantics: the identity recipe in
  the manifest, ignored columns, the old-key back-fill before a recipe change (F-E) and explicit NULL cells on
  resurrection (F-G). The JS port `viewer/src/lib/reconstruct.ts` was out of 004's scope, so the viewer and Python
  can now disagree. The same 826-line file is copied by hand into Pharos (`src/data/flux-reconstruct.ts`, a private
  repo), where the A/B compare view loads every event into memory and caps at 100k entities.
- **Related:** `prd/stable_row_identity_2026-12-19.md`, `viewer/tests/reconstruct.parity.test.ts` (the parity gate),
  `TESTS/test_parity_export.py` (the Python ground-truth exporter), `viewer/src/lib/duckdb.ts` (the large-store path,
  thresholds 50k entities / 200k events).

**Branch:** feat/005-viewer-parity-and-scale
**Repo:** fluxstate (Pharos changes on a separate Pharos branch in a git worktree)
**Branch_at_creation:** master (f399661)

---

## 1. Goals

1. **Ground truth covers 004.** Extend `TESTS/test_parity_export.py` with stores that exercise composite keys,
   occurrence ids, ignored columns, a recipe change with the F-E back-fill, and an F-G resurrection with NULLs.
   Regenerate `viewer/tests/fixtures/parity-ground-truth.json`. The parity gate must fail on the current JS before the
   port is updated (prove it), then pass.
2. **Port 004 to `reconstruct.ts`.** Read `manifest.identity` (absent = default recipe), the F-E back-fill in
   `buildMirrorView`, NULL cell events on resurrection, and expose `ignoredColumns(manifest)` so a view can mark them
   untracked. No loosening of the parity normalisation rule.
3. **One canonical file.** `viewer/src/lib/reconstruct.ts` is the source. Add a content hash of it to the repo
   (`viewer/src/lib/reconstruct.sha256`) and a tiny check script any consumer can run to prove its copy matches.
4. **Viewer shows identity.** The static view and inspector label ignored columns as not tracked, and show an
   entity's identity mode (`#0` vs occurrence id) in the row inspector. No other UI change.
5. **Large-store as-of in SQL.** Add an `asOfSql` path for the DuckDB-WASM tier (one query per as-of, a window over
   the events that picks the newest event per entity and field at or before T, and drops deleted entities). It must
   match `buildMirrorView` row for row on the parity fixtures. This is the path Pharos uses for compare above its
   in-memory cap.

## 2. Pharos (private repo; separate branch, never the owner's working tree)

- Work in a git worktree of `~/dev/pharos` on branch `feat/flux-005-sync`. The main checkout has uncommitted changes
  and may run a dev server; never switch branches or stash there.
- Replace `src/data/flux-reconstruct.ts` with the canonical file; add `scripts/sync_flux_reconstruct.sh` (copy from a
  FluxState checkout and verify the hash) and a unit test that fails when the hash differs.
- Compare view: above the in-memory cap, use the SQL as-of path for Before and After and compute ADD/CHG/DROP
  counts in SQL, instead of refusing or truncating.
- `npm test` (vitest) green; no Playwright run required.

## 3. Tests

- FluxState: `uv run pytest -q TESTS` green (149 today), and `npm test` in `viewer/` green, including the parity gate
  on the new ground truth and the SQL-vs-JS as-of check.
- Pharos: unit tests green, including the hash check and an SQL-compare test on a fixture above a lowered cap.

## 4. Out of scope

- Any change to how data is captured; FluxState core Python except the parity exporter.
- Connecting FluxState to any production pipeline.

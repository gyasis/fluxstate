# File: flux_cli.py
"""``flux`` — a thin, stdlib-``argparse`` command surface over the FluxState
change-log library.

Every subcommand is a wrapper over the shipped library (``changelog.py`` /
``reconstruct.py`` / ``fluxstate.py``) — output MUST equal the library
function (FR-015). Text by default; ``--json`` for machine output.

Registered as a console entry point: ``flux = flux_cli:main``.
Full arg/output contract: ``specs/002-fluxstate-temporal-viewer/contracts/cli.md``.

**Wave 3 (T008): READ subcommands implemented** — ``travel`` / ``timeline`` /
``row-state`` / ``view`` / ``info`` are thin wrappers over ``reconstruct.*`` and
``FluxState.save_mirror_table`` whose output equals the library (FR-015). Text by
default; ``--json`` for machine output (datetimes → ISO-8601 UTC). ``capture`` /
``gen-fixture`` / ``serve`` remain stubs (Wave 4 / US7).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from changelog import ChangeLogStore, compose_key, to_utc
import reconstruct
from fluxstate import FluxState


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _jsonify(v: Any) -> Any:
    """JSON-safe a reconstructed value without lying about its type.

    Datetimes → ISO-8601 UTC strings; dict/list recurse; scalars pass through.
    Mirrors ``TESTS/test_parity_export.py:_jsonify`` so CLI ``--json`` output
    matches the library's typed values.
    """
    if isinstance(v, datetime):
        return to_utc(v).isoformat()
    if isinstance(v, dict):
        return {k: _jsonify(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonify(x) for x in v]
    return v


def _emit_json(obj: Any) -> None:
    """Write a JSON document to stdout (ISO-8601 datetimes, typed scalars)."""
    print(json.dumps(_jsonify(obj), indent=2))


def _records(df: pl.DataFrame) -> list[dict]:
    """A DataFrame as a list of JSON-safe ``{column: value}`` records."""
    return [_jsonify(r) for r in df.iter_rows(named=True)]


# --------------------------------------------------------------------------- #
# Subcommand handlers
# --------------------------------------------------------------------------- #


def _open_store(path: str) -> Optional[ChangeLogStore]:
    """Open a store for READING, or print a clean error and return None.

    A read command on a non-existent path must fail (stderr + non-zero exit),
    NOT silently return an empty result — that conflates "store not found" with
    "empty / before history" (cli.md: errors → stderr, non-zero exit on failure;
    the exit-0 empty case is reserved for an EXISTING store queried before its
    history).
    """
    if not Path(path).exists():
        print(f"flux: store not found: {path}", file=sys.stderr)
        return None
    return ChangeLogStore(path)


def _check_iso(value: Optional[str], flag: str, *, allow_now: bool) -> Optional[str]:
    """Return a clean error string if ``value`` is not a valid timestamp, else None.

    Guards the CLI boundary so an invalid ``--at`` / ``--as-of`` produces a clean
    message + non-zero exit instead of a raw Python ``ValueError`` traceback.
    """
    if value is None:
        return None
    if allow_now and value.strip().lower() == "now":
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        return f"flux: invalid {flag} timestamp {value!r}: {exc}"
    return None


def _load_frame(path: str) -> pl.DataFrame:
    """Load a capture input into a Polars DataFrame (``.parquet`` or ``.csv``)."""
    lower = path.lower()
    if lower.endswith(".parquet"):
        return pl.read_parquet(path)
    if lower.endswith(".csv"):
        return pl.read_csv(path)
    raise ValueError(f"unsupported input {path!r}: expected a .parquet or .csv file")


def cmd_capture(args: argparse.Namespace) -> int:
    """``flux capture <store> <input> --key <col> [--at <ISO>]`` → ``ChangeLogStore.capture``.

    Thin wrapper: load the snapshot, hand it to the shipped library (which owns the
    append-only + idempotent guarantees), and print the result dict
    (``events_added/snapshot_id/file/noop``). ``--json`` for machine output (CLI-1).
    """
    err = _check_iso(args.at, "--at", allow_now=False)
    if err:
        print(err, file=sys.stderr)
        return 2
    # Clean message + exit 2 (not a raw traceback) for the common input errors:
    # a missing/unsupported input file, or a bad --key (missing/duplicate/null).
    try:
        df = _load_frame(args.input)
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"flux: {exc}", file=sys.stderr)
        return 2
    captured_at = datetime.fromisoformat(args.at) if args.at else None
    store = ChangeLogStore(args.store)
    try:
        result = store.capture(df, key_column=args.key, captured_at=captured_at)
    except ValueError as exc:
        print(f"flux: {exc}", file=sys.stderr)
        return 2
    if args.json:
        _emit_json(result)
    else:
        for k in ("noop", "events_added", "snapshot_id", "file"):
            if k in result:
                print(f"{k}={result[k]}")
    return 0


def _compose_key(df: pl.DataFrame, keys: Sequence[str], dest: str) -> pl.DataFrame:
    """One key column from one-or-more columns. Several keys use the library's null-safe,
    collision-free composition (``changelog.compose_key``). A single key that already equals
    ``dest`` is left as-is; a single key under another name is copied as plain text."""
    if len(keys) == 1:
        if keys[0] == dest:
            return df
        return df.with_columns(pl.col(keys[0]).cast(pl.Utf8).alias(dest))
    return compose_key(df, keys, dest)


def _diff_counts(before: pl.DataFrame, after: pl.DataFrame, key: str) -> dict:
    """A/B set-diff on ``key`` + cell change on the shared non-key columns (added/dropped/changed)."""
    cmp_cols = [c for c in before.columns if c != key and c in after.columns]
    bm = {r[key]: r for r in before.iter_rows(named=True)}
    am = {r[key]: r for r in after.iter_rows(named=True)}
    bk, ak = set(bm), set(am)
    matched = bk & ak
    changed = sum(1 for k in matched if any(bm[k].get(c) != am[k].get(c) for c in cmp_cols))
    return {"before": len(bk), "after": len(ak), "added": len(ak - bk),
            "dropped": len(bk - ak), "changed": changed, "unchanged": len(matched) - changed}


def cmd_compare(args: argparse.Namespace) -> int:
    """``flux compare <store> <before> <after> --key <col...>`` → a 2-capture A/B ``.flux`` store.

    Captures ``before`` then ``after`` as the two snapshots a 2-capture store needs for the Pharos
    compare view (Before·Δ·After). ``--key`` is one or more columns; >1 ⇒ a null-safe composite key
    (``--key-name``, default ``row_key``). Errors clearly if the key is not unique (add more --key cols).
    Prints the diff summary (+added/−dropped/~changed). Point a Pharos flux source at the store to view.
    """
    for a in (args.at_before, args.at_after):
        err = _check_iso(a, "--at-before/--at-after", allow_now=False)
        if err:
            print(err, file=sys.stderr)
            return 2
    try:
        before = _load_frame(args.before)
        after = _load_frame(args.after)
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(f"flux: {exc}", file=sys.stderr)
        return 2
    keys: list[str] = list(args.key)
    missing = [k for k in keys if k not in before.columns or k not in after.columns]
    if missing:
        print(f"flux: --key column(s) not in both inputs: {missing}", file=sys.stderr)
        return 2
    dest = args.key_name or (keys[0] if len(keys) == 1 else "row_key")
    before_src, after_src = before, after
    before = _compose_key(before, keys, dest)
    after = _compose_key(after, keys, dest)
    for label, df in (("before", before), ("after", after)):
        if df.height and df[dest].is_duplicated().any():
            n = int(df[dest].is_duplicated().sum())
            print(f"flux: key {dest!r} is not unique in {label} ({n} duplicate rows) — add more --key columns",
                  file=sys.stderr)
            return 2
    at_b = datetime.fromisoformat(args.at_before) if args.at_before else datetime(1970, 1, 1, tzinfo=timezone.utc)
    at_a = datetime.fromisoformat(args.at_after) if args.at_after else datetime(1970, 1, 2, tzinfo=timezone.utc)
    store = ChangeLogStore(args.store)
    try:
        if len(keys) > 1:
            kw = dict(
                key_columns=keys,
                key_name=dest,
                legacy_key_format=bool(getattr(args, "legacy_key_format", False)),
            )
            r1 = store.capture(before_src, captured_at=at_b, **kw)
            r2 = store.capture(after_src, captured_at=at_a, **kw)
        else:
            r1 = store.capture(before, key_column=dest, captured_at=at_b)
            r2 = store.capture(after, key_column=dest, captured_at=at_a)
    except ValueError as exc:
        print(f"flux: {exc}", file=sys.stderr)
        return 2
    counts = _diff_counts(before, after, dest)
    out = {
        "store": str(Path(args.store).resolve()), "key": dest, "captures": 2,
        "before_events": r1.get("events_added"), "after_events": r2.get("events_added"), **counts,
    }
    if args.json:
        _emit_json(out)
    else:
        print(f"store: {out['store']}")
        print(f"key:   {dest}   captures: 2 (before → after)")
        print(f"+ added:    {counts['added']}")
        print(f"- dropped:  {counts['dropped']}")
        print(f"~ changed:  {counts['changed']}")
        print(f"= unchanged:{counts['unchanged']}")
        print(f"\nView it: point a Pharos `.viz.pkl` flux source at {out['store']} (2 captures ⇒ compare view).")
    return 0


def cmd_travel(args: argparse.Namespace) -> int:
    """``flux travel <store> --as-of <ISO|now>`` → ``build_mirror_view(store, T)``.

    Prints a text table by default; ``--json`` → typed records. A T before any
    history yields an empty result (NOT an error) and exit 0 (CLI-2).
    """
    err = _check_iso(args.as_of, "--as-of", allow_now=True)
    if err:
        print(err, file=sys.stderr)
        return 2
    store = _open_store(args.store)
    if store is None:
        return 1
    view = reconstruct.build_mirror_view(store, T=args.as_of)
    if args.json:
        _emit_json(_records(view))
    else:
        print(view)
    return 0


def cmd_timeline(args: argparse.Namespace) -> int:
    """``flux timeline <store> <entity_id> [--field <col>]`` → ``reconstruct.get_timeline``.

    Output equals the library return ``[{date, value[, field]}]`` (CLI-3); values
    typed. ``--json`` emits ISO-8601 dates.
    """
    store = _open_store(args.store)
    if store is None:
        return 1
    timeline = reconstruct.get_timeline(store, args.entity_id, field=args.field)
    if args.json:
        _emit_json(timeline)
    else:
        for entry in timeline:
            row = {k: _jsonify(v) for k, v in entry.items()}
            print("  ".join(f"{k}={row[k]}" for k in row))
    return 0


def cmd_row_state(args: argparse.Namespace) -> int:
    """``flux row-state <store> <entity_id> [--as-of <ISO|now>]`` → ``reconstruct.row_state``.

    Output equals the library return ``{state, resurrected}`` (CLI-3).
    """
    err = _check_iso(args.as_of, "--as-of", allow_now=True)
    if err:
        print(err, file=sys.stderr)
        return 2
    store = _open_store(args.store)
    if store is None:
        return 1
    state = reconstruct.row_state(store, args.entity_id, T=args.as_of)
    if args.json:
        _emit_json(state)
    else:
        print(f"state={state['state']}  resurrected={state['resurrected']}")
    return 0


def _is_now(as_of: str) -> bool:
    return as_of is None or as_of.strip().lower() == "now"


def cmd_view(args: argparse.Namespace) -> int:
    """``flux view <store> [--as-of] [--format] [--out]`` → ``build_mirror_view`` (+ save).

    For ``polars``/``arrow`` (no ``--out``): print/emit the materialized view. For
    ``parquet``/``csv`` (require ``--out``): when ``--as-of`` is "now" the write is
    delegated to ``FluxState.save_mirror_table`` (the library writer); for a
    specific as-of the same ``build_mirror_view`` frame is written directly so file
    output equals the library at that point in time.
    """
    err = _check_iso(args.as_of, "--as-of", allow_now=True)
    if err:
        print(err, file=sys.stderr)
        return 2
    store = _open_store(args.store)
    if store is None:
        return 1
    view = reconstruct.build_mirror_view(store, T=args.as_of)

    if args.format in ("parquet", "csv"):
        if not args.out:
            print(f"--format {args.format} requires --out <path>", file=sys.stderr)
            return 2
        if _is_now(args.as_of):
            fs = FluxState.__new__(FluxState)  # thin: reuse the library writer only
            fs.store = store
            kwargs = (
                {"output_path_parquet": args.out}
                if args.format == "parquet"
                else {"csv_path": args.out}
            )
            out_path = fs.save_mirror_table(output_format=args.format, **kwargs)
        else:
            if args.format == "parquet":
                view.write_parquet(args.out)
            else:
                view.write_csv(args.out)
            out_path = args.out
        if args.json:
            _emit_json({"format": args.format, "out": str(out_path)})
        else:
            print(out_path)
        return 0

    # polars / arrow → materialize to stdout
    if args.json:
        _emit_json(_records(view))
    else:
        print(view)
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    """``flux info <store>`` → manifest summary (schema, key, #events, ts range, snaps)."""
    store = _open_store(args.store)
    if store is None:
        return 1
    manifest = store.read_manifest()
    events = manifest.get("events", [])

    ts_min = min((e["ts_min"] for e in events), default=None)
    ts_max = max((e["ts_max"] for e in events), default=None)
    snap_points = sorted({e["snapshot_id"] for e in events})

    summary = {
        "store": manifest.get("store_name") or store.path.stem,
        "key_column": manifest.get("key_column") or None,
        "schema": manifest.get("schema", {}),
        "events_files": len(events),
        "ts_min": ts_min,
        "ts_max": ts_max,
        "snapshot_count": len(snap_points),
    }

    if args.json:
        _emit_json(summary)
    else:
        print(f"store:          {summary['store']}")
        print(f"key_column:     {summary['key_column']}")
        print(f"schema:         {summary['schema']}")
        print(f"events files:   {summary['events_files']}")
        print(f"ts range:       {ts_min} .. {ts_max}")
        print(f"snapshot count: {summary['snapshot_count']}")
    return 0


def cmd_gen_fixture(args: argparse.Namespace) -> int:
    """``flux gen-fixture <store> [--rows --cols --steps --seed]`` → ``demo_fixture.generate``.

    Thin wrapper that WIRES the call to the seeded generator and prints its summary.
    The generator itself lands in US7 (T012-T014); until then it raises
    ``NotImplementedError`` — which is expected here.
    """
    from scripts import demo_fixture

    summary = demo_fixture.generate(
        args.store,
        rows=args.rows,
        cols=args.cols,
        steps=args.steps,
        seed=args.seed,
        violations=args.violations,
    )
    if args.json:
        _emit_json(summary)
    else:
        print(summary)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """``flux serve <store> [--port --no-open]`` → launch the viewer (Vite) over the store.

    Starts ``npm run dev`` in ``viewer/`` bound to the given store. The store
    location is passed to the app via the ``VITE_FLUX_STORE`` env var and as a Vite
    ``--`` passthrough arg; the dev URL is printed. NOTE: the viewer actually
    *consumes* the store in US2 (T018) — for now ``serve`` only starts Vite bound to
    the store path and prints the URL. Imported lazily + guarded so that importing
    this module (or ``--help``) never starts a server (does not block the test suite).
    """
    import os
    import subprocess
    from pathlib import Path

    store_path = str(Path(args.store).resolve())
    viewer_dir = Path(__file__).resolve().parent / "viewer"
    url = f"http://localhost:{args.port}/"

    env = {**os.environ, "VITE_FLUX_STORE": store_path}
    cmd = [
        "npm", "run", "dev", "--",
        "--port", str(args.port),
        "--strictPort",
    ]
    if not args.no_open:
        cmd.append("--open")

    print(f"flux serve: launching viewer over {store_path}")
    print(f"flux serve: {url}")
    # NOTE: viewer consumes the store in US2 (T018); today this only boots Vite.
    proc = subprocess.Popen(cmd, cwd=str(viewer_dir), env=env)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
    return proc.returncode or 0


# --------------------------------------------------------------------------- #
# Parser construction
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flux",
        description="FluxState change-log CLI — capture, time-travel, and serve a .flux store.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    # capture
    p = sub.add_parser("capture", help="capture a snapshot into a .flux store")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument(
        "input", metavar="<input.parquet|csv>", help="snapshot to capture"
    )
    p.add_argument("--key", required=True, metavar="<col>", help="key column")
    p.add_argument("--at", metavar="<ISO>", help="captured-at timestamp (ISO 8601)")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_capture)

    # compare
    p = sub.add_parser(
        "compare",
        help="build a 2-capture A/B store (before, after) for the Pharos compare view",
    )
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store (created/extended)")
    p.add_argument("before", metavar="<before.parquet|csv>", help="the OLD / A snapshot")
    p.add_argument("after", metavar="<after.parquet|csv>", help="the NEW / B snapshot")
    p.add_argument(
        "--key", required=True, action="extend", nargs="+", metavar="<col>",
        help="key column(s); >1 ⇒ a null-safe composite key",
    )
    p.add_argument(
        "--key-name", metavar="<col>",
        help="name for the synthesized composite key column (default: row_key)",
    )
    p.add_argument(
        "--legacy-key-format", action="store_true",
        help="compose multi-column keys in the pre-004 a|b form, to append to an older store",
    )
    p.add_argument("--at-before", metavar="<ISO>", help="captured-at for the before snapshot (ISO 8601)")
    p.add_argument("--at-after", metavar="<ISO>", help="captured-at for the after snapshot (ISO 8601)")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_compare)

    # travel
    p = sub.add_parser("travel", help="reconstruct the table as-of a point in time")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument(
        "--as-of", required=True, metavar="<ISO|now>", help="point in time"
    )
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_travel)

    # timeline
    p = sub.add_parser("timeline", help="per-cell history of an entity")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("entity_id", metavar="<entity_id>", help="entity id")
    p.add_argument("--field", metavar="<col>", help="restrict to one field")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_timeline)

    # row-state
    p = sub.add_parser("row-state", help="lifecycle state of an entity at a time")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("entity_id", metavar="<entity_id>", help="entity id")
    p.add_argument("--as-of", metavar="<ISO|now>", default="now", help="point in time")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_row_state)

    # view
    p = sub.add_parser("view", help="materialize the as-of mirror view")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("--as-of", metavar="<ISO|now>", default="now", help="point in time")
    p.add_argument(
        "--format",
        choices=["polars", "arrow", "parquet", "csv"],
        default="polars",
        help="output format",
    )
    p.add_argument("--out", metavar="<path>", help="write to path instead of stdout")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_view)

    # info
    p = sub.add_parser("info", help="store summary (schema, key, events, ts range)")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_info)

    # gen-fixture
    p = sub.add_parser("gen-fixture", help="generate the seeded demo+stress fixture store")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("--rows", type=int, default=1000, help="number of rows")
    p.add_argument("--cols", type=int, default=20, help="number of columns")
    p.add_argument("--steps", type=int, default=40, help="number of capture steps")
    p.add_argument("--seed", type=int, default=42, help="random seed")
    p.add_argument(
        "--violations",
        type=int,
        default=0,
        help="seed N deliberate immutable-column violations (default 0)",
    )
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.set_defaults(func=cmd_gen_fixture)

    # serve
    p = sub.add_parser("serve", help="launch the viewer over the store")
    p.add_argument("store", metavar="<store.flux>", help="path to the .flux store")
    p.add_argument("--port", type=int, default=5173, help="port to serve on")
    p.add_argument("--no-open", action="store_true", help="do not open a browser")
    p.set_defaults(func=cmd_serve)

    return parser


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

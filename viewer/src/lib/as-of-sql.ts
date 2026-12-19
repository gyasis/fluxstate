// File: viewer/src/lib/as-of-sql.ts
//
// SQL as-of path for the DuckDB-WASM tier (feature 005). One query per as-of
// instant, so a large store never has to load every event into JS memory.
//
// `asOfSql` returns a SELECT over an events relation that yields one row per live
// entity: `entity_id` plus one VARCHAR column per tracked field holding the RAW
// stored text of the newest event at or before T (NULL for a genuine null or a
// field never set). Entities whose newest event is a `__deleted__` marker are
// dropped. Decode the text with `decodeValue` (reconstruct.ts) — the same codec
// the in-memory path uses — so both paths agree row for row. Rows are ordered
// by the key the way `buildMirrorView` orders them.
//
// `compareSql` counts ADD / CHG / DROP between two such queries, in SQL.
//
// This file is pure string building (no DuckDB import); tests run it in
// DuckDB-WASM under Node.

import type { IdentityManifest } from "./reconstruct.ts";

const DELETED_FIELD = "__deleted__";

export interface AsOfSqlSpec {
  /** Relation holding the raw events: columns entity_id, timestamp, field, value. */
  events: string;
  /** Manifest `{column -> dtype tag}`. */
  schema: Record<string, string>;
  keyColumn: string;
  /** Upper bound (inclusive); omitted / "now" means no bound. */
  T?: Date | "now";
  /** Manifest `identity`, for the F-E back-fill of an old key column. */
  identity?: IdentityManifest | null;
}

const q = (id: string): string => `"${id.replace(/"/g, '""')}"`;
const lit = (s: string): string => `'${s.replace(/'/g, "''")}'`;

/** The old single key column to rebuild from the entity id for a view at T (F-E), or null. */
function priorKeyColumn(spec: AsOfSqlSpec): string | null {
  const T = spec.T;
  if (T === undefined || T === "now") return null;
  const tMs = T.getTime();
  const later = (spec.identity?.changes ?? []).filter((c) => Date.parse(c.at) > tMs);
  if (later.length === 0) return null;
  let first = later[0];
  for (const c of later) if (Date.parse(c.at) < Date.parse(first.at)) first = c;
  const old = first.from ?? {};
  const cols = old.key_columns ?? [];
  if (cols.length !== 1 || old.duplicates !== "reject") return null;
  const k = cols[0];
  if (k === spec.keyColumn || !(k in spec.schema)) return null;
  return k;
}

function orderExpr(tag: string): string {
  const t = (tag ?? "").trim().toLowerCase();
  if (t.startsWith("int")) return "TRY_CAST(entity_id AS HUGEINT)";
  if (t.startsWith("float")) return "TRY_CAST(entity_id AS DOUBLE)";
  return "entity_id";
}

/** Columns of the as-of relation: entity_id then each tracked (non-key) field in schema order. */
export function asOfFields(schema: Record<string, string>, keyColumn: string): string[] {
  return Object.keys(schema).filter((c) => c !== keyColumn);
}

export function asOfSql(spec: AsOfSqlSpec): string {
  const fields = asOfFields(spec.schema, spec.keyColumn);
  const bound =
    spec.T === undefined || spec.T === "now"
      ? ""
      : `WHERE timestamp <= TIMESTAMPTZ ${lit(spec.T.toISOString())}`;
  const prior = priorKeyColumn(spec);
  const pivot = fields
    .map((f) => `max(value) FILTER (WHERE field = ${lit(f)}) AS ${q(f)}`)
    .join(",\n           ");
  const outer = fields
    .map((f) =>
      f === prior
        ? `CASE WHEN bool_and(${q(f)} IS NULL) OVER () THEN entity_id ELSE ${q(f)} END AS ${q(f)}`
        : q(f),
    )
    .join(", ");
  return `WITH scoped AS (
  SELECT entity_id, field, value, timestamp FROM ${spec.events} ${bound}
), newest_cell AS (
  SELECT entity_id, field, value FROM scoped
  QUALIFY row_number() OVER (PARTITION BY entity_id, field ORDER BY timestamp DESC) = 1
), newest_entity AS (
  SELECT entity_id, field FROM scoped
  QUALIFY row_number() OVER (PARTITION BY entity_id ORDER BY timestamp DESC) = 1
), live AS (
  SELECT entity_id FROM newest_entity WHERE field <> ${lit(DELETED_FIELD)}
), pivoted AS (
  SELECT c.entity_id${fields.length ? ",\n           " + pivot : ""}
  FROM newest_cell c JOIN live USING (entity_id)
  GROUP BY c.entity_id
)
SELECT entity_id${outer ? ", " + outer : ""}
FROM pivoted
ORDER BY ${orderExpr(spec.schema[spec.keyColumn])}`;
}

/**
 * Counts of entities added, changed and dropped between two as-of queries
 * (Before = `a`, After = `b`), computed in SQL. A change is any tracked field whose
 * raw text differs (null-safe).
 */
export function compareSql(a: string, b: string, fields: string[]): string {
  const diff = fields.length
    ? fields.map((f) => `x.${q(f)} IS DISTINCT FROM y.${q(f)}`).join(" OR ")
    : "FALSE";
  return `WITH x AS (${a}), y AS (${b})
SELECT
  count(*) FILTER (WHERE x.entity_id IS NULL) AS added,
  count(*) FILTER (WHERE x.entity_id IS NOT NULL AND y.entity_id IS NOT NULL AND (${diff})) AS changed,
  count(*) FILTER (WHERE y.entity_id IS NULL) AS dropped
FROM x FULL OUTER JOIN y ON x.entity_id = y.entity_id`;
}

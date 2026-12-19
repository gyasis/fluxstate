// SQL as-of path vs the in-memory path, row for row, on the parity fixtures.
import { describe, it, expect, beforeAll } from "vitest";
import { fileURLToPath } from "node:url";
import path from "node:path";
import groundTruth from "./fixtures/parity-ground-truth.json" with { type: "json" };
import {
  buildMirrorView,
  decodeValue,
  type IdentityManifest,
  type RawChangeEvent,
  type Typed,
} from "../src/lib/reconstruct.ts";
import { asOfSql, compareSql, asOfFields } from "../src/lib/as-of-sql.ts";

const duckdbDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../node_modules/@duckdb/duckdb-wasm");

interface Store {
  store: string;
  key_column: string;
  schema: Record<string, string>;
  identity?: IdentityManifest | null;
  snap_points: string[];
  probes: { kind: string; T?: string | null }[];
  events: RawChangeEvent[];
}
const gt = groundTruth as unknown as Store & { extra_stores: Store[] };
const stores: Store[] = [{ ...gt, store: "base" }, ...gt.extra_stores];

let conn: any;

beforeAll(async () => {
  const duckdb = await import("@duckdb/duckdb-wasm/blocking");
  const bundles = {
    mvp: { mainModule: path.join(duckdbDir, "dist/duckdb-mvp.wasm"), mainWorker: "" },
    eh: { mainModule: path.join(duckdbDir, "dist/duckdb-eh.wasm"), mainWorker: "" },
  };
  const db = await duckdb.createDuckDB(
    bundles as any,
    new duckdb.VoidLogger(),
    duckdb.NODE_RUNTIME as any,
  );
  await db.instantiate();
  conn = db.connect();
  conn.query("SET TimeZone='UTC'");
  for (const s of stores) {
    const t = `ev_${s.store}`;
    conn.query(
      `CREATE TABLE ${t} (entity_id VARCHAR, timestamp TIMESTAMPTZ, field VARCHAR, value VARCHAR, dtype VARCHAR)`,
    );
    for (const e of s.events) {
      conn.query(
        `INSERT INTO ${t} VALUES (${[e.entity_id, e.timestamp, e.field, e.value, e.dtype]
          .map((v) => (v === null ? "NULL" : `'${String(v).replace(/'/g, "''")}'`))
          .join(",")})`,
      );
    }
  }
});

function sqlView(s: Store, T: Date | "now") {
  const fields = asOfFields(s.schema, s.key_column);
  const res = conn.query(
    asOfSql({ events: `ev_${s.store}`, schema: s.schema, keyColumn: s.key_column, T, identity: s.identity }),
  );
  const rows = res.toArray().map((r: any) => {
    const id = String(r.entity_id);
    const row: Record<string, Typed> = { [s.key_column]: decodeValue(id, s.schema[s.key_column]) };
    for (const f of fields) {
      const v = r[f];
      row[f] = decodeValue(v === null || v === undefined ? null : String(v), s.schema[f]);
    }
    return row;
  });
  return rows;
}

const norm = (rows: Record<string, Typed>[], cols: string[]) =>
  rows.map((r) =>
    cols.map((c) => {
      const v = r[c];
      return v instanceof Date ? { t: v.getTime() } : typeof v === "bigint" ? { b: String(v) } : v;
    }),
  );

describe("asOfSql ≡ buildMirrorView", () => {
  for (const s of stores) {
    const Ts = [
      ...new Set(s.probes.filter((p) => p.kind === "build_mirror_view").map((p) => p.T ?? "now")),
    ];
    for (const T of Ts) {
      it(`${s.store} T=${T}`, () => {
        const when = T === "now" ? "now" : new Date(T);
        const js = buildMirrorView(s.events, s.schema, s.key_column, when, s.identity);
        const cols = js.columns;
        expect(norm(sqlView(s, when), cols)).toEqual(norm(js.rows, cols));
      });
    }
  }
});

describe("compareSql", () => {
  it("counts ADD/CHG/DROP like a JS diff", () => {
    const s = stores.find((x) => x.store === "occurrence")!;
    const snaps = s.snap_points.map((x) => new Date(x));
    const a = snaps[0];
    const b = snaps[snaps.length - 1];
    const fields = asOfFields(s.schema, s.key_column);
    const spec = (T: Date) => ({ events: `ev_${s.store}`, schema: s.schema, keyColumn: s.key_column, T, identity: s.identity });
    const r = conn.query(compareSql(asOfSql(spec(a)), asOfSql(spec(b)), fields)).toArray()[0];
    const A = new Map(buildMirrorView(s.events, s.schema, s.key_column, a, s.identity).rows.map((x) => [String(x[s.key_column]), x]));
    const B = new Map(buildMirrorView(s.events, s.schema, s.key_column, b, s.identity).rows.map((x) => [String(x[s.key_column]), x]));
    let add = 0, chg = 0, drop = 0;
    for (const [k, v] of B) {
      const o = A.get(k);
      if (!o) add++;
      else if (fields.some((f) => String(o[f]) !== String(v[f]))) chg++;
    }
    for (const k of A.keys()) if (!B.has(k)) drop++;
    expect([Number(r.added), Number(r.changed), Number(r.dropped)]).toEqual([add, chg, drop]);
    expect(add + chg + drop).toBeGreaterThan(0);
  });
});

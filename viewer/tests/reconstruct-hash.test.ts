// The canonical reconstruct.ts must match its recorded hash, so a consumer copy can be proven identical.
import { describe, it, expect } from "vitest";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const lib = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../src/lib");

describe("reconstruct.sha256", () => {
  it("matches reconstruct.ts (run scripts/check_reconstruct_hash.sh --write after an edit)", () => {
    const want = readFileSync(path.join(lib, "reconstruct.sha256"), "utf8").trim().split(/\s+/)[0];
    const got = createHash("sha256").update(readFileSync(path.join(lib, "reconstruct.ts"))).digest("hex");
    expect(got).toBe(want);
  });
});

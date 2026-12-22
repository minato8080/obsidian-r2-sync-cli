import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { createCipher } from "../../src/crypto.js";
import { createIgnoreMatcher } from "../../src/ignore.js";
import { executePrune } from "../../src/prune.js";

const cipher = await createCipher("", "plain");
const root = await fs.mkdtemp(path.join(os.tmpdir(), "r2-sync-prune-"));
try {
  await fs.mkdir(path.join(root, "work", "one"), { recursive: true });
  await fs.writeFile(path.join(root, "work", "one", "a.md"), "a");
  const initial = ["note.md", "work/one/a.md", "work/two/b.md", "deep/x.log", "manifest.json", "../unsafe"];
  const objects = new Set(initial);
  let failOn = null;
  const run = (options = {}) => executePrune({
    vaultPath: root,
    listRemote: async () => [...objects].map((key) => ({ key, etag: key, size: 2 })),
    deleteObject: async (key) => { if (key === failOn) throw new Error("simulated"); objects.delete(key); },
    cipher,
    manifestObjectKey: "manifest.json",
    ignoreMatcher: createIgnoreMatcher(["work/**", "*.log", "manifest.json"]),
    ...options,
  });

  const dry = await run();
  assert.equal(dry.candidates, 3);
  assert.equal(dry.undecodable, 1);
  assert.deepEqual(dry.groups["work/one/"], { count: 1, bytes: 2, missingLocally: 0 });
  assert.deepEqual(dry.groups["work/two/"], { count: 1, bytes: 2, missingLocally: 1 });

  // Missing --allow-delete, a wrong count, or no count must delete nothing.
  for (const options of [{ apply: true, expected: 3 }, { apply: true, allowDelete: true, expected: 2 }, { apply: true, allowDelete: true }]) {
    assert.equal((await run(options)).ok, false);
  }
  assert.deepEqual([...objects], initial);

  const only = await run({ apply: true, allowDelete: true, expected: 2, onlyMatcher: createIgnoreMatcher(["work/**"]) });
  assert.equal(only.deleted, 2);
  assert.deepEqual([...objects], ["note.md", "deep/x.log", "manifest.json", "../unsafe"]);
  // --only can never reach an object that is still synced.
  assert.equal((await run({ onlyMatcher: createIgnoreMatcher(["note.md"]) })).candidates, 0);

  failOn = "deep/x.log";
  const failed = await run({ apply: true, allowDelete: true, expected: 1 });
  assert.equal(failed.ok, false);
  assert.equal(failed.deleted, 0);
  await fs.access(path.join(root, "work", "one", "a.md"));
} finally {
  await fs.rm(root, { recursive: true, force: true });
}
console.log("prune tests passed");

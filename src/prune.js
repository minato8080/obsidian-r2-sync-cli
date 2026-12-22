import fs from "node:fs/promises";
import { runPool } from "./concurrency.js";
import { collectRemote } from "./sync.js";
import { vaultPath } from "./localFiles.js";

const DELETE_CONCURRENCY = 16;

// Delete remote objects that the ignore rules already exclude from sync.
// Objects that cannot be decoded and reserved objects are never candidates.
export async function executePrune({ vaultPath: root, listRemote, deleteObject, cipher, r2Prefix = "", ignoreMatcher, onlyMatcher = null, manifestObjectKey = null, unicodeCollisionPolicy = "error", apply = false, allowDelete = false, expected = null, progress = () => {} }) {
  const reserved = new Set(manifestObjectKey ? [manifestObjectKey] : []);
  const listed = await listRemote();
  const { ignored } = await collectRemote(listed, cipher, r2Prefix, ignoreMatcher, unicodeCollisionPolicy, { ignored: 0 }, reserved);
  const sizes = new Map(listed.map((item) => [item.key, item.size ?? 0]));
  const candidates = ignored.filter((item) => item.reason === "ignored" && (!onlyMatcher || onlyMatcher.isIgnoredFile(item.path)));
  const groups = new Map();
  await runPool(candidates, DELETE_CONCURRENCY, async (item) => {
    const parts = item.path.split("/"), name = parts.length > 2 ? `${parts.slice(0, 2).join("/")}/` : item.path;
    let missing = 0;
    try { await fs.lstat(vaultPath(root, item.path)); } catch { missing = 1; }
    const group = groups.get(name) ?? { count: 0, bytes: 0, missingLocally: 0 };
    groups.set(name, { count: group.count + 1, bytes: group.bytes + sizes.get(item.key), missingLocally: group.missingLocally + missing });
  });
  const result = {
    ok: true,
    mode: apply ? "apply" : "dry-run",
    scannedRemote: listed.length,
    candidates: candidates.length,
    undecodable: ignored.filter((item) => item.reason.startsWith("cannot decode")).length,
    groups: Object.fromEntries([...groups].sort((a, b) => b[1].count - a[1].count)),
    deleted: 0,
    errors: [],
  };
  if (!apply) return result;
  if (!allowDelete) result.errors.push({ path: "<prune>", error: "--allow-delete is required" });
  else if (expected !== candidates.length) result.errors.push({ path: "<prune>", error: `--expect ${expected} does not match ${candidates.length} candidates; nothing was deleted` });
  else await runPool(candidates, DELETE_CONCURRENCY, async (item) => {
    try {
      await deleteObject(item.key);
      result.deleted += 1;
      if (result.deleted % 1000 === 0) progress(`deleted: ${result.deleted}/${candidates.length}`);
    } catch (error) { result.errors.push({ path: item.path, error: error.message }); }
  });
  result.ok = result.errors.length === 0;
  return result;
}

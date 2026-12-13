// node merge.mjs OUT PART...  : write the exact average of byte-model checkpoints (ptrain.merge) to OUT.
// Reads one part at a time into a running int32 sum (masters are at most 127 << 8, so a sum of thousands fits),
// so it needs about two checkpoints of memory however many parts there are.
import { readFileSync, writeFileSync, renameSync } from "node:fs";
import { archOfSize, layout } from "./shbeeb-model.mjs";
const [out, ...parts] = process.argv.slice(2);
if (!out || !parts.length) { console.error("usage: node merge.mjs OUT PART..."); process.exit(2); }
let first = null, arch = null, sum = null, lay = null;
for (const p of parts) {
  const b = readFileSync(p);
  if (!first) {
    arch = archOfSize(b.length);
    if (!arch) throw new Error(p + ": not a byte-model checkpoint");
    first = Buffer.from(b); lay = layout(arch);
    sum = new Int32Array(lay.reduce((n, l) => n + l.r * l.c, 0));
  } else if (b.length !== first.length) throw new Error("can't merge different models");
  let j = 0;
  for (const { r, c, off } of lay) for (let i = 0; i < r * c; i++) sum[j++] += b.readInt32LE(off + 4 * i);
}
let j = 0;
for (const { r, c, off } of lay) for (let i = 0; i < r * c; i++) first.writeInt32LE(Math.floor(sum[j++] / parts.length), off + 4 * i);
writeFileSync(out + ".tmp", first);
renameSync(out + ".tmp", out);

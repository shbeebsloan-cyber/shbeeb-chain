// Shbeeb Coin's shared training model, in JavaScript: read a checkpoint, run the network's exact integer forward
// pass (training/ptrain.py), and average checkpoints like ptrain.merge. Used by the site's AI playground (in a Web
// Worker, on the visitor's own device) and by merge.mjs on the seed node. Byte models only for now (byte-v1..v5);
// the transformers (tok-t1 on) need their own forward pass when the network reaches them.

export const ARCHS = {
  "byte-v1": { CTX: 8, EMB: 64, HID: [512], SF: [8], S2: 10 },
  "byte-v2": { CTX: 16, EMB: 64, HID: [1024, 1024], SF: [9, 10], S2: 10 },
  "byte-v3": { CTX: 32, EMB: 64, HID: [1536, 1536], SF: [10, 10], S2: 10 },
  "byte-v4": { CTX: 64, EMB: 48, HID: [2048, 2048], SF: [10, 10], S2: 10 },
  "byte-v5": { CTX: 96, EMB: 48, HID: [2560, 2560, 2048], SF: [10, 11, 9], S2: 10 },
};
const VOCAB = 256, MASTER = 8;

export function shapes(arch) {
  const a = ARCHS[arch];
  const dims = [a.CTX * a.EMB, ...a.HID, VOCAB];
  const out = [["E", [VOCAB, a.EMB]]];
  for (let i = 0; i < dims.length - 1; i++) out.push([`W${i + 1}`, [dims[i], dims[i + 1]]]);
  return out;
}

// checkpoint bytes = for each weight name in sorted order: the name (ASCII), then its master weights as int32 LE
export function checkpointSize(arch) {
  return shapes(arch).reduce((n, [k, [r, c]]) => n + k.length + 4 * r * c, 0);
}

export function archOfSize(n) {
  return Object.keys(ARCHS).find(a => checkpointSize(a) === n) || null;
}

export function layout(arch) {
  const sorted = shapes(arch).sort((x, y) => (x[0] < y[0] ? -1 : 1));
  let off = 0;
  return sorted.map(([k, [r, c]]) => { off += k.length; const o = { k, r, c, off }; off += 4 * r * c; return o; });
}

/** {arch, m: {name: Int32Array masters}} from checkpoint bytes (ArrayBuffer or Uint8Array). */
export function parse(buf) {
  const u8 = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  const arch = archOfSize(u8.length);
  if (!arch) throw new Error("not a byte-model checkpoint (unknown size " + u8.length + ")");
  const m = {};
  for (const { k, r, c, off } of layout(arch)) {
    const name = String.fromCharCode(...u8.subarray(off - k.length, off));
    if (name !== k) throw new Error("not a checkpoint");
    const dv = new DataView(u8.buffer, u8.byteOffset + off, 4 * r * c);
    const a = new Int32Array(r * c);
    for (let i = 0; i < a.length; i++) a[i] = dv.getInt32(4 * i, true);
    m[k] = a;
  }
  return { arch, m };
}

const rshift = (x, s) => (x + (1 << (s - 1))) >> s;          // round half up, like ptrain.rshift (floor shift)
const clamp8 = x => (x > 127 ? 127 : x < -127 ? -127 : x);

/** Ready-to-run model: int8 weights (what the network trains with), plus a forward pass. */
export function load(buf) {
  const { arch, m } = parse(buf);
  const a = ARCHS[arch];
  const w = {};
  for (const [k, [r, c]] of shapes(arch)) {
    const src = m[k], q = new Int8Array(r * c);
    for (let i = 0; i < q.length; i++) q[i] = clamp8(rshift(src[i], MASTER));
    w[k] = { q, r, c };
  }
  const nl = a.HID.length;
  /** Next-byte logits, in units of 1/8 bit, for the last CTX bytes of `bytes` (padded with spaces like the
   *  network's own playground). */
  function logits(bytes) {
    const n = a.CTX, E = a.EMB;
    let x = new Int32Array(n * E);
    for (let i = 0; i < n; i++) {
      const j = bytes.length - n + i, b = j >= 0 ? bytes[j] : 32;
      x.set(w.E.q.subarray(b * E, b * E + E), i * E);
    }
    for (let l = 0; l <= nl; l++) {
      const W = w[`W${l + 1}`], out = new Int32Array(W.c), acc = new Float64Array(W.c);
      for (let i = 0; i < W.r; i++) {
        const xi = x[i];
        if (!xi) continue;
        const row = W.q.subarray(i * W.c, (i + 1) * W.c);
        for (let j = 0; j < W.c; j++) acc[j] += xi * row[j];
      }
      if (l < nl) {
        const s = a.SF[l];
        for (let j = 0; j < W.c; j++) { const v = rshift(acc[j], s); out[j] = v < 0 ? 0 : v > 127 ? 127 : v; }
      } else {
        for (let j = 0; j < W.c; j++) out[j] = rshift(acc[j], a.S2);
      }
      x = out;
    }
    return x;
  }
  return { arch, ctx: a.CTX, weights: shapes(arch).reduce((n, [, [r, c]]) => n + r * c, 0), logits };
}

/** Exact average of checkpoints (ptrain.merge: sum the masters, then floor-divide by the count). */
export function merge(bufs) {
  const parts = bufs.map(b => (b instanceof Uint8Array ? b : new Uint8Array(b)));
  const arch = archOfSize(parts[0].length);
  if (!arch || parts.some(p => p.length !== parts[0].length)) throw new Error("can't merge different models");
  const out = new Uint8Array(parts[0]);                  // names and layout from the first part
  const odv = new DataView(out.buffer);
  const dvs = parts.map(p => new DataView(p.buffer, p.byteOffset, p.byteLength));
  for (const { r, c, off } of layout(arch)) {
    for (let i = 0; i < r * c; i++) {
      let s = 0;
      for (const dv of dvs) s += dv.getInt32(off + 4 * i, true);
      odv.setInt32(off + 4 * i, Math.floor(s / parts.length), true);
    }
  }
  return out;
}

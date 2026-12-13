// Runs a Shbeeb model on this device, off the page's main thread. Messages in: {load: ArrayBuffer} or
// {gen: {text, max, temp, id}} or {stop: true}. Out: {ready, arch, weights} / {bytes: [..], id} / {done, id} / {error}.
import { load } from "./shbeeb-model.mjs";
let model = null, stopId = -1;
const enc = new TextEncoder();

function sample(z, temp) {
  // z: logits in 1/8-bit units; probability ~ 2^(z / 8 / temp). Top 40 only, so rare junk bytes stay rare.
  const idx = Array.from(z.keys()).sort((a, b) => z[b] - z[a]).slice(0, 40);
  if (temp <= 0.01) return idx[0];
  const top = z[idx[0]], w = idx.map(i => Math.pow(2, (z[i] - top) / 8 / temp));
  let r = Math.random() * w.reduce((a, b) => a + b, 0);
  for (let k = 0; k < idx.length; k++) if ((r -= w[k]) <= 0) return idx[k];
  return idx[0];
}

onmessage = async (ev) => {
  const m = ev.data;
  try {
    if (m.load) {
      model = load(m.load);
      postMessage({ ready: true, arch: model.arch, weights: model.weights });
    } else if (m.stop) {
      stopId = m.stop;
    } else if (m.gen) {
      const { text, max, temp, id } = m.gen;
      const bytes = Array.from(enc.encode(text));
      const out = [];
      let t0 = performance.now(), batch = [];
      for (let i = 0; i < max && stopId !== id; i++) {
        const b = sample(model.logits(bytes), temp);
        bytes.push(b); out.push(b); batch.push(b);
        if (performance.now() - t0 > 30) { postMessage({ bytes: batch, id }); batch = []; t0 = performance.now(); await new Promise(r => setTimeout(r, 0)); }
        const tail = out.slice(-3);
        if (out.length > 40 && tail[tail.length - 1] === 10 && tail[tail.length - 2] === 10) break;   // a blank line
      }
      if (batch.length) postMessage({ bytes: batch, id });
      postMessage({ done: true, id });
    }
  } catch (e) {
    postMessage({ error: String(e && e.message || e), id: m.gen && m.gen.id });
  }
};

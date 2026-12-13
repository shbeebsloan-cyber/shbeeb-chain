// The AI page's playground: pick a model, type, and it writes what comes next, on this device. The first message
// downloads the model (once; it's kept in the browser's cache) and checks it against the SHA256 the site lists.
const root = document.getElementById("pg");
const models = root ? JSON.parse(root.dataset.models || "[]") : [];
const CACHE = "shbeeb-models-v1";
const el = (tag, props = {}, ...kids) => {
  const e = Object.assign(document.createElement(tag), props);
  for (const k of kids) e.append(k);
  return e;
};
const hex = buf => Array.from(new Uint8Array(buf), b => b.toString(16).padStart(2, "0")).join("");
const mb = n => (n / 1e6).toFixed(1) + " MB";
const unescape = s => { const t = document.createElement("textarea"); t.innerHTML = s; return t.value; };

if (root) {
  root.textContent = "";
  if (!models.length) {
    root.append(el("p", { className: "aimuted", textContent: "No model file is ready yet: one appears here after the current round ends." }));
  } else start();
}

function start() {
  const sel = el("select", { ariaLabel: "Model" });
  for (const m of models) sel.append(el("option", { value: m.id, textContent: unescape(m.label) + " · " + mb(m.size) }));
  const temp = el("input", { type: "range", min: "0", max: "1.5", step: "0.05", value: "0.8", ariaLabel: "Creativity" });
  const tv = el("span", { textContent: "0.80" });
  temp.oninput = () => (tv.textContent = (+temp.value).toFixed(2));
  const log = el("div", { className: "pglog", ariaLive: "polite" });
  const box = el("textarea", { placeholder: "Type the start of something… (Enter to send)", ariaLabel: "Message" });
  const send = el("button", { type: "button", textContent: "Send" });
  const chips = el("div", { className: "pgchips" });
  for (const s of ["#include <", "int main(int argc, char* argv[])", "// Check that the block", "for (const auto& tx : block.vtx) {", "The node"]) {
    const b = el("button", { type: "button", textContent: s });
    b.onclick = () => { box.value = s; box.focus(); };
    chips.append(b);
  }
  root.append(el("div", { className: "pg" },
    el("div", { className: "pgbar" }, sel, el("label", { className: "pgtemp" }, "Creativity", temp, tv)),
    log, chips, el("div", { className: "pgin" }, box, send)));
  sys("Runs on your device. Pick a model and send a message: the first one downloads it.");

  let worker = null, loaded = null, busy = false, genId = 0;
  const pending = {};

  function sys(text) { const d = el("div", { className: "pgmsg sys", textContent: text }); log.append(d); log.scrollTop = 1e9; return d; }

  async function fetchModel(m, bar) {
    const cache = "caches" in window ? await caches.open(CACHE).catch(() => null) : null;
    let res = cache && await cache.match(m.url);
    let buf;
    if (res) buf = await res.arrayBuffer();
    else {
      const r = await fetch(m.url);
      if (!r.ok) throw new Error("download failed (" + r.status + ")");
      const total = +r.headers.get("content-length") || m.size, rd = r.body.getReader(), parts = [];
      let got = 0;
      for (;;) {
        const { done, value } = await rd.read();
        if (done) break;
        parts.push(value); got += value.length;
        bar.style.width = Math.min(100, got / total * 100).toFixed(1) + "%";
      }
      const u8 = new Uint8Array(got);
      let o = 0;
      for (const p of parts) { u8.set(p, o); o += p.length; }
      buf = u8.buffer;
    }
    if (crypto.subtle) {
      const h = hex(await crypto.subtle.digest("SHA-256", buf));
      if (h !== m.id) { if (cache) cache.delete(m.url); throw new Error("the file didn't match its fingerprint; try again"); }
    }
    if (cache && !res) await cache.put(m.url, new Response(buf.slice(0), { headers: { "Content-Type": "application/octet-stream" } })).catch(() => {});
    return buf;
  }

  async function ensure(m) {
    if (loaded === m.id) return;
    if (worker) worker.terminate();
    const note = el("div", { className: "pgmsg sys" });
    const bar = el("i");
    note.append(el("span", { textContent: `Getting ${m.name} (${mb(m.size)}, first time only)…` }), el("div", { className: "pgprog" }, bar));
    log.append(note); log.scrollTop = 1e9;
    const buf = await fetchModel(m, bar);
    bar.style.width = "100%";
    worker = new Worker("/ai/worker.js?v=1", { type: "module" });
    const info = await new Promise((ok, bad) => {
      worker.onmessage = e => (e.data.error ? bad(new Error(e.data.error)) : ok(e.data));
      worker.onerror = e => bad(new Error(e.message || "the model couldn't start"));
      worker.postMessage({ load: buf }, [buf]);
    });
    worker.onmessage = e => { const p = pending[e.data.id]; if (p) p(e.data); };
    note.firstChild.textContent = `${m.name} is ready on this device (${(info.weights / 1e6).toFixed(1)}M weights).`;
    loaded = m.id;
  }

  async function go() {
    const text = box.value;
    if (!text.trim() || busy) return;
    const m = models.find(x => x.id === sel.value);
    busy = true; send.disabled = true; box.value = "";
    log.append(el("div", { className: "pgmsg you", textContent: text }));
    log.scrollTop = 1e9;
    try {
      await ensure(m);
      const out = el("span"), cur = el("span", { className: "cursor" });
      const bubble = el("div", { className: "pgmsg ai" }, el("small", { textContent: m.name + " continues:" }), out, cur);
      log.append(bubble);
      const dec = new TextDecoder("utf-8");
      const id = ++genId;
      await new Promise((ok, bad) => {
        pending[id] = d => {
          if (d.error) { delete pending[id]; bad(new Error(d.error)); }
          else if (d.bytes) { out.textContent = (out.textContent + dec.decode(new Uint8Array(d.bytes), { stream: true })).replace(/^\s*\n/, ""); log.scrollTop = 1e9; }
          else if (d.done) { delete pending[id]; out.textContent += dec.decode(); ok(); }
        };
        worker.postMessage({ gen: { text, max: 320, temp: +temp.value, id } });
      });
      cur.remove();
      if (!out.textContent.trim()) out.textContent = "(nothing but spaces this time; try again or raise the creativity)";
    } catch (e) {
      sys("Couldn't run the model: " + e.message);
    } finally {
      busy = false; send.disabled = false; box.focus();
    }
  }
  send.onclick = go;
  box.onkeydown = e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); go(); } };
  sel.onchange = () => { if (loaded && loaded !== sel.value) sys("Switched model: the next message loads " + models.find(x => x.id === sel.value).name + "."); };
}

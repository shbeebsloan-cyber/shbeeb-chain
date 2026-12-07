(() => {
  const $ = (id) => document.getElementById(id);
  const COIN = 1e8;
  const speed = (g) => { for (const [u, n] of [["G", 1e9], ["M", 1e6], ["k", 1e3]]) if (g >= n) return (g / n).toFixed(1) + " " + u + "guesses/s"; return Math.round(g) + " guesses/s"; };
  const ago = (t) => { const s = Math.max(0, Date.now() / 1000 - t); return s < 120 ? Math.round(s) + " s ago" : s < 7200 ? Math.round(s / 60) + " min ago" : s < 172800 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " days ago"; };
  const short = (a) => a.length > 22 ? a.slice(0, 12) + "…" + a.slice(-6) : a;
  const cell = (text, cls) => { const td = document.createElement("td"); td.textContent = text; if (cls) td.className = cls; return td; };
  const row = (...cells) => { const tr = document.createElement("tr"); cells.forEach((c) => tr.appendChild(c)); return tr; };
  const empty = (tb, n, text) => { tb.replaceChildren(row(Object.assign(cell(text, "empty"), { colSpan: n }))); };
  const pill = (mode) => { const td = document.createElement("td"); const s = document.createElement("span"); s.className = "pill " + mode; s.textContent = mode; td.appendChild(s); return td; };
  const status = (c) => c < 0 ? "orphaned" : c >= 100 ? "spendable" : `${c} confirmations`;
  async function get(url) { const r = await fetch(url, { cache: "no-store" }); const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; }

  async function home() {
    try {
      const d = await get("/coin/api/stats");
      $("s-pool").textContent = speed(d.pool.hashrate);
      $("s-miners").textContent = d.pool.miners;
      $("s-height").textContent = d.network.height.toLocaleString();
      $("s-net").textContent = d.network.hashrate ? speed(d.network.hashrate) : "–";
      $("s-reward").textContent = (d.network.reward / COIN).toLocaleString() + " SHBC";
      $("s-fee").textContent = d.pool.fee_pct + "%";
      $("t-solo").textContent = speed(d.pool.solo_hashrate);
      $("t-public").textContent = speed(d.pool.public_hashrate);
      const tb = $("blocks");
      if (!d.blocks.length) empty(tb, 6, "No blocks yet. The first one is waiting for you.");
      else tb.replaceChildren(...d.blocks.map((b) => row(cell(b.height.toLocaleString()), pill(b.mode), cell(short(b.finder) + "." + b.worker, "mono"),
        cell((b.reward / COIN).toFixed(4) + " SHBC", "n"), cell(status(b.confirmations)), cell(ago(b.time)))));
      const wb = $("window");
      if (!d.window.length) empty(wb, 2, "No public shares yet.");
      else wb.replaceChildren(...d.window.map((w) => row(cell(w.address, "mono"), cell(w.percent.toFixed(2) + "%", "n"))));
    } catch (e) {
      empty($("blocks"), 6, "The pool can't be reached right now (" + e.message + ").");
    }
  }

  function miner() {
    const out = $("out");
    async function look(addr) {
      out.className = "note"; out.textContent = "Looking up…";
      try {
        const d = await get("/coin/api/miner?address=" + encodeURIComponent(addr));
        history.replaceState(null, "", "?address=" + encodeURIComponent(addr));
        out.className = "";
        const h = document.createElement("div");
        h.className = "stats";
        for (const [k, v] of [["Speed (10 min)", speed(d.hashrate)], ["Workers", d.workers.length], ["Share of next public block", d.window_percent.toFixed(2) + "%"], ["Blocks found", d.blocks.length]]) {
          const s = document.createElement("div"); s.className = "stat";
          const sm = document.createElement("small"); sm.textContent = k; const b = document.createElement("b"); b.textContent = v;
          s.append(sm, b); h.appendChild(s);
        }
        const t1 = document.createElement("table");
        t1.innerHTML = "<thead><tr><th>Worker</th><th>Mode</th><th class=n>Speed</th><th class=n>Shares</th><th>Last share</th></tr></thead>";
        const b1 = document.createElement("tbody"); t1.appendChild(b1);
        if (!d.workers.length) empty(b1, 5, "No shares in the last 10 minutes.");
        else b1.replaceChildren(...d.workers.map((w) => row(cell(w.worker), pill(w.mode), cell(speed(w.hashrate), "n"), cell(w.shares, "n"), cell(ago(w.last)))));
        const h2 = document.createElement("h2"); h2.textContent = "Blocks this address found";
        const t2 = document.createElement("table");
        t2.innerHTML = "<thead><tr><th>Height</th><th>Mode</th><th>Worker</th><th class=n>Reward</th><th>When</th></tr></thead>";
        const b2 = document.createElement("tbody"); t2.appendChild(b2);
        if (!d.blocks.length) empty(b2, 5, "None yet.");
        else b2.replaceChildren(...d.blocks.map((b) => row(cell(b.height.toLocaleString()), pill(b.mode), cell(b.worker), cell((b.reward / COIN).toFixed(4) + " SHBC", "n"), cell(ago(b.time)))));
        out.replaceChildren(h, t1, h2, t2);
      } catch (e) {
        out.className = "err"; out.textContent = e.message;
      }
    }
    $("look").addEventListener("submit", (ev) => { ev.preventDefault(); const a = $("addr").value.trim(); if (a) look(a); });
    const q = new URLSearchParams(location.search).get("address");
    if (q) { $("addr").value = q; look(q); }
  }

  const p = document.body.dataset.page;
  if (p === "/coin/") { home(); setInterval(home, 30000); }
  if (p === "miner") miner();
})();

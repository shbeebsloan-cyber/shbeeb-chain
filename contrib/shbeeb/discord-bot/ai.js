// Answers questions about Shbeeb Coin, Shbeeb AI and Shbeeb Pool with Groq (openai/gpt-oss-20b).
// Each question gets: knowledge-core.md (always), the few knowledge/*.md chunks that best match the question (BM25),
// and live numbers from the coin site and the pool. Env: GROQ_API_KEY, GROQ_MODEL (default openai/gpt-oss-20b).
const fs = require('fs');
const path = require('path');

const MODEL = process.env.GROQ_MODEL || 'openai/gpt-oss-20b';
const API = (process.env.COIN_API || 'https://shbeebcoin.com').replace(/\/$/, '');
const CHUNK = 1600, TOP = 5;

const STOP = new Set('a an and are as at be but by can do does for from how i if in is it its me my of on or so that the this to was what when where which who why will with you your'.split(' '));
// crude stemming so "mining", "mine" and "mined" match each other
const stem = w => w.length > 4 ? w.replace(/(ing|ed|es|e|s)$/, '') : w;
const words = t => (t.toLowerCase().match(/[a-z0-9][a-z0-9-]*/g) || []).filter(w => w.length > 1 && !STOP.has(w)).map(stem);

function loadChunks(dir) {
  const chunks = [];
  if (!fs.existsSync(dir)) return chunks;
  for (const f of fs.readdirSync(dir).filter(f => f.endsWith('.md')).sort()) {
    const text = fs.readFileSync(path.join(dir, f), 'utf8');
    const source = (text.match(/^Source: (.*)$/m) || [, f])[1], title = (text.match(/^Title: (.*)$/m) || [, ''])[1];
    // split on headings and blank lines, then pack paragraphs into ~CHUNK-character pieces; each piece starts with
    // its page title and section heading, so "windows mining" finds the Windows section of the mining guide
    const paras = text.replace(/^Source: .*\n(Title: .*\n)?/, '').split(/\n(?=#)|\n\s*\n/).map(p => p.trim()).filter(Boolean);
    let cur = '', section = '', label = '';
    const flush = () => { if (cur) chunks.push({ source, text: `[${label}]\n${cur}` }); cur = ''; };
    for (const p of paras) {
      const h = p.match(/^#{1,2} (.+)/);
      if (h) { flush(); section = h[1].trim(); }
      label = [title, section].filter(Boolean).join(' > ');
      if (cur && cur.length + p.length > CHUNK) flush();
      cur += (cur ? '\n\n' : '') + p.slice(0, CHUNK * 2);
    }
    flush();
  }
  const df = new Map();
  for (const c of chunks) { c.terms = words(c.text); c.tf = new Map(); for (const w of c.terms) c.tf.set(w, (c.tf.get(w) || 0) + 1); for (const w of c.tf.keys()) df.set(w, (df.get(w) || 0) + 1); }
  const avg = chunks.reduce((a, c) => a + c.terms.length, 0) / Math.max(1, chunks.length);
  return { chunks, df, avg };
}

function search(index, q, n = TOP) {
  const { chunks, df, avg } = index, N = chunks.length, qs = [...new Set(words(q))];
  const scored = chunks.map(c => {
    let s = 0;
    for (const w of qs) {
      const tf = c.tf.get(w); if (!tf) continue;
      const idf = Math.log(1 + (N - df.get(w) + 0.5) / (df.get(w) + 0.5));
      s += idf * (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * c.terms.length / avg));
    }
    return [s, c];
  }).filter(([s]) => s > 0).sort((a, b) => b[0] - a[0]);
  return scored.slice(0, n).map(([, c]) => c);
}

async function getJson(url) {
  const r = await fetch(url, { signal: AbortSignal.timeout(8000) });
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

async function liveFacts() {
  const out = [];
  try {
    const s = (await getJson(API + '/api/status')).main, t = s.training || {};
    out.push(`Shbeeb Coin right now: height ${s.height}, network hashrate ${(s.guesses_per_s / 1e6).toFixed(2)} MH/s, difficulty ${s.difficulty.toPrecision(4)}, last block ${Math.round(Date.now() / 1000 - s.tip_time)}s ago, ${s.peers} peers on the seed node.`);
    if (t.round != null) out.push(`Training: round ${t.round} (blocks ${t.first_height}-${t.first_height + t.length - 1}), ${t.commits} committed and ${t.accepted} accepted this round, model stage "${t.schedule?.name}", ${t.schedule?.scored_rounds} scored rounds so far.`);
  } catch { out.push('Live Shbeeb Coin numbers are unavailable right now.'); }
  try {
    const p = await getJson('https://shbeebpool.com/api/stats'), t = p.tiers || {};
    out.push('Shbeeb Pool (Bitcoin) right now: ' + Object.values(t).map(x => `${x.tier}: ${x.activeDeviceCount} active devices, ${x.blocksFound} blocks found`).join('; ') + '.');
  } catch { /* optional */ }
  return out.join('\n');
}

function createAsk({ dir }) {
  const core = fs.readFileSync(path.join(dir, 'knowledge-core.md'), 'utf8');
  let index = loadChunks(path.join(dir, 'knowledge'));
  const reload = () => { index = loadChunks(path.join(dir, 'knowledge')); return index.chunks.length; };
  const used = new Map();   // user id -> [timestamps], for a simple per-user limit

  function limited(userId) {
    const now = Date.now(), list = (used.get(userId) || []).filter(t => now - t < 3_600_000);
    used.set(userId, list);
    if (list.length && now - list[list.length - 1] < 15_000) return 'One question every 15 seconds, please.';
    if (list.length >= 20) return 'That\'s 20 questions this hour; try again a bit later.';
    list.push(now); return null;
  }

  async function ask(question, { userId } = {}) {
    if (!process.env.GROQ_API_KEY) return { text: 'The AI answers aren\'t switched on yet (no Groq key on the server).' };
    const stop = userId && limited(userId);
    if (stop) return { text: stop, ephemeral: true };
    const hits = search(index, question);
    const ref = hits.map((c, i) => `[${i + 1}] (${c.source})\n${c.text}`).join('\n\n');
    const system = `You are Shbeeb Bot, the helper in the Shbeeb Coin Discord server. Today is ${new Date().toISOString().slice(0, 10)}.\n\n${core}`;
    const user = `Live numbers:\n${await liveFacts()}\n\nReference text:\n${ref || '(nothing matched)'}\n\nQuestion from a server member:\n${question}\n\nAnswer in under 180 words, in plain Discord markdown. Wrap links in <> so Discord doesn't preview them. Only give commands, file names, links, numbers and steps that appear in the facts or the reference text above, copied exactly; never make any up. If the reference text doesn't cover the question, say so briefly and point to the right page.`;
    const r = await fetch('https://api.groq.com/openai/v1/chat/completions', {
      method: 'POST', signal: AbortSignal.timeout(45_000),
      headers: { Authorization: `Bearer ${process.env.GROQ_API_KEY}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: MODEL, temperature: 0.3, max_completion_tokens: 1200, reasoning_effort: 'low',
        messages: [{ role: 'system', content: system }, { role: 'user', content: user }] }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      if (r.status === 429) return { text: 'I\'m getting too many questions right now; try again in a minute.', ephemeral: true };
      throw new Error(`Groq ${r.status}: ${j.error?.message || 'no details'}`);
    }
    let text = (j.choices?.[0]?.message?.content || '').trim();
    if (!text) text = 'I couldn\'t come up with an answer to that one; try asking it a different way.';
    const sources = [...new Set(hits.map(h => h.source).filter(s => s.startsWith('http')))].slice(0, 3);
    if (sources.length) text += `\n-# Sources: ${sources.map(s => `<${s}>`).join(' ')}`;
    return { text: text.length > 1990 ? text.slice(0, 1985) + '…' : text };
  }

  return { ask, reload, size: () => index.chunks.length, search: q => search(index, q) };
}

module.exports = { createAsk };

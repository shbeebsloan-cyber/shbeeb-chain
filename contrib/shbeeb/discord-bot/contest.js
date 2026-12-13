// Temporary invite contest: each SHBC address gets its own Discord invite link. A person who joins through it counts
// once they pass the checks, and the address earns PER_REF SHBC; if that person also mines at the Shbeeb Coin pool,
// the address earns MINER_BONUS more. Rewards come from a fixed POOL_SHBC and stop when it runs out.
// Nothing here moves coins: payouts() lists what is owed and the operator pays it by hand after review.
//
// Env: CONTEST_START, CONTEST_END (ISO times), CONTEST_PORT (default 8097, 127.0.0.1 only; the pool website proxies
// /coin/invite to it), COIN_POOL_URL (default http://127.0.0.1:8096).
const fs = require('fs');
const path = require('path');
const http = require('http');

const RULES = {
  POOL_SHBC: 3000, PER_REF: 10, MINER_BONUS: 30, MIN_AGE_DAYS: 150, STAY_DAYS: 7, MAX_REFS: 30,
};
const START = Date.parse(process.env.CONTEST_START || '');
const END = Date.parse(process.env.CONTEST_END || '');
const PORT = Number(process.env.CONTEST_PORT || 8097);
const POOL_URL = (process.env.COIN_POOL_URL || 'http://127.0.0.1:8096').replace(/\/$/, '');
const DAY = 86_400_000;
const FILE = path.join(__dirname, 'contest.json');
const ADDR = /^shb1[02-9ac-hj-np-z]{8,90}$/;

let state = { codes: {}, joins: [], known: null, miners: {} };
try { state = { ...state, ...JSON.parse(fs.readFileSync(FILE, 'utf8')) }; } catch { /* first start */ }
function save() {
  fs.writeFileSync(FILE + '.tmp', JSON.stringify(state, null, 1));
  fs.renameSync(FILE + '.tmp', FILE);
}
const active = (t = Date.now()) => t >= START && t < END;
const configured = () => Number.isFinite(START) && Number.isFinite(END) && END > START;

async function validAddress(a) {
  if (!ADDR.test(a)) return false;
  const r = await fetch(`${POOL_URL}/api/validate?address=${encodeURIComponent(a)}`, { signal: AbortSignal.timeout(8000) });
  return r.ok && (await r.json()).isvalid === true;
}

// Rewards in contest order: a join counts from when it passed the stay check; per address at most MAX_REFS
// referrals; everything stops when the pool is used up.
function standings(now = Date.now()) {
  const left = new Set(state.joins.filter(j => j.leftAt).map(j => j.user));
  const rows = state.joins.map(j => {
    let status = 'counted', why = '';
    if (j.returning) { status = 'no'; why = 'was already a member before'; }
    else if (j.ageDays < RULES.MIN_AGE_DAYS) { status = 'no'; why = `account under ${RULES.MIN_AGE_DAYS} days old`; }
    else if (j.leftAt || left.has(j.user)) { status = 'no'; why = `left before ${RULES.STAY_DAYS} days`; }
    else if (now - j.at < RULES.STAY_DAYS * DAY) { status = 'pending'; why = `counts after ${RULES.STAY_DAYS} days in the server`; }
    const m = state.miners[j.user];
    return { ...j, status, why, mined: status === 'counted' && !!m?.minedAt, countedAt: j.at + RULES.STAY_DAYS * DAY };
  });
  let remaining = RULES.POOL_SHBC;
  const per = {};
  const awards = [];
  for (const r of rows.filter(r => r.status === 'counted').sort((a, b) => a.countedAt - b.countedAt)) {
    const p = per[r.address] ||= { address: r.address, refs: 0, miners: 0, shbc: 0 };
    if (p.refs >= RULES.MAX_REFS) continue;
    const want = RULES.PER_REF + (r.mined ? RULES.MINER_BONUS : 0);
    const give = Math.min(want, remaining);
    if (give <= 0) break;
    p.refs++; if (r.mined) p.miners++; p.shbc += give; remaining -= give;
    awards.push({ user: r.user, address: r.address, shbc: give });
  }
  for (const r of rows) {
    const p = per[r.address] ||= { address: r.address, refs: 0, miners: 0, shbc: 0 };
    if (r.status === 'pending') p.pending = (p.pending || 0) + 1;
  }
  const board = Object.values(per).sort((a, b) => b.shbc - a.shbc || b.refs - a.refs || (b.pending || 0) - (a.pending || 0));
  return { rows, board, awards, remaining };
}

function createContest({ client, guildId, modlog }) {
  let uses = new Map();   // invite code -> uses, to see which invite a new member came through

  async function refreshUses(guild) {
    const invs = await guild.invites.fetch();
    uses = new Map(invs.map(i => [i.code, i.uses]));
  }

  async function init(guild, inviteChannelId) {
    if (!configured()) { console.log('contest: CONTEST_START/CONTEST_END not set, contest off'); return; }
    if (!state.known) {   // people already here never count as referrals
      const members = await guild.members.fetch();
      state.known = [...members.keys()];
      save();
    }
    try { await refreshUses(guild); } catch (err) { console.error('contest: cannot read invites (needs Manage Server):', err.message); }
    startServer(guild, inviteChannelId);
    setInterval(() => checkMiners().catch(err => console.error('contest miners:', err.message)), 180_000);
    console.log(`contest: ${new Date(START).toISOString()} to ${new Date(END).toISOString()} on 127.0.0.1:${PORT}`);
  }

  async function inviteFor(guild, inviteChannelId, address) {
    if (state.codes[address]) return state.codes[address].code;
    const ch = await guild.channels.fetch(inviteChannelId);
    const inv = await ch.createInvite({ maxAge: 0, unique: true, reason: `invite contest: ${address}` });
    state.codes[address] = { code: inv.code, at: Date.now() };
    uses.set(inv.code, inv.uses || 0);
    save();
    return inv.code;
  }

  async function onJoin(member) {
    if (!configured() || member.guild.id !== guildId) return;
    const known = new Set(state.known || []);
    let code = null;
    try {
      const before = uses;
      await refreshUses(member.guild);
      for (const [c, n] of uses) if (n > (before.get(c) || 0)) { code = c; break; }
    } catch (err) { console.error('contest join:', err.message); }
    const entry = Object.entries(state.codes).find(([, v]) => v.code === code);
    if (entry && active()) {
      const ageDays = Math.floor((Date.now() - member.user.createdTimestamp) / DAY);
      const returning = known.has(member.id) || state.joins.some(j => j.user === member.id);
      if (!state.joins.some(j => j.user === member.id)) {
        state.joins.push({ user: member.id, tag: member.user.tag, address: entry[0], code, at: Date.now(), ageDays, returning });
        await modlog?.(member.guild, `🎟️ ${member.user} joined through the contest invite of \`${entry[0]}\` (account ${ageDays} days old${returning ? ', returning member: does not count' : ''})`);
      }
    }
    if (!known.has(member.id)) { state.known = [...known, member.id]; }
    save();
  }

  function onLeave(member) {
    const j = state.joins.find(x => x.user === member.id && !x.leftAt);
    if (j && Date.now() - j.at < RULES.STAY_DAYS * DAY) { j.leftAt = Date.now(); save(); }
  }

  // /contest-mining: a referred member names the address they mine to
  function setMiner(userId, address) {
    const j = state.joins.find(x => x.user === userId);
    if (!j) return 'This is only for people who joined through a contest invite.';
    if (Object.entries(state.miners).some(([u, m]) => u !== userId && m.address === address)) return 'Another member already registered that address.';
    state.miners[userId] = { address, minedAt: state.miners[userId]?.address === address ? state.miners[userId].minedAt : null };
    save();
    return null;
  }

  async function checkMiners() {
    if (!configured() || Date.now() > END + 30 * DAY) return;
    for (const m of Object.values(state.miners).filter(m => !m.minedAt)) {
      const r = await fetch(`${POOL_URL}/api/miner?address=${encodeURIComponent(m.address)}`, { signal: AbortSignal.timeout(8000) });
      if (!r.ok) continue;
      const d = await r.json();
      if ((d.workers || []).some(w => w.shares > 0) && Date.now() >= START) { m.minedAt = Date.now(); save(); }
    }
  }

  function startServer(guild, inviteChannelId) {
    const hits = new Map();   // ip -> [times] (new invite requests)
    const send = (res, code, body, type = 'application/json') => {
      res.writeHead(code, { 'Content-Type': type, 'Cache-Control': 'no-store' });
      res.end(type === 'application/json' ? JSON.stringify(body) : body);
    };
    http.createServer(async (req, res) => {
      try {
        const url = new URL(req.url, 'http://x');
        const p = url.pathname.replace(/^\/coin\/invite/, '') || '/';
        if (req.method === 'GET' && p === '/') return send(res, 200, page(), 'text/html; charset=utf-8');
        if (req.method === 'GET' && p === '/api/board') {
          const s = standings();
          return send(res, 200, {
            rules: RULES, start: START, end: END, active: active(), remaining: s.remaining,
            board: s.board.map(b => ({ ...b, address: b.address })),
          });
        }
        if (req.method === 'POST' && p === '/api/invite') {
          if (!active()) return send(res, 403, { error: Date.now() < START ? 'The contest has not started yet.' : 'The contest has ended.' });
          const ip = req.headers['cf-connecting-ip'] || req.socket.remoteAddress;
          let body = '';
          for await (const c of req) { body += c; if (body.length > 2000) return send(res, 413, { error: 'too large' }); }
          const address = String(JSON.parse(body || '{}').address || '').trim().toLowerCase();
          if (!(await validAddress(address))) return send(res, 400, { error: 'That is not a valid SHBC address (they start with shb1).' });
          if (!state.codes[address]) {
            const t = (hits.get(ip) || []).filter(x => Date.now() - x < 3_600_000);
            if (t.length >= 3) return send(res, 429, { error: 'Too many new links from here; try again in an hour.' });
            hits.set(ip, [...t, Date.now()]);
          }
          const code = await inviteFor(guild, inviteChannelId, address);
          return send(res, 200, { address, link: `https://discord.gg/${code}` });
        }
        send(res, 404, { error: 'not found' });
      } catch (err) {
        console.error('contest http:', err.message);
        send(res, 500, { error: 'Something went wrong, try again.' });
      }
    }).listen(PORT, '127.0.0.1');
  }

  return { init, onJoin, onLeave, setMiner, checkMiners, standings, payouts: () => standings().awards };
}

function page() {
  const r = RULES, d = t => new Date(t).toUTCString().replace(/:\d\d GMT/, ' UTC');
  return `<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Shbeeb Coin invite contest</title><link rel=icon href="/favicon.ico">
<style>
:root{color-scheme:dark;--bg:#14110f;--card:#1e1a17;--ink:#f3ece2;--dim:#a99f92;--acc:#e8a33d;--line:#3a332d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:760px;margin:0 auto;padding:40px 20px 80px}h1{font-size:30px;margin:0 0 6px}h2{font-size:19px;margin:34px 0 10px}
.dim{color:var(--dim)}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin-top:18px}
input{width:100%;padding:12px;border-radius:8px;border:1px solid var(--line);background:#0f0d0b;color:var(--ink);font:15px ui-monospace,Menlo,monospace}
button{margin-top:10px;padding:11px 18px;border:0;border-radius:8px;background:var(--acc);color:#1a1206;font-weight:600;font-size:15px;cursor:pointer}
#out{margin-top:14px;word-break:break-all}#out a{color:var(--acc);font-weight:600}.err{color:#ff8f7a}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line)}
td.n,th.n{text-align:right}code{font-family:ui-monospace,Menlo,monospace;font-size:13px}ul{padding-left:20px}li{margin:4px 0}
.stat{display:flex;gap:28px;flex-wrap:wrap}.stat b{display:block;font-size:22px}
</style></head><body><main>
<p class=dim><a href="/coin/" style="color:var(--dim)">Shbeeb Coin pool</a></p>
<h1>Invite contest</h1>
<p class=dim>Bring real people to the Shbeeb Coin Discord and earn SHBC. Runs ${d(START)} to ${d(END)}.</p>
<div class="card stat"><div><b id=left>…</b><span class=dim>SHBC left in the pool</span></div><div><b>${r.PER_REF} SHBC</b><span class=dim>per person you bring</span></div><div><b>+${r.MINER_BONUS} SHBC</b><span class=dim>if they mine at the pool</span></div></div>
<div class=card><label for=a><b>Your SHBC address</b></label><p class=dim style="margin:4px 0 10px">Rewards are paid here. Get one from the <a href="https://shbeebcoin.com/get-wallet" style="color:var(--acc)">wallet page</a>.</p>
<input id=a placeholder="shb1…" autocomplete=off spellcheck=false><button id=go>Get my invite link</button><div id=out></div></div>
<h2>Rules</h2><ul>
<li>Each address gets one invite link. Share it with people who want to join.</li>
<li>A person counts if their Discord account is at least ${r.MIN_AGE_DAYS} days old, they were never in the server before, and they stay at least ${r.STAY_DAYS} days.</li>
<li>Each counted person earns your address ${r.PER_REF} SHBC. If they register their mining address with <code>/contest-mining</code> in Discord and mine at the Shbeeb Coin pool, you get ${r.MINER_BONUS} SHBC more.</li>
<li>At most ${r.MAX_REFS} people per address. Rewards stop when the ${r.POOL_SHBC.toLocaleString('en-US')} SHBC pool is used up, in the order people were counted.</li>
<li>No spamming other servers, DMs or social media with your link: that disqualifies the address. Fake or bought accounts are removed.</li>
<li>Rewards are reviewed and paid by hand after the contest ends. SHBC is experimental and has no promised value.</li>
</ul>
<h2>Leaderboard</h2><div class=card style="padding:6px 14px"><table><thead><tr><th>Address</th><th class=n>Counted</th><th class=n>Miners</th><th class=n>Pending</th><th class=n>SHBC</th></tr></thead><tbody id=b><tr><td colspan=5 class=dim>Loading…</td></tr></tbody></table></div>
</main><script>
const $=s=>document.querySelector(s),esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function board(){const d=await (await fetch('/coin/invite/api/board')).json();$('#left').textContent=d.remaining.toLocaleString('en-US');
$('#b').innerHTML=d.board.length?d.board.map(b=>'<tr><td><code>'+esc(b.address.slice(0,10)+'…'+b.address.slice(-6))+'</code></td><td class=n>'+b.refs+'</td><td class=n>'+b.miners+'</td><td class=n>'+(b.pending||0)+'</td><td class=n>'+b.shbc+'</td></tr>').join(''):'<tr><td colspan=5 class=dim>Nobody yet.</td></tr>';
if(!d.active){$('#go').disabled=true;$('#out').innerHTML='<span class=dim>'+(Date.now()<d.start?'The contest has not started yet.':'The contest has ended.')+'</span>'}}
$('#go').onclick=async()=>{$('#out').textContent='…';try{const r=await fetch('/coin/invite/api/invite',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({address:$('#a').value})});const d=await r.json();
$('#out').innerHTML=r.ok?'Your link: <a href="'+esc(d.link)+'" target=_blank rel=noopener>'+esc(d.link)+'</a><br><span class=dim>Same address, same link. Bookmark this page to check the leaderboard.</span>':'<span class=err>'+esc(d.error)+'</span>'}catch(e){$('#out').innerHTML='<span class=err>Could not reach the server.</span>'}};
board();setInterval(board,60000);
</script></body></html>`;
}

module.exports = { createContest, RULES };

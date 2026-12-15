// Shbeeb Coin Discord bot: sets up the server (setup.js), keeps live network channels current, answers slash
// commands about the chain, hands out self-assign roles, and helps moderate (AutoMod rules, mod log, /purge).
// Env (from .env via systemd): DISCORD_TOKEN, GUILD_ID, COIN_API (default https://shbeebcoin.com), SITE_URL.
const {
  Client, GatewayIntentBits, Events, EmbedBuilder, PermissionFlagsBits, SlashCommandBuilder, MessageFlags,
} = require('discord.js');
const { SITE, POOL, LINKS } = require('./layout');
const { setup, ensureAutoMod } = require('./setup');
const { createAsk } = require('./ai');
const ai = createAsk({ dir: __dirname });
const { createContest, RULES } = require('./contest');

const API = (process.env.COIN_API || 'https://shbeebcoin.com').replace(/\/$/, '');
const GUILD_ID = process.env.GUILD_ID;
const COIN = 100_000_000n;
const ORANGE = 0xe8a33d;

async function api(path) {
  const r = await fetch(API + path, { signal: AbortSignal.timeout(10_000) });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}
const shbc = units => {
  const v = BigInt(units), whole = v / COIN, frac = (v % COIN).toString().padStart(8, '0').replace(/0+$/, '');
  return `${whole.toLocaleString('en-US')}${frac ? '.' + frac : ''} SHBC`;
};
const hashrate = h => {
  const u = ['H/s', 'kH/s', 'MH/s', 'GH/s', 'TH/s']; let i = 0;
  while (h >= 1000 && i < u.length - 1) { h /= 1000; i++; }
  return `${h.toFixed(2)} ${u[i]}`;
};
const ago = t => { const s = Math.max(0, Math.round(Date.now() / 1000 - t)); return s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`; };
const short = a => a ? `${a.slice(0, 12)}…${a.slice(-6)}` : 'unknown';

function statusEmbed(s) {
  const t = s.training, e = new EmbedBuilder().setColor(ORANGE).setTitle('Shbeeb Coin network')
    .setURL(SITE + '/').setTimestamp(new Date((s.updated || Date.now() / 1000) * 1000))
    .addFields(
      { name: 'Height', value: s.height.toLocaleString('en-US'), inline: true },
      { name: 'Last block', value: ago(s.tip_time), inline: true },
      { name: 'Network hashrate', value: hashrate(s.guesses_per_s || 0), inline: true },
      { name: 'Difficulty', value: (s.difficulty || 0).toPrecision(4), inline: true },
      { name: 'Seed node peers', value: String(s.peers ?? '?'), inline: true },
      { name: 'Mempool', value: s.mempool ? `${s.mempool.txs} tx` : '?', inline: true },
    );
  if (t) {
    const sch = t.schedule || {};
    e.addFields(
      { name: 'Training round', value: `${t.round} (blocks ${t.first_height}–${t.first_height + t.length - 1})`, inline: true },
      { name: 'This round', value: `${t.commits} committed, ${t.accepted} accepted`, inline: true },
      { name: 'Model stage', value: `${sch.name || '?'} (${sch.scored_rounds ?? 0} scored rounds)`, inline: true },
    );
  }
  return e.setFooter({ text: 'SHBC is experimental and has no promised value.' });
}

const commands = [
  new SlashCommandBuilder().setName('network').setDescription('Current height, hashrate, difficulty and training round'),
  new SlashCommandBuilder().setName('block').setDescription('Look up a block').addIntegerOption(o => o.setName('height').setDescription('Block height (default: latest)').setMinValue(0)),
  new SlashCommandBuilder().setName('address').setDescription('Balance of an SHBC address').addStringOption(o => o.setName('address').setDescription('shb1… address').setRequired(true).setMaxLength(100)),
  new SlashCommandBuilder().setName('training').setDescription('The current proof-of-training round and model schedule'),
  new SlashCommandBuilder().setName('mine').setDescription('How to start mining SHBC'),
  new SlashCommandBuilder().setName('links').setDescription('Website, explorer, downloads, wallet, pool and source code'),
  new SlashCommandBuilder().setName('ask').setDescription('Ask anything about Shbeeb Coin, Shbeeb AI or Shbeeb Pool')
    .addStringOption(o => o.setName('question').setDescription('Your question').setRequired(true).setMaxLength(500)),
  new SlashCommandBuilder().setName('contest-mining').setDescription('Invite contest: register the SHBC address you mine to at the pool')
    .addStringOption(o => o.setName('address').setDescription('shb1… address your miner pays to').setRequired(true).setMaxLength(100)),
  new SlashCommandBuilder().setName('contest-payouts').setDescription('Invite contest: what each address has earned so far (admins)')
    .setDefaultMemberPermissions(PermissionFlagsBits.Administrator),
  new SlashCommandBuilder().setName('purge').setDescription('Delete recent messages in this channel (moderators)')
    .addIntegerOption(o => o.setName('count').setDescription('How many (1–100)').setRequired(true).setMinValue(1).setMaxValue(100))
    .setDefaultMemberPermissions(PermissionFlagsBits.ManageMessages),
  new SlashCommandBuilder().setName('slowmode').setDescription('Set slowmode in this channel (moderators)')
    .addIntegerOption(o => o.setName('seconds').setDescription('0 turns it off').setRequired(true).setMinValue(0).setMaxValue(21600))
    .setDefaultMemberPermissions(PermissionFlagsBits.ManageChannels),
  new SlashCommandBuilder().setName('announce').setDescription('Post in #announcements (moderators)')
    .addStringOption(o => o.setName('text').setDescription('The announcement').setRequired(true).setMaxLength(1900))
    .addBooleanOption(o => o.setName('ping').setDescription('Ping the Announcements role'))
    .setDefaultMemberPermissions(PermissionFlagsBits.ManageGuild),
  new SlashCommandBuilder().setName('setup').setDescription('Re-run server setup: fills in missing channels, roles and posts (admins)')
    .setDefaultMemberPermissions(PermissionFlagsBits.Administrator),
].map(c => c.toJSON());

const client = new Client({ intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildMembers, GatewayIntentBits.GuildModeration, GatewayIntentBits.AutoModerationExecution, GatewayIntentBits.GuildMessages, GatewayIntentBits.MessageContent] });
let ids = null;   // channel and role ids from setup()
const contest = createContest({ client, guildId: GUILD_ID, modlog: (...a) => modlog(...a) });

async function modlog(guild, text) {
  try { const ch = ids && guild.channels.cache.get(ids.channels.modlog); if (ch) await ch.send({ content: text, allowedMentions: { parse: [] } }); }
  catch (err) { console.error('modlog:', err.message); }
}

// Live channels: one stats message edited every minute; one post per new block; one post per training round.
let lastHeight = null, lastRound = null, statsMsgId = null;
async function tick(guild) {
  let s;
  try { s = (await api('/api/status')).main; } catch (err) { console.error('status:', err.message); return; }
  if (!s) return;
  const stats = guild.channels.cache.get(ids.channels.stats);
  if (stats) {
    try {
      if (!statsMsgId) {
        const mine = (await stats.messages.fetch({ limit: 20 })).find(m => m.author.id === client.user.id);
        statsMsgId = mine?.id || (await stats.send({ embeds: [statusEmbed(s)] })).id;
      }
      await stats.messages.edit(statsMsgId, { embeds: [statusEmbed(s)] });
    } catch (err) { console.error('stats:', err.message); statsMsgId = null; }
  }
  if (lastHeight === null) lastHeight = s.height;
  if (s.height > lastHeight) {
    try {
      const chain = await api('/api/chain'), blocks = guild.channels.cache.get(ids.channels.blocks);
      const fresh = chain.blocks.filter(b => b.height > lastHeight).sort((a, b) => a.height - b.height).slice(-10);
      for (const b of fresh) await blocks?.send({ content: `⛏️ Block **${b.height.toLocaleString('en-US')}** — paid to \`${short(b.paid_to)}\`, ${b.txs} tx — <${SITE}/block/${b.height}>`, allowedMentions: { parse: [] } });
      lastHeight = s.height;
    } catch (err) { console.error('blocks:', err.message); }
  }
  const t = s.training;
  if (t) {
    if (lastRound === null) lastRound = t.round;
    if (t.round > lastRound) {
      try {
        const ch = guild.channels.cache.get(ids.channels.training);
        await ch?.send({ content: `🧠 Training round **${t.round}** started at block ${t.first_height.toLocaleString('en-US')} (stage: ${t.schedule?.name || '?'}, ${t.schedule?.scored_rounds ?? 0} scored rounds so far). Round ${lastRound} results: <${SITE}/round/${lastRound}>`, allowedMentions: { parse: [] } });
        lastRound = t.round;
      } catch (err) { console.error('training:', err.message); }
    }
  }
}

// The bot's avatar is the Shbeeb Coin mark (avatar.png). Set it once per version of the file: Discord rate-limits
// avatar changes, so the file's hash is remembered in .avatar-set.
async function ensureAvatar() {
  const fs = require('fs'), crypto = require('crypto'), file = __dirname + '/avatar.png', mark = __dirname + '/.avatar-set';
  if (!fs.existsSync(file)) return;
  const hash = crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
  if (client.user.avatar && fs.existsSync(mark) && fs.readFileSync(mark, 'utf8').trim() === hash) return;
  try { await client.user.setAvatar(file); fs.writeFileSync(mark, hash + '\n'); console.log('avatar set'); }
  catch (err) { console.error('avatar:', err.message); }
}

client.once(Events.ClientReady, async () => {
  console.log(`logged in as ${client.user.tag}`);
  await ensureAvatar();
  const guild = await client.guilds.fetch(GUILD_ID);
  await guild.channels.fetch(); await guild.roles.fetch();
  ids = await setup(guild, client.user.id);
  try { await ensureAutoMod(guild, ids); } catch (err) { console.error('automod:', err.message); }
  await guild.commands.set(commands);
  console.log('setup done; commands registered');
  await contest.init(guild, ids.channels.welcome).catch(err => console.error('contest init:', err.message));
  await tick(guild);
  setInterval(() => tick(guild).catch(err => console.error('tick:', err.message)), 60_000);
});

client.on(Events.InteractionCreate, async i => {
  try {
    if (i.isButton() && i.customId.startsWith('role:')) {
      const roleId = ids?.roles[i.customId.slice(5)];
      if (!roleId) return i.reply({ content: 'That role is not set up yet.', flags: MessageFlags.Ephemeral });
      const has = i.member.roles.cache.has(roleId);
      await (has ? i.member.roles.remove(roleId) : i.member.roles.add(roleId));
      return i.reply({ content: has ? `Removed <@&${roleId}>.` : `Added <@&${roleId}>.`, flags: MessageFlags.Ephemeral, allowedMentions: { parse: [] } });
    }
    if (!i.isChatInputCommand()) return;
    const c = i.commandName;
    if (c === 'network' || c === 'training') {
      await i.deferReply();
      const s = (await api('/api/status')).main;
      if (c === 'network') return i.editReply({ embeds: [statusEmbed(s)] });
      const t = s.training, sch = t.schedule || {}, rule = t.rule || {};
      const e = new EmbedBuilder().setColor(0x9b6be8).setTitle(`Training round ${t.round}`).setURL(`${SITE}/round/${t.round}`)
        .setDescription(`Blocks ${t.first_height}–${t.first_height + t.length - 1}. Trainers commit in the first half of a round and check each other's work in the second. A commit needs at least one other trainer to check it, and a 10 SHBC deposit that comes back after good rounds.`)
        .addFields(
          { name: 'This round', value: `${t.commits} committed, ${t.accepted} accepted`, inline: true },
          { name: 'Model stage', value: `${sch.name || '?'}`, inline: true },
          { name: 'Scored rounds', value: `${sch.scored_rounds ?? 0} (best score ${sch.best_score ?? '?'})`, inline: true },
          { name: 'Upcoming', value: `tok-t1 transformer from block ${(rule.transformer_height ?? 4800).toLocaleString('en-US')}; tok-t2 (~126M weights) from block ${(rule.tokt2_height ?? 6000).toLocaleString('en-US')}. Each starts only once the stage before it stops improving.` },
        );
      return i.editReply({ embeds: [e] });
    }
    if (c === 'block') {
      await i.deferReply();
      const chain = await api('/api/chain'), h = i.options.getInteger('height') ?? chain.height;
      const b = chain.blocks.find(x => x.height === h);
      if (!b) return i.editReply(`Block ${h} is not in the recent list; see <${SITE}/block/${h}>`);
      return i.editReply({ embeds: [new EmbedBuilder().setColor(ORANGE).setTitle(`Block ${b.height.toLocaleString('en-US')}`).setURL(`${SITE}/block/${b.height}`)
        .addFields(
          { name: 'Found', value: `<t:${b.time}:R>`, inline: true },
          { name: 'Transactions', value: String(b.txs), inline: true },
          { name: 'Size', value: `${b.size} bytes`, inline: true },
          { name: 'Paid to', value: `\`${b.paid_to || 'unknown'}\`` },
          { name: 'Hash', value: `\`${b.hash}\`` },
        )] });
    }
    if (c === 'address') {
      const a = i.options.getString('address').trim();
      if (!/^shb1[02-9ac-hj-np-z]{8,90}$/.test(a)) return i.reply({ content: 'That doesn\'t look like an SHBC address (they start with shb1).', flags: MessageFlags.Ephemeral });
      await i.deferReply();
      const r = await api(`/api/address/${a}`);
      return i.editReply({ embeds: [new EmbedBuilder().setColor(ORANGE).setTitle('Address').setURL(`${SITE}/address/${a}`).setDescription(`\`${a}\``)
        .addFields({ name: 'Balance', value: shbc(r.balance), inline: true }, { name: 'Unspent outputs', value: String(r.utxos?.length ?? 0), inline: true })] });
    }
    if (c === 'mine') {
      return i.reply({ embeds: [new EmbedBuilder().setColor(0x4f8fe8).setTitle('Start mining SHBC').setURL(`${SITE}/mine`).setDescription([
        `**Solo:** download the package for your OS from ${SITE}/mine (or GitHub releases), run its install script, then start the GPU miner with the command it prints. Your node keeps the coins you mine.`,
        `**Pool:** point a miner at the Shbeeb Coin pool for steadier payouts: ${POOL}`,
        'Works on NVIDIA, AMD and Intel GPUs. Questions go in <#' + ids.channels.mining + '>.',
      ].join('\n\n'))] });
    }
    if (c === 'contest-mining') {
      const a = i.options.getString('address').trim().toLowerCase();
      if (!/^shb1[02-9ac-hj-np-z]{8,90}$/.test(a)) return i.reply({ content: 'That doesn\'t look like an SHBC address (they start with shb1).', flags: MessageFlags.Ephemeral });
      const err = contest.setMiner(i.user.id, a);
      return i.reply({ content: err || `Registered \`${a}\`. Once your miner sends shares to the Shbeeb Coin pool with this address, the person who invited you gets the miner bonus.`, flags: MessageFlags.Ephemeral });
    }
    if (c === 'contest-payouts') {
      const s = contest.standings();
      const lines = s.board.filter(b => b.shbc > 0).map(b => `\`${b.address}\` ${b.shbc} SHBC (${b.refs} counted, ${b.miners} miners)`);
      const text = `**Owed so far** (${RULES.POOL_SHBC - s.remaining} of ${RULES.POOL_SHBC} SHBC):\n${lines.join('\n') || 'nothing yet'}`;
      return i.reply({ content: text.slice(0, 1990), flags: MessageFlags.Ephemeral });
    }
    if (c === 'links') return i.reply({ content: LINKS, allowedMentions: { parse: [] } });
    if (c === 'ask') {
      const q = i.options.getString('question');
      await i.deferReply();
      const a = await ai.ask(q, { userId: i.user.id });
      return i.editReply({ content: `> ${q.replace(/\n/g, ' ').slice(0, 300)}\n${a.text}`, allowedMentions: { parse: [] } });
    }
    if (c === 'purge') {
      const n = i.options.getInteger('count');
      const gone = await i.channel.bulkDelete(n, true);
      await modlog(i.guild, `🧹 ${i.user} deleted ${gone.size} messages in ${i.channel}`);
      return i.reply({ content: `Deleted ${gone.size} messages (Discord can't bulk-delete messages older than 14 days).`, flags: MessageFlags.Ephemeral });
    }
    if (c === 'slowmode') {
      const sec = i.options.getInteger('seconds');
      await i.channel.setRateLimitPerUser(sec, `by ${i.user.tag}`);
      await modlog(i.guild, `🐢 ${i.user} set slowmode in ${i.channel} to ${sec}s`);
      return i.reply({ content: sec ? `Slowmode is ${sec}s.` : 'Slowmode is off.', flags: MessageFlags.Ephemeral });
    }
    if (c === 'announce') {
      const ch = i.guild.channels.cache.get(ids.channels.announcements), ping = i.options.getBoolean('ping');
      await ch.send({ content: (ping ? `<@&${ids.roles.ping}>\n` : '') + i.options.getString('text'), allowedMentions: { roles: ping ? [ids.roles.ping] : [] } });
      await modlog(i.guild, `📣 ${i.user} posted an announcement${ping ? ' (with ping)' : ''}`);
      return i.reply({ content: `Posted in ${ch}.`, flags: MessageFlags.Ephemeral });
    }
    if (c === 'setup') {
      await i.deferReply({ flags: MessageFlags.Ephemeral });
      ids = await setup(i.guild, client.user.id);
      await ensureAutoMod(i.guild, ids);
      await i.guild.commands.set(commands);
      return i.editReply('Setup is up to date.');
    }
  } catch (err) {
    console.error(`interaction ${i.commandName || i.customId}:`, err);
    const msg = { content: `Something went wrong: ${String(err.message).slice(0, 200)}`, flags: MessageFlags.Ephemeral };
    if (i.deferred || i.replied) await i.editReply(msg).catch(() => {}); else await i.reply(msg).catch(() => {});
  }
});

// Answers: anywhere when the bot is @mentioned, and in the help channels for every message that looks like a question
// for help (no mention needed). Reading help-channel messages needs the Message Content intent (on in the portal).
const HELP = ['mining', 'trainingHelp', 'wallet'];
const looksLikeHelp = t => t.length >= 12 && /[a-z]{3}/i.test(t) && !/^(thanks?|thank you|ty|ok(ay)?|lol|nice|cool|got it|works now)\b/i.test(t);
client.on(Events.MessageCreate, async m => {
  if (m.author.bot || !m.guild || !client.user || !ids) return;
  // Only a typed @mention counts: Discord also lists the bot when someone just hits Reply on one of its messages
  // (e.g. answering a notice posted through the bot), and those aren't questions for it.
  const mentioned = new RegExp(`<@!?${client.user.id}>`).test(m.content);
  const inHelp = HELP.some(k => ids.channels[k] === m.channelId);
  if (!mentioned && !inHelp) return;
  const q = m.content.replace(new RegExp(`<@!?${client.user.id}>`, 'g'), '').trim();
  if (!mentioned) {
    // in help channels, stay out of people's conversations: skip replies to other members, staff, and chit-chat
    if (!looksLikeHelp(q) || m.member?.roles.cache.has(ids.roles.mod)) return;
    if (m.reference?.messageId) {
      const to = await m.fetchReference().catch(() => null);
      if (to && to.author.id !== client.user.id) return;
    }
  }
  if (!q) return m.reply({ content: 'Ask me anything about Shbeeb Coin, Shbeeb AI or Shbeeb Pool, e.g. `@Shbeeb Coin Bot how do I start mining?`', allowedMentions: { repliedUser: false } });
  try {
    await m.channel.sendTyping();
    const a = await ai.ask(q.slice(0, 500), { userId: m.author.id });
    if (a.ephemeral && !mentioned) return;   // rate-limited in a help channel: stay quiet rather than nag
    const note = inHelp && !mentioned ? '\n-# I\'m the server\'s AI helper and can be wrong; a human can correct me.' : '';
    await m.reply({ content: (a.text + note).slice(0, 2000), allowedMentions: { parse: [], repliedUser: false } });
  } catch (err) {
    console.error('ask:', err.message);
    if (mentioned) await m.reply({ content: 'Sorry, I couldn\'t answer that just now.', allowedMentions: { repliedUser: false } }).catch(() => {});
  }
});

client.on(Events.GuildMemberAdd, async m => {
  await contest.onJoin(m).catch(err => console.error('contest join:', err.message));
  const age = Math.round((Date.now() - m.user.createdTimestamp) / 86_400_000);
  await modlog(m.guild, `➕ ${m.user} (${m.user.tag}) joined; account is ${age} day${age === 1 ? '' : 's'} old${age < 3 ? ' ⚠️ new account' : ''}`);
});
client.on(Events.GuildMemberRemove, m => contest.onLeave(m) || modlog(m.guild, `➖ ${m.user?.tag || m.id} left`));
client.on(Events.GuildBanAdd, b => modlog(b.guild, `🔨 ${b.user.tag} was banned${b.reason ? `: ${b.reason}` : ''}`));
client.on(Events.AutoModerationActionExecution, a => {
  if (a.action.type !== 1) return;   // log once per hit (the block-message action), not once per action
  return modlog(a.guild, `🛡️ AutoMod blocked a message from <@${a.userId}> in <#${a.channelId}> (matched \`${a.matchedKeyword || a.matchedContent || 'rule'}\`)`);
});

process.on('unhandledRejection', err => console.error('unhandled:', err));
if (!process.env.DISCORD_TOKEN || !GUILD_ID) { console.error('DISCORD_TOKEN and GUILD_ID must be set'); process.exit(1); }
client.login(process.env.DISCORD_TOKEN);

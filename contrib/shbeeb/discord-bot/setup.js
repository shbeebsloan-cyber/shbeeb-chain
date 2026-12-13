// Makes the server match layout.js. Safe to run any number of times: it finds things by name, creates what's
// missing, fixes permissions and posts, and never deletes channels or roles (except the empty default
// "Text Channels" category once #general has moved out of it).
const {
  ChannelType, PermissionFlagsBits: P, ActionRowBuilder, ButtonBuilder, ButtonStyle,
  AutoModerationRuleTriggerType: T, AutoModerationActionType: A, AutoModerationRuleEventType: E,
} = require('discord.js');
const { ROLES, CATEGORIES, WELCOME, RULES, LINKS } = require('./layout');

const READ_ONLY_DENY = [P.SendMessages, P.SendMessagesInThreads, P.CreatePublicThreads, P.CreatePrivateThreads];
const POST = [P.ViewChannel, P.SendMessages, P.EmbedLinks, P.ReadMessageHistory, P.ManageMessages];

async function ensureRole(guild, spec) {
  let role = guild.roles.cache.find(r => r.name === spec.name && !r.managed);
  const want = { name: spec.name, colors: { primaryColor: spec.color }, hoist: !!spec.hoist, mentionable: !!spec.mentionable };
  if (!role) role = await guild.roles.create({ ...want, permissions: spec.staff ? [P.ManageMessages, P.ModerateMembers, P.KickMembers, P.ManageThreads] : [], reason: 'Shbeeb Coin server setup' });
  else if ((role.colors?.primaryColor ?? role.color) !== spec.color || role.hoist !== want.hoist || role.mentionable !== want.mentionable) await role.edit(want);
  return role;
}

function overwrites(guild, spec, modId, botId) {
  const o = [];
  if (spec.staffOnly) o.push({ id: guild.roles.everyone.id, deny: [P.ViewChannel] }, { id: modId, allow: [P.ViewChannel, P.SendMessages, P.ReadMessageHistory] });
  else if (spec.readOnly) o.push({ id: guild.roles.everyone.id, deny: READ_ONLY_DENY }, { id: modId, allow: [P.SendMessages] });
  o.push({ id: guild.members.me ?? botId, allow: POST });   // the member object, so it isn't taken for a role id
  return o;
}

async function ensureChannel(guild, spec, parent, modId, botId) {
  let ch = guild.channels.cache.find(c => c.type === ChannelType.GuildText && c.name === spec.name);
  const opts = { name: spec.name, topic: spec.topic, parent: parent.id, permissionOverwrites: overwrites(guild, spec, modId, botId) };
  if (!ch) return guild.channels.create({ ...opts, type: ChannelType.GuildText, reason: 'Shbeeb Coin server setup' });
  // Discord allows only 2 name/topic edits per channel per 10 minutes, so touch only what differs.
  if (ch.topic !== spec.topic || ch.parentId !== parent.id) await ch.edit({ topic: spec.topic, parent: parent.id, lockPermissions: false, reason: 'Shbeeb Coin server setup' });
  if (!sameOverwrites(ch, opts.permissionOverwrites)) await ch.permissionOverwrites.set(opts.permissionOverwrites, 'Shbeeb Coin server setup');
  return ch;
}

const bits = list => list.reduce((a, b) => a | BigInt(b), 0n);
function sameOverwrites(ch, want) {
  const have = ch.permissionOverwrites.cache;
  if (have.size !== want.length) return false;
  return want.every(w => {
    const h = have.get(typeof w.id === 'string' ? w.id : w.id.id);
    return h && h.allow.bitfield === bits(w.allow || []) && h.deny.bitfield === bits(w.deny || []);
  });
}

// One post per channel, owned by the bot: edited in place when the text changes.
async function ensurePost(ch, botId, payload) {
  const mine = (await ch.messages.fetch({ limit: 50 })).filter(m => m.author.id === botId);
  const msg = mine.last();   // the oldest one, so it stays at the top
  if (!msg) return ch.send({ ...payload, allowedMentions: { parse: [] } });
  const same = msg.content === (payload.content || '') && JSON.stringify(msg.components.map(r => r.toJSON())) === JSON.stringify((payload.components || []).map(r => r.toJSON()));
  return same ? msg : msg.edit(payload);
}

function roleButtons() {
  const self = ROLES.filter(r => r.selfAssign), rows = [];
  for (let i = 0; i < self.length; i += 5) {
    rows.push(new ActionRowBuilder().addComponents(self.slice(i, i + 5).map(r =>
      new ButtonBuilder().setCustomId(`role:${r.key}`).setLabel(r.label).setEmoji(r.emoji).setStyle(ButtonStyle.Secondary))));
  }
  const text = ['# Pick your roles', 'Click a button to add the role; click it again to remove it.', '',
    ...self.map(r => `${r.emoji} **${r.label}**: ${r.about}`)].join('\n');
  return { content: text, components: rows };
}

async function setup(guild, botId) {
  const roles = {};
  for (const spec of ROLES) roles[spec.key] = (await ensureRole(guild, spec)).id;

  const channels = {};
  let catPos = 0;
  for (const cat of CATEGORIES) {
    let c = guild.channels.cache.find(x => x.type === ChannelType.GuildCategory && x.name === cat.name);
    const perms = cat.staffOnly ? overwrites(guild, cat, roles.mod, botId) : [];
    if (!c) c = await guild.channels.create({ name: cat.name, type: ChannelType.GuildCategory, permissionOverwrites: perms, reason: 'Shbeeb Coin server setup' });
    else if (cat.staffOnly && !sameOverwrites(c, perms)) await c.permissionOverwrites.set(perms);
    if (c.position !== catPos) await c.setPosition(catPos); catPos++;
    let chPos = 0;
    for (const spec of cat.channels) {
      const ch = await ensureChannel(guild, spec, c, roles.mod, botId);
      if (ch.position !== chPos) await ch.setPosition(chPos); chPos++;
      channels[spec.key] = ch.id;
    }
  }

  // The server's default text category is empty once #general has moved; remove it so the sidebar is clean.
  const oldCat = guild.channels.cache.find(x => x.type === ChannelType.GuildCategory && x.name === 'Text Channels');
  if (oldCat && !guild.channels.cache.some(x => x.parentId === oldCat.id)) await oldCat.delete('Shbeeb Coin setup: empty default category');

  const get = k => guild.channels.cache.get(channels[k]);
  await ensurePost(get('welcome'), botId, { content: WELCOME, components: [] });
  await ensurePost(get('rules'), botId, { content: RULES, components: [] });
  await ensurePost(get('links'), botId, { content: LINKS, components: [] });
  await ensurePost(get('roles'), botId, roleButtons());

  // Show new members the welcome channel and the rules first (system messages go to #general).
  if (guild.systemChannelId !== channels.general) await guild.setSystemChannel(channels.general).catch(() => {});
  return { roles, channels };
}

const SCAM_WORDS = [
  'free nitro', 'nitro gift', 'claim your airdrop', 'airdrop claim', 'claim airdrop', 'validate your wallet',
  'wallet validation', 'sync your wallet', 'rectify your wallet', 'dm me for support', 'dm for support',
  'dm me for help', 'support team will dm', 'guaranteed profit', 'guaranteed returns', 'double your coins',
  'pump group', 'send me your seed', 'send your seed phrase', 'share your seed phrase', 'share your recovery phrase',
  'enter your seed phrase', 'enter your recovery phrase',
];
const INVITE = '(discord\\.gg|discord(app)?\\.com/invite)/[a-z0-9-]+';

async function ensureAutoMod(guild, ids) {
  const existing = await guild.autoModerationRules.fetch();
  const alert = { type: A.SendAlertMessage, metadata: { channel: ids.channels.modlog } };
  const block = msg => ({ type: A.BlockMessage, metadata: { customMessage: msg } });
  const want = [
    { name: 'Shbeeb: scam phrases and invite links', triggerType: T.Keyword,
      triggerMetadata: { keywordFilter: SCAM_WORDS, regexPatterns: [INVITE] },
      actions: [block('Blocked: that looks like a scam phrase or an invite link. Ask a moderator if it was a mistake.'), alert] },
    { name: 'Shbeeb: mention spam', triggerType: T.MentionSpam, triggerMetadata: { mentionTotalLimit: 6, mentionRaidProtectionEnabled: true },
      actions: [block('Blocked: too many mentions in one message.'), alert, { type: A.Timeout, metadata: { durationSeconds: 600 } }] },
    { name: 'Shbeeb: spam', triggerType: T.Spam, triggerMetadata: {}, actions: [block('Blocked: this looks like spam.'), alert] },
    { name: 'Shbeeb: slurs and sexual content', triggerType: T.KeywordPreset, triggerMetadata: { presets: [2, 3] },
      actions: [block('Blocked by the server\'s content filter.'), alert] },
  ];
  for (const r of want) {
    const body = { ...r, eventType: E.MessageSend, enabled: true, exemptRoles: [ids.roles.mod], reason: 'Shbeeb Coin server setup' };
    const old = existing.find(x => x.name === r.name) || existing.find(x => x.triggerType === r.triggerType && r.triggerType !== T.Keyword);
    if (old) await old.edit(body); else await guild.autoModerationRules.create(body);
  }
}

module.exports = { setup, ensureAutoMod };

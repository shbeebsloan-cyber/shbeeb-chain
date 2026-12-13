// What the Shbeeb Coin Discord server should look like. setup.js makes the server match this, and running it
// again only fills in what's missing (it never deletes a channel or role it didn't make).

const SITE = process.env.SITE_URL || 'https://shbeebcoin.com';
const POOL = 'https://shbeebpool.com/coin/';
const GITHUB = 'https://github.com/shbeebsloan-cyber/shbeeb-chain';

const ROLES = [
  { key: 'mod', name: 'Moderator', color: 0xe8a33d, hoist: true, mentionable: false, staff: true },
  { key: 'miner', name: 'Miner', color: 0x4f8fe8, selfAssign: true, emoji: '⛏️', label: 'Miner', about: 'you mine SHBC' },
  { key: 'trainer', name: 'Trainer', color: 0x9b6be8, selfAssign: true, emoji: '🧠', label: 'Trainer', about: 'you train the network\'s AI model' },
  { key: 'node', name: 'Node Runner', color: 0x3fb27f, selfAssign: true, emoji: '🖥️', label: 'Node runner', about: 'you run a full node' },
  { key: 'dev', name: 'Developer', color: 0x8a8f98, selfAssign: true, emoji: '🛠️', label: 'Developer', about: 'you build on Shbeeb Chain' },
  { key: 'ping', name: 'Announcements', color: 0, selfAssign: true, mentionable: true, emoji: '📣', label: 'Announcement pings', about: 'get pinged for upgrades you must install' },
];

// readOnly: everyone can read, only staff and the bot can post. staffOnly: hidden from everyone but staff.
const CATEGORIES = [
  { name: 'START HERE', channels: [
    { key: 'welcome', name: 'welcome', topic: 'What Shbeeb Coin is and how to get started.', readOnly: true },
    { key: 'rules', name: 'rules', topic: 'Server rules.', readOnly: true },
    { key: 'announcements', name: 'announcements', topic: 'Upgrades and news. Node upgrades posted here must be installed before their block.', readOnly: true },
    { key: 'roles', name: 'roles', topic: 'Pick your roles.', readOnly: true },
    { key: 'links', name: 'links', topic: 'Website, explorer, downloads, wallet, pool, source code.', readOnly: true },
  ] },
  { name: 'NETWORK', channels: [
    { key: 'stats', name: 'network-stats', topic: 'Live network numbers, updated every minute.', readOnly: true },
    { key: 'blocks', name: 'blocks', topic: 'Every new block, as it is found.', readOnly: true },
    { key: 'training', name: 'training', topic: 'Proof-of-training rounds: commits, accepted work, the model schedule.', readOnly: true },
  ] },
  { name: 'COMMUNITY', channels: [
    { key: 'general', name: 'general', topic: 'Talk about Shbeeb Coin.' },
    { key: 'mining', name: 'mining-help', topic: 'GPU miner, pool and solo mining questions. The AI helper answers right away; people here can too.' },
    { key: 'trainingHelp', name: 'training-help', topic: 'Running the trainer: deposits, tickets, rounds. The AI helper answers right away; people here can too.' },
    { key: 'wallet', name: 'wallet-help', topic: 'Shbeeb Wallet and swaps. The AI helper answers right away. Nobody here will ever ask for your recovery phrase.' },
    { key: 'devchat', name: 'dev', topic: 'Code, the protocol, DESIGN.md, pull requests.' },
    { key: 'offtopic', name: 'off-topic', topic: 'Anything else.' },
  ] },
  { name: 'STAFF', staffOnly: true, channels: [
    { key: 'modlog', name: 'mod-log', topic: 'Joins, leaves, bans, AutoMod hits.', staffOnly: true },
  ] },
];

const WELCOME = [
  '# Welcome to Shbeeb Coin',
  'Shbeeb Coin (SHBC) is an experimental proof-of-work coin, forked from Bitcoin Core. Two things make it different:',
  '- **ShbeebHash**, a GPU-friendly proof of work, so ordinary graphics cards can mine.',
  '- **Proof of training**: when trainers\' work is accepted, 25% of each block reward pays the people who train the network\'s own AI model. Every node checks the training work, and the model grows on a fixed schedule written into the rules.',
  '',
  '**Get started**',
  `1. Download the node and miner: <${SITE}/mine>`,
  `2. Or mine through the pool: <${POOL}>`,
  '3. Pick your roles in <#roles>. Questions? Ask in a help channel, use `/ask`, or @mention the bot: the AI helper knows Shbeeb Coin, Shbeeb AI and Shbeeb Pool.',
  '',
  'SHBC is experimental, not security-reviewed, and has no promised value. Never buy it expecting a profit.',
].join('\n');

const RULES = [
  '# Rules',
  '1. Be decent. No harassment, hate or threats.',
  '2. No scams. Nobody from this server will DM you first, ask for your recovery phrase or private key, or ask you to "validate" a wallet. Report anyone who does.',
  '3. No price talk meant to pump: no shilling, no "guaranteed returns", no pump groups.',
  '4. No spam, mass mentions or unrelated advertising. Invite links need a moderator\'s OK.',
  '5. Keep help questions in the help channels so answers are easy to find.',
  '6. Moderators can remove messages and time out, kick or ban anyone breaking these rules.',
].join('\n');

const LINKS = [
  '# Links',
  `- **Website and network stats:** <${SITE}/>`,
  `- **Block explorer:** <${SITE}/explorer>`,
  `- **Mining guide and downloads:** <${SITE}/mine>`,
  `- **Training (proof of training):** <${SITE}/training>`,
  `- **Shbeeb Wallet (web):** <${SITE}/wallet/>`,
  `- **Mining pool:** <${POOL}>`,
  `- **Source code and releases:** <${GITHUB}>`,
  `- **API for developers:** <${SITE}/api/>`,
].join('\n');

module.exports = { SITE, POOL, GITHUB, ROLES, CATEGORIES, WELCOME, RULES, LINKS };

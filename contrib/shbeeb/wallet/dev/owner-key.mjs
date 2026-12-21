// Makes one owner key for the wSHBC launch (WRAPPED.md), on this computer, offline.
//   node dev/owner-key.mjs "Key 2"
// It shows a new 12-word recovery phrase ONCE. Write it on paper, press Enter, and the screen is wiped; then it shows only
// the public parts, which are safe to share:
//   - the Base address, to add as an owner of the 2-of-3 Safe
//   - the SHBC public key, for the 2-of-3 cold address that holds the bridge's reserve
// The phrase is a normal Shbeeb Wallet / MetaMask phrase: typing it into either one later gives back the same keys.
import readline from 'node:readline/promises';
import { newPhrase, accounts } from '../src/keys.js';
import { hex } from '@scure/base';

const label = process.argv[2] || 'Owner key';
const phrase = newPhrase();
const a = accounts(phrase, 'main');
const wipe = () => process.stdout.write('\x1b[2J\x1b[3J\x1b[H');

wipe();
console.log(`${label}: your new recovery phrase. Write these 12 words on paper, in order. Nobody else should see them.\n`);
phrase.split(' ').forEach((w, i) => console.log(`  ${String(i + 1).padStart(2)}. ${w}`));
console.log('\nThis is the only time it is shown, and it is not saved anywhere.');
const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
await rl.question('\nPress Enter once it is written down (the screen is wiped)… ');
for (;;) {
  const n = Math.floor(Math.random() * 12);
  const w = (await rl.question(`Check: type word number ${n + 1}: `)).trim().toLowerCase();
  if (w === phrase.split(' ')[n]) break;
  console.log('That is not it. Look at your paper again.');
}
rl.close();
wipe();
console.log(`${label}: public parts (safe to share)\n`);
console.log(`  Base address (Safe owner):  ${a.eth.address}`);
console.log(`  SHBC public key (cold):     ${hex.encode(a.shbc.pub)}`);
console.log('\nKeep the paper somewhere safe and offline. Losing two of the three keys locks the reserve for good.');

// SOL transfers built by src/sol.js must match what Solana's own SDK builds, byte for byte.
import test from 'node:test';
import assert from 'node:assert/strict';
import { Keypair, SystemProgram, Transaction, PublicKey } from '@solana/web3.js';
import { base58, base64 } from '@scure/base';
import { accounts } from '../src/keys.js';
import { SolWallet, validSolAddress } from '../src/sol.js';

test('SOL transfer matches @solana/web3.js', () => {
  const acc = accounts('abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about', 'main').sol;
  const to = Keypair.generate().publicKey.toBase58();
  const blockhash = base58.encode(new Uint8Array(32).fill(7));
  const ours = new SolWallet('http://x', acc).signTransfer(to, 1_234_567_890n, blockhash);
  const kp = Keypair.fromSeed(acc.priv);
  assert.equal(kp.publicKey.toBase58(), acc.address);
  const tx = new Transaction({ recentBlockhash: blockhash, feePayer: kp.publicKey })
    .add(SystemProgram.transfer({ fromPubkey: kp.publicKey, toPubkey: new PublicKey(to), lamports: 1_234_567_890 }));
  tx.sign(kp);
  assert.equal(ours, base64.encode(tx.serialize()));
  assert.ok(validSolAddress(to) && !validSolAddress('0xabc'));
  assert.equal(SolWallet.format(1_500_000_000n), '1.5');
});

// Deploys the ShbeebSwap contract once per chain. This spends real coins for gas, so only run it yourself, with a
// key you control and fund for the purpose (it is read from the environment, never stored):
//
//   DEPLOY_KEY=0x… node scripts_deploy.mjs eth            # Ethereum mainnet  (~0.0001–0.002 ETH of gas)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs bnb            # BNB Smart Chain   (~0.0001 BNB)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs pol            # Polygon PoS       (~0.05–0.5 POL)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs usdcpol        # ShbeebTokenSwap (USDC swaps) on Polygon
//   DEPLOY_KEY=0x… node scripts_deploy.mjs usdc           # ShbeebTokenSwap (USDC swaps) on Ethereum
//   DEPLOY_KEY=0x… node scripts_deploy.mjs tron           # TRON              (burns roughly 70–150 TRX of energy)
//   DEPLOY_KEY=0x… WSHBC_OWNER=0x<Safe> WSHBC_MINTER=0x<bridge minter> node scripts_deploy.mjs wshbc
//                                                         # wSHBC token on Base (WRAPPED.md, a few cents of ETH on Base)
//   … add --dry-run to only print the plan, or RPC=https://… to use another node.
//
// The contract has no owner and no admin functions: whoever deploys it gets no control over anyone's swaps.
// Put the printed address in the wallet's Settings (or in DEFAULTS.contracts in src/app.js for everyone).
import { JsonRpcProvider, Wallet, HDNodeWallet, ContractFactory, formatEther } from 'ethers';
import { hex } from '@scure/base';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { ABI as NATIVE_ABI, BYTECODE as NATIVE_BYTECODE } from './src/swapContract.js';
import { ABI as TOKEN_ABI, BYTECODE as TOKEN_BYTECODE } from './src/tokenSwapContract.js';
import { ABI as WSHBC_ABI, BYTECODE as WSHBC_BYTECODE } from './src/wshbcContract.js';
import { isAddress, getAddress } from 'ethers';
import { TronApi, TronWallet } from './src/tron.js';
import { tronAddress, tronFromHex20 } from './src/keys.js';

const RPC = { eth: 'https://ethereum-rpc.publicnode.com', bnb: 'https://bsc-rpc.publicnode.com', pol: 'https://polygon-bor-rpc.publicnode.com', base: 'https://mainnet.base.org', tron: 'https://api.trongrid.io' };
const [target] = process.argv.slice(2).filter(a => !a.startsWith('--'));
// usdc / usdcpol deploy the token swap contract on Ethereum / Polygon; everything else the native one
const token = target === 'usdc' || target === 'usdcpol';
const wshbc = target === 'wshbc';
const chain = { usdc: 'eth', usdcpol: 'pol', wshbc: 'base' }[target] || target;
const ABI = wshbc ? WSHBC_ABI : token ? TOKEN_ABI : NATIVE_ABI, BYTECODE = wshbc ? WSHBC_BYTECODE : token ? TOKEN_BYTECODE : NATIVE_BYTECODE;
// wSHBC: owner = the 2-of-3 Safe, minter = the bridge (node bridge.mjs --addresses). Cap 50,000, minter 20,000/day,
// smallest unwrap 5 wSHBC (8 decimals). The Safe can change all three later.
const WSHBC_ARGS = wshbc ? (() => {
  const o = process.env.WSHBC_OWNER, m = process.env.WSHBC_MINTER;
  if (!isAddress(o || '') || !isAddress(m || '')) { console.error('set WSHBC_OWNER (the Safe) and WSHBC_MINTER (the bridge minter) to 0x addresses'); process.exit(1); }
  const S = 100_000_000n;
  return [getAddress(o), getAddress(m), 50_000n * S, 20_000n * S, 5n * S];
})() : [];
const dry = process.argv.includes('--dry-run');
const key = process.env.DEPLOY_KEY;
if (!RPC[chain] || !key) { console.error('usage: DEPLOY_KEY=0x… node scripts_deploy.mjs eth|bnb|pol|tron|usdc|usdcpol|wshbc [--dry-run]'); process.exit(1); }
const url = process.env.RPC || RPC[chain];

if (chain === 'eth' || chain === 'bnb' || chain === 'pol' || chain === 'base') {
  const provider = new JsonRpcProvider(url);
  const net = await provider.getNetwork();
  const want = { eth: 1n, bnb: 56n, pol: 137n, base: 8453n }[chain];
  if (!process.env.RPC && net.chainId !== want) { console.error(`RPC is on chain ${net.chainId}, expected ${want}.`); process.exit(1); }
  // accept the key with or without 0x, surrounding spaces/quotes, or a 12/24-word recovery phrase (first account,
  // m/44'/60'/0'/0/0, the same one MetaMask and the Shbeeb wallet use). The key itself is never printed.
  const raw = key.trim().replace(/^['"]|['"]$/g, '').trim();
  let w;
  if (/^(0x)?[0-9a-fA-F]{64}$/.test(raw)) w = new Wallet(raw.startsWith('0x') ? raw : '0x' + raw, provider);
  else if (raw.split(/\s+/).length >= 12) {
    try { w = HDNodeWallet.fromPhrase(raw.split(/\s+/).join(' ').toLowerCase()).connect(provider); }
    catch { console.error('That looks like a recovery phrase, but it is not a valid one (check the words and their order).'); process.exit(1); }
  } else {
    const hexChars = (raw.replace(/^0x/, '').match(/[0-9a-fA-F]/g) || []).length;
    console.error(`That is not a private key: expected 64 hex characters (optionally starting with 0x), got ${raw.replace(/^0x/, '').length} characters (${hexChars} of them hex). ` +
      'In MetaMask: account menu > Account details > Show private key. Or paste the 12/24-word recovery phrase instead.');
    process.exit(1);
  }
  const factory = new ContractFactory(ABI, BYTECODE, w);
  const tx = await factory.getDeployTransaction(...WSHBC_ARGS);
  const [gas, fee, bal] = await Promise.all([provider.estimateGas({ ...tx, from: w.address }), provider.getFeeData(), provider.getBalance(w.address)]);
  const cost = gas * (fee.maxFeePerGas ?? fee.gasPrice);
  console.log(`${chain}: deployer ${w.address}, balance ${formatEther(bal)}, gas ${gas}, at most ${formatEther(cost)} ${chain === 'base' ? 'ETH (on Base)' : chain.toUpperCase()}`);
  if (dry) process.exit(0);
  if (bal < cost) { console.error('Not enough balance for gas.'); process.exit(1); }
  if (process.stdin.isTTY && !process.argv.includes('--yes')) {
    const rl = (await import('node:readline/promises')).createInterface({ input: process.stdin, output: process.stdout });
    const ans = (await rl.question(`Deploy from ${w.address}, paying at most ${formatEther(cost)} ${chain === 'base' ? 'ETH (on Base)' : chain.toUpperCase()} in gas? (y/n) `)).trim().toLowerCase();
    rl.close();
    if (ans !== 'y' && ans !== 'yes') { console.log('Cancelled, nothing sent.'); process.exit(0); }
  }
  if (wshbc) console.log(`wSHBC owner (Safe) ${WSHBC_ARGS[0]}, minter ${WSHBC_ARGS[1]}`);
  const c = await factory.deploy(...WSHBC_ARGS);
  console.log('sent', c.deploymentTransaction().hash, '— waiting for it to confirm…');
  await c.waitForDeployment();
  console.log(`${wshbc ? 'wSHBC' : token ? 'ShbeebTokenSwap' : 'ShbeebSwap'} on ${chain}: ${await c.getAddress()} (block ${(await c.deploymentTransaction().wait()).blockNumber})`);
} else {
  const priv = hex.decode(key.replace(/^0x/, ''));
  const owner = tronAddress(secp256k1.getPublicKey(priv, false));
  const w = new TronWallet(new TronApi(url, { apiKey: process.env.TRONGRID_KEY }), { priv, address: owner });
  const bal = await w.balance();
  console.log(`tron: deployer ${owner}, balance ${TronWallet.format(bal)} TRX (the deploy burns roughly 70–150 TRX of energy)`);
  if (dry) process.exit(0);
  if (BigInt(bal) < 150_000_000n) { console.error('Keep at least 150 TRX on the deployer for the energy it burns.'); process.exit(1); }
  const tx = await w.api.post('/wallet/deploycontract', {
    owner_address: owner, visible: true, name: 'ShbeebSwap', abi: JSON.stringify(ABI), bytecode: BYTECODE.replace(/^0x/, ''),
    fee_limit: 1_000_000_000, origin_energy_limit: 10_000_000, consume_user_resource_percent: 100, call_value: 0 });
  const txid = await w.broadcast(tx);
  console.log('sent', txid, '— waiting for it to confirm…');
  const info = await w.wait(txid);
  console.log(`ShbeebSwap on TRON: ${tronFromHex20(hex.decode(info.contract_address.slice(-40)))}`);
}

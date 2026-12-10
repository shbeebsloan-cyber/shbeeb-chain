// Deploys the ShbeebSwap contract once per chain. This spends real coins for gas, so only run it yourself, with a
// key you control and fund for the purpose (it is read from the environment, never stored):
//
//   DEPLOY_KEY=0x… node scripts_deploy.mjs eth            # Ethereum mainnet  (~0.0001–0.002 ETH of gas)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs bnb            # BNB Smart Chain   (~0.0001 BNB)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs pol            # Polygon PoS       (~0.05–0.5 POL)
//   DEPLOY_KEY=0x… node scripts_deploy.mjs tron           # TRON              (burns roughly 70–150 TRX of energy)
//   … add --dry-run to only print the plan, or RPC=https://… to use another node.
//
// The contract has no owner and no admin functions: whoever deploys it gets no control over anyone's swaps.
// Put the printed address in the wallet's Settings (or in DEFAULTS.contracts in src/app.js for everyone).
import { JsonRpcProvider, Wallet, ContractFactory, formatEther } from 'ethers';
import { hex } from '@scure/base';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { ABI, BYTECODE } from './src/swapContract.js';
import { TronApi, TronWallet } from './src/tron.js';
import { tronAddress, tronFromHex20 } from './src/keys.js';

const RPC = { eth: 'https://ethereum-rpc.publicnode.com', bnb: 'https://bsc-rpc.publicnode.com', pol: 'https://polygon-bor-rpc.publicnode.com', tron: 'https://api.trongrid.io' };
const [chain] = process.argv.slice(2).filter(a => !a.startsWith('--'));
const dry = process.argv.includes('--dry-run');
const key = process.env.DEPLOY_KEY;
if (!RPC[chain] || !key) { console.error('usage: DEPLOY_KEY=0x… node scripts_deploy.mjs eth|bnb|pol|tron [--dry-run]'); process.exit(1); }
const url = process.env.RPC || RPC[chain];

if (chain === 'eth' || chain === 'bnb' || chain === 'pol') {
  const provider = new JsonRpcProvider(url);
  const net = await provider.getNetwork();
  const want = { eth: 1n, bnb: 56n, pol: 137n }[chain];
  if (!process.env.RPC && net.chainId !== want) { console.error(`RPC is on chain ${net.chainId}, expected ${want}.`); process.exit(1); }
  const w = new Wallet(key, provider);
  const factory = new ContractFactory(ABI, BYTECODE, w);
  const tx = await factory.getDeployTransaction();
  const [gas, fee, bal] = await Promise.all([provider.estimateGas({ ...tx, from: w.address }), provider.getFeeData(), provider.getBalance(w.address)]);
  const cost = gas * (fee.maxFeePerGas ?? fee.gasPrice);
  console.log(`${chain}: deployer ${w.address}, balance ${formatEther(bal)}, gas ${gas}, at most ${formatEther(cost)} ${chain.toUpperCase()}`);
  if (dry) process.exit(0);
  if (bal < cost) { console.error('Not enough balance for gas.'); process.exit(1); }
  const c = await factory.deploy();
  console.log('sent', c.deploymentTransaction().hash, '— waiting for it to confirm…');
  await c.waitForDeployment();
  console.log(`ShbeebSwap on ${chain}: ${await c.getAddress()}`);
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

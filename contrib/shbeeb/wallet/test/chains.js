// Test helpers: a private regtest Shbeeb chain with the coin site's wallet API in front of it.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { ShbeebApi } from '../src/backends.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '../../../..');
const BIN = process.env.SHBEEB_BIN || path.join(ROOT, 'build/bin');
const API = path.join(ROOT, 'contrib/shbeeb/seed/wallet_api.py');
const PY = process.env.PYTHON || '/usr/local/bin/python3';
export const sleep = ms => new Promise(r => setTimeout(r, ms));

export async function startChain(name, rpcport, p2pport, apiport) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `shbeeb-swap-${name}-`));
  const node = spawn(path.join(BIN, 'shbeebd'), [`-datadir=${dir}`, '-regtest', `-rpcport=${rpcport}`, `-port=${p2pport}`,
    '-listen=0', '-fallbackfee=0.0001', '-printtoconsole=0', '-acceptnonstdtxn=0'], { stdio: 'ignore' });
  const rpc = async (method, ...params) => {
    const cookie = fs.readFileSync(path.join(dir, 'regtest', '.cookie'), 'utf8').trim();
    const r = await fetch(`http://127.0.0.1:${rpcport}/`, { method: 'POST',
      headers: { Authorization: 'Basic ' + Buffer.from(cookie).toString('base64') },
      body: JSON.stringify({ jsonrpc: '1.0', id: 0, method, params }) });
    const j = await r.json();
    if (j.error) throw new Error(`${method}: ${j.error.message}`);
    return j.result;
  };
  for (let i = 0; i < 120; i++) { try { await rpc('getblockcount'); break; } catch { await sleep(500); } }
  await rpc('createwallet', 'w');
  const api = spawn(PY, [API, '--rpcport', String(rpcport), '--datadir', dir, '--chain', 'regtest', '--listen', `127.0.0.1:${apiport}`], { stdio: 'inherit' });
  const backend = new ShbeebApi(`http://127.0.0.1:${apiport}`);
  for (let i = 0; i < 60; i++) { try { await backend.tip(); break; } catch { await sleep(300); } }
  const addr = await rpc('getnewaddress');
  const mine = async (n = 1) => { await rpc('generatetoaddress', n, addr); };
  await mine(200);
  return { name, dir, node, api, rpc, backend, mine, async stop() { try { await rpc('stop'); } catch {} api.kill(); await sleep(1500); fs.rmSync(dir, { recursive: true, force: true }); } };
}

export function memStore() { const m = new Map(); return { get: k => m.get(k), set: (k, v) => m.set(k, JSON.parse(JSON.stringify(v))) }; }


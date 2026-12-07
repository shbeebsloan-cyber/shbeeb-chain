// Keys for every coin from one BIP39 recovery phrase, and the encrypted vault that stores the phrase.
import { generateMnemonic, mnemonicToSeedSync, validateMnemonic } from '@scure/bip39';
import { wordlist } from '@scure/bip39/wordlists/english.js';
import { HDKey } from '@scure/bip32';
import { hmac } from '@noble/hashes/hmac.js';
import { sha256, sha512 } from '@noble/hashes/sha2.js';
import { keccak_256 } from '@noble/hashes/sha3.js';
import { ripemd160 } from '@noble/hashes/legacy.js';
import { scryptAsync } from '@noble/hashes/scrypt.js';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { ed25519 } from '@noble/curves/ed25519.js';
import { base58, bech32, hex } from '@scure/base';

export const newPhrase = () => generateMnemonic(wordlist, 128);
export const validPhrase = p => validateMnemonic(normalize(p), wordlist);
export const normalize = p => p.trim().toLowerCase().split(/\s+/).join(' ');

export const SHBC_NETS = {
  main: { bech32: 'shb', pubKeyHash: 63, scriptHash: 125, wif: 191 },
  test: { bech32: 'tb', pubKeyHash: 111, scriptHash: 196, wif: 239 },
  regtest: { bech32: 'shbrt', pubKeyHash: 111, scriptHash: 196, wif: 239 },
};
export const BTC_NETS = {
  main: { bech32: 'bc', pubKeyHash: 0, scriptHash: 5, wif: 128 },
  test: { bech32: 'tb', pubKeyHash: 111, scriptHash: 196, wif: 239 },
  regtest: { bech32: 'bcrt', pubKeyHash: 111, scriptHash: 196, wif: 239 },
};

const hash160 = b => ripemd160(sha256(b));

export function p2wpkhAddress(pub, net) {
  return bech32.encode(net.bech32, [0, ...bech32.toWords(hash160(pub))]);
}

export function ethAddress(pubUncompressed) {
  const h = keccak_256(pubUncompressed.slice(1));
  const a = hex.encode(h.slice(12));
  // EIP-55 checksum
  const ch = hex.encode(keccak_256(new TextEncoder().encode(a)));
  return '0x' + [...a].map((c, i) => (parseInt(ch[i], 16) >= 8 ? c.toUpperCase() : c)).join('');
}

const b58check = payload => base58.encode(new Uint8Array([...payload, ...sha256(sha256(payload)).slice(0, 4)]));
export function tronAddress(pubUncompressed) {
  const h = keccak_256(pubUncompressed.slice(1)).slice(12);
  return b58check(new Uint8Array([0x41, ...h]));
}
export function tronToHex20(addr) {
  const b = base58.decode(addr);
  if (b.length !== 25 || b[0] !== 0x41) throw new Error('not a TRON address');
  const chk = sha256(sha256(b.slice(0, 21))).slice(0, 4);
  if (hex.encode(chk) !== hex.encode(b.slice(21))) throw new Error('bad TRON address checksum');
  return b.slice(1, 21);
}
export const tronFromHex20 = h20 => b58check(new Uint8Array([0x41, ...h20]));

// SLIP-10 ed25519 (all hardened), for Solana's m/44'/501'/0'/0'.
function slip10Ed25519(seed, path) {
  let I = hmac(sha512, new TextEncoder().encode('ed25519 seed'), seed);
  let key = I.slice(0, 32), chain = I.slice(32);
  for (const seg of path) {
    const data = new Uint8Array(37);
    data.set(key, 1);
    new DataView(data.buffer).setUint32(33, (seg | 0x80000000) >>> 0);
    I = hmac(sha512, chain, data);
    key = I.slice(0, 32); chain = I.slice(32);
  }
  return key;
}

/** All accounts of a phrase. `network`: main | test | regtest (SHBC/BTC address formats). */
export function accounts(phrase, network = 'main') {
  const seed = mnemonicToSeedSync(normalize(phrase));
  const root = HDKey.fromMasterSeed(seed);
  const secp = path => {
    const k = root.derive(path);
    return { priv: k.privateKey, pub: k.publicKey, pubU: secp256k1.getPublicKey(k.privateKey, false) };
  };
  const shbc = secp("m/84'/9733'/0'/0/0");
  const btc = secp(network === 'main' ? "m/84'/0'/0'/0/0" : "m/84'/1'/0'/0/0");
  const evm = secp("m/44'/60'/0'/0/0");
  const trx = secp("m/44'/195'/0'/0/0");
  const solPriv = slip10Ed25519(seed, [44, 501, 0, 0]);
  const solPub = ed25519.getPublicKey(solPriv);
  return {
    shbc: { ...shbc, address: p2wpkhAddress(shbc.pub, SHBC_NETS[network]) },
    btc: { ...btc, address: p2wpkhAddress(btc.pub, BTC_NETS[network]) },
    eth: { ...evm, address: ethAddress(evm.pubU) },
    bnb: { ...evm, address: ethAddress(evm.pubU) },
    tron: { ...trx, address: tronAddress(trx.pubU) },
    sol: { priv: solPriv, pub: solPub, address: base58.encode(solPub) },
  };
}

// ---------------------------------------------------------------- vault (phrase encrypted with a password)
const subtle = globalThis.crypto.subtle;
const SCRYPT = { N: 1 << 16, r: 8, p: 1, dkLen: 32 };

export async function encryptPhrase(phrase, password) {
  const salt = globalThis.crypto.getRandomValues(new Uint8Array(16));
  const iv = globalThis.crypto.getRandomValues(new Uint8Array(12));
  const k = await scryptAsync(new TextEncoder().encode(password), salt, SCRYPT);
  const key = await subtle.importKey('raw', k, 'AES-GCM', false, ['encrypt']);
  const ct = new Uint8Array(await subtle.encrypt({ name: 'AES-GCM', iv }, key, new TextEncoder().encode(normalize(phrase))));
  return { v: 1, kdf: 'scrypt', N: SCRYPT.N, r: SCRYPT.r, p: SCRYPT.p, salt: hex.encode(salt), iv: hex.encode(iv), ct: hex.encode(ct) };
}

export async function decryptPhrase(vault, password) {
  const k = await scryptAsync(new TextEncoder().encode(password), hex.decode(vault.salt), { N: vault.N, r: vault.r, p: vault.p, dkLen: 32 });
  const key = await subtle.importKey('raw', k, 'AES-GCM', false, ['decrypt']);
  try {
    const pt = await subtle.decrypt({ name: 'AES-GCM', iv: hex.decode(vault.iv) }, key, hex.decode(vault.ct));
    return new TextDecoder().decode(pt);
  } catch {
    throw new Error('Wrong password');
  }
}

// Small helpers the bridge and escrow services share.
import { rpcUrls } from './evm.js';

const local = h => /^(127\.\d+\.\d+\.\d+|localhost|::1|\[::1\]|::ffff:127\.\d+\.\d+\.\d+)$/.test(h || '');

/** Who is asking, for per-visitor limits. The coin site (on this machine) reports its visitor in X-Forwarded-For, which it
 *  sets itself; the last entry is the one it added. From anywhere else only the connection's own address counts. */
export function visitorOf(req) {
  const peer = req.socket.remoteAddress || '';
  if (!local(peer)) return peer;
  return String(req.headers['x-forwarded-for'] || '').split(',').pop().trim() || peer;
}

/** Whether a URL is a service on this machine. */
export function ownNode(url) { try { return local(new URL(url).hostname); } catch { return false; } }

const company = u => new URL(u).hostname.split('.').slice(-2).join('.');
/** The URLs in `second` run by someone `first` doesn't use, space-separated (empty if none are left). */
export function otherRpcs(first, second) {
  const used = new Set(rpcUrls(first).map(company));
  return rpcUrls(second).filter(u => !used.has(company(u))).join(' ');
}

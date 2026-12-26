// Per-visitor limits must use the address our own site reports, never one the visitor can write.
import test from 'node:test';
import assert from 'node:assert/strict';
import { visitorOf } from '../src/serverutil.js';

const req = (peer, headers = {}) => ({ socket: { remoteAddress: peer }, headers });
test('behind our site: the last X-Forwarded-For entry, which the site adds', () => {
  assert.equal(visitorOf(req('127.0.0.1', { 'x-forwarded-for': '1.1.1.1, 9.9.9.9' })), '9.9.9.9');
  assert.equal(visitorOf(req('::ffff:127.0.0.1', { 'x-forwarded-for': '9.9.9.9' })), '9.9.9.9');
});
test('headers from anywhere else, and other headers, are ignored', () => {
  assert.equal(visitorOf(req('7.7.7.7', { 'x-forwarded-for': '1.1.1.1' })), '7.7.7.7');
  assert.equal(visitorOf(req('127.0.0.1', { 'x-forwarded-for': '9.9.9.9', 'cf-connecting-ip': '1.1.1.1' })), '9.9.9.9');
  assert.equal(visitorOf(req('127.0.0.1', {})), '127.0.0.1');
});

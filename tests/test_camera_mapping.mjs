import test from 'node:test';
import assert from 'node:assert/strict';
import { assignSource } from '../web/camera-mapping.js';

test('selecting an occupied camera swaps both roles without changing the original', () => {
  const before = { forward: 'gone', overview: 'usb1', wrist: 'usb2' };
  assert.deepEqual(assignSource(before, 'overview', 'usb2'), { forward: 'gone', overview: 'usb2', wrist: 'usb1' });
  assert.deepEqual(assignSource(before, 'forward', 'usb3'), { ...before, forward: 'usb3' });
  assert.equal(before.overview, 'usb1');
});

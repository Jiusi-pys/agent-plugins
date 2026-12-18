import test from 'node:test';
import assert from 'node:assert/strict';
import { addRange } from '../scripts/playback_audio.mjs';

test('out-of-order delivery, overlaps and duplicates preserve gaps', () => {
  let ranges = [];
  for (const [a,b] of [[20,29], [0,4], [2,8], [0,4], [10,19]]) {
    ranges = addRange(ranges, a, b);
  }
  assert.deepEqual(ranges, [[0,8], [10,29]]);
  assert.deepEqual(addRange(ranges, 9, 9), [[0,29]]);
});

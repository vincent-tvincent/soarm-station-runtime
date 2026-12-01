import test from 'node:test';
import assert from 'node:assert/strict';
import { GraphExplorer } from '../web/graph.js';

function viewport() {
  const graph = Object.create(GraphExplorer.prototype);
  graph.svg = {getBoundingClientRect: () => ({left: 40, top: 20, height: 600})};
  graph.transform = {x: -27, y: 48, k: 1};
  graph.applyTransform = () => {};
  return graph;
}

function wheel(graph, deltaY, deltaMode = 0, ctrlKey = false) {
  let consumed = false;
  graph.zoomWheel({
    deltaY, deltaMode, ctrlKey, clientX: 240, clientY: 170,
    preventDefault: () => { consumed = true; },
  });
  return consumed;
}

function close(actual, expected) {
  assert.ok(Math.abs(actual - expected) < 1e-11, `expected ${actual} ≈ ${expected}`);
}

test('fractional trackpad deltas scale by total distance, independently of packet count', () => {
  const trackpad = viewport(), singleEvent = viewport();
  for (let i = 0; i < 40; ++i) wheel(trackpad, -0.5);
  wheel(singleEvent, -20);
  close(trackpad.transform.k, 1.1 ** 0.2);
  for (const key of ['k', 'x', 'y']) close(trackpad.transform[key], singleEvent.transform[key]);
  for (let i = 0; i < 40; ++i) wheel(trackpad, 0.5);
  close(trackpad.transform.k, 1);
  close(trackpad.transform.x, -27);
  close(trackpad.transform.y, 48);
});

test('pixel and line mouse notches retain the usual zoom step and page mode uses canvas height', () => {
  const pixels = viewport(), lines = viewport(), pages = viewport();
  assert.equal(wheel(pixels, -100), true);
  wheel(lines, -3, 1);
  wheel(pages, -1, 2);
  close(pixels.transform.k, 1.1);
  close(lines.transform.k, 1.1);
  close(pages.transform.k, 1.1 ** 6);
  wheel(pixels, 100);
  close(pixels.transform.k, 1);
});

test('pinch keeps its focal point anchored through zoom limits and horizontal deltas do not zoom', () => {
  const graph = viewport();
  const anchor = () => [(200 - graph.transform.x) / graph.transform.k, (150 - graph.transform.y) / graph.transform.k];
  const before = anchor();
  assert.equal(wheel(graph, 0), false);
  assert.equal(wheel(graph, NaN), false);
  close(graph.transform.k, 1);
  wheel(graph, -100 * Math.log(1.25), 0, true);
  close(graph.transform.k, 1.25);
  for (const [delta, expected] of [[-1000, 4], [1000, 0.12]]) {
    wheel(graph, delta, 0, true);
    close(graph.transform.k, expected);
    const after = anchor();
    close(after[0], before[0]);
    close(after[1], before[1]);
  }
});

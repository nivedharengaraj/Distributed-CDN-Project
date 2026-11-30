// Dependency-free behavior tests for the actual inline frontend scripts.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.events = {}; this.attributes = {}; this.hidden = false; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(name, handler) { this.events[name] = handler; }
  set innerHTML(value) { throw new Error('Untrusted HTML insertion'); }
}
function page(file, fetcher, transform = html => html) {
  const html = transform(fs.readFileSync(path.join(__dirname, '..', 'frontend', file), 'utf8'));
  const elements = new Map();
  for (const match of html.matchAll(/<[^>]+\bid\s*=\s*["']([^"']+)["'][^>]*>/g)) {
    assert.equal(elements.has(match[1]), false, `Duplicate HTML element ID: ${match[1]}`);
    elements.set(match[1], new Element('div'));
  }
  const required = file === 'index.html'
    ? ['gallery', 'message', 'refresh', 'node', 'revision', 'count']
    : ['refresh', 'message', 'nodes', 'metrics', 'timings', 'observer', 'totals'];
  for (const id of required) assert.ok(elements.has(id), `Missing required HTML element: ${id}`);
  const document = {
    getElementById(id) { return elements.get(id) ?? null; },
    createElement(tag) { return new Element(tag); },
  };
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  const context = vm.createContext({document, fetch:fetcher, URL, AbortSignal, window:{location:{origin:'http://edge.test'}}});
  vm.runInContext(script, context);
  return {elements, context};
}
const flush = () => new Promise(setImmediate);
const response = data => ({ok:true, json:async () => data});
const galleryData = images => ({node_id:'edge-b', revision:9, images});

test('gallery shows loading, calls the agreed API, and renders an empty state', async () => {
  let finish;
  const calls = [];
  const {elements} = page('index.html', (url, options) => { calls.push([url, options]); return new Promise(resolve => { finish = resolve; }); });
  assert.equal(elements.get('message').dataset.state, 'loading');
  assert.equal(elements.get('refresh').disabled, true);
  assert.equal(calls[0][0], '/api/gallery');
  assert.equal(calls[0][1].cache, 'no-store');
  finish(response(galleryData([])));
  await flush();
  assert.equal(elements.get('message').dataset.state, 'empty');
  assert.match(elements.get('message').textContent, /empty/);
  assert.equal(elements.get('refresh').disabled, false);
  assert.equal(elements.get('node').textContent, 'Node edge-b');
});

test('gallery uses the returned URL, inserts titles as text, and handles a broken image', async () => {
  const title = '<img src=x onerror=alert(1)>';
  const {elements} = page('index.html', async () => response(galleryData([{id:'forest', title, version:2, url:'/media/forest/v2?fixture=1'}])));
  await flush();
  const card = elements.get('gallery').children[0];
  const [image, fallback] = card.children[0].children;
  assert.equal(image.src, '/media/forest/v2?fixture=1');
  assert.equal(card.children[1].children[0].textContent, title);
  image.events.error();
  assert.equal(image.hidden, true);
  assert.equal(fallback.hidden, false);
  assert.match(fallback.textContent, /unavailable/);
  assert.equal(elements.get('revision').textContent, 'Revision 9');
});

test('gallery reports HTTP failures and refresh recovers without stale cards', async () => {
  let fail = true;
  const {elements} = page('index.html', async () => fail ? {ok:false, status:503} : response(galleryData([])));
  await flush();
  assert.equal(elements.get('message').dataset.state, 'error');
  assert.match(elements.get('message').textContent, /503/);
  fail = false;
  await elements.get('refresh').events.click();
  assert.equal(elements.get('message').dataset.state, 'empty');
  assert.equal(elements.get('gallery').children.length, 0);
});

test('gallery handles network errors and malformed data', async () => {
  for (const fetcher of [async () => { throw new Error('Network unavailable'); }, async () => response({images:null})]) {
    const {elements} = page('index.html', fetcher);
    await flush();
    assert.equal(elements.get('message').dataset.state, 'error');
    assert.equal(elements.get('refresh').disabled, false);
  }
});

test('gallery rejects unrelated remote image URLs', async () => {
  const {elements} = page('index.html', async () => response(galleryData([{id:'f',title:'f',version:1,url:'https://other.test/media/f/v1'}])));
  await flush();
  assert.equal(elements.get('message').dataset.state, 'error');
  assert.equal(elements.get('gallery').children.length, 0);
});

test('dashboard shows unavailable nodes and metrics without inventing measurements', async () => {
  const data = {observer_node_id:'edge-a', partial:true, metrics_nodes_observed:0, metrics_nodes_expected:3,
    totals:{gallery_requests:0,image_successes:0,image_failures:0},
    nodes:[{node_id:'edge-b',available:false,internal:null,admin:null,metrics:null}]};
  const calls = [];
  const {elements} = page('admin.html', async url => { calls.push(url); return response(data); });
  await flush();
  assert.deepEqual(calls, ['/admin/overview']);
  assert.equal(elements.get('message').dataset.state, 'partial');
  assert.equal(elements.get('nodes').children[0].children[1].textContent, 'Unavailable');
  assert.equal(elements.get('metrics').children[0].children[1].textContent, 'Unavailable');
  assert.equal(elements.get('timings').children[0].children[4].textContent, 'Metrics unavailable');
  assert.match(elements.get('totals').textContent, /0\/3 processes/);
});

test('dashboard distinguishes not-ready nodes from unreachable nodes', async () => {
  const data = {observer_node_id:'edge-a', partial:false, metrics_nodes_observed:1, metrics_nodes_expected:1,
    totals:{gallery_requests:4,image_successes:3,image_failures:1}, nodes:[{node_id:'edge-a',available:true,
    internal:{ready:false,revision:2},admin:{role:'candidate',leader_node_id:null},metrics:{cache_integrated:false,latency_ms:{}}}]};
  const {elements} = page('admin.html', async () => response(data));
  await flush();
  const cells = elements.get('nodes').children[0].children;
  assert.equal(cells[1].textContent, 'Yes');
  assert.equal(cells[2].textContent, 'No');
  assert.equal(cells[4].textContent, 'candidate');
  assert.equal(elements.get('timings').children[0].children[4].textContent, 'M2 cache not configured');
});

test('removing a required element from either actual HTML page fails the harness', () => {
  for (const file of ['index.html', 'admin.html']) {
    assert.throws(() => page(file, async () => response({}), html => html.replace('id="refresh"', '')),
      /Missing required HTML element: refresh/);
  }
});

test('a configured cache without a readiness answer is not presented as ready', async () => {
  const data = {observer_node_id:'edge-a', partial:false, metrics_nodes_observed:1, metrics_nodes_expected:1,
    totals:{gallery_requests:0,image_successes:0,image_failures:0}, nodes:[{node_id:'edge-a',available:true,
    internal:{ready:true,revision:0},admin:{role:'leader',leader_node_id:'edge-a'},
    metrics:{cache_integrated:true,cache_configured:true,cache_ready:null,latency_ms:{}}}]};
  const {elements} = page('admin.html', async () => response(data));
  await flush();
  assert.equal(elements.get('timings').children[0].children[4].textContent, 'Configured; readiness unverified');
});

test('dashboard shows the cache readiness probe and origin requests', async () => {
  for (const [ready, label] of [[true, 'Ready'], [false, 'Not ready']]) {
    const data = {observer_node_id:'edge-a', partial:false, metrics_nodes_observed:1, metrics_nodes_expected:1,
      totals:{gallery_requests:0,image_successes:0,image_failures:0}, nodes:[{node_id:'edge-a',available:true,
      internal:{ready:true,revision:0},admin:{role:'leader',leader_node_id:'edge-a'},
      metrics:{cache_configured:true,cache_ready:ready,origin_fetches:1,origin_requests:3,latency_ms:{}}}]};
    const {elements} = page('admin.html', async () => response(data));
    await flush();
    assert.equal(elements.get('timings').children[0].children[4].textContent, label);
    assert.equal(elements.get('metrics').children[0].children[7].textContent, '3');
  }
});

test('dashboard clears stale measurements when refresh fails', async () => {
  let fail = false;
  const data = {observer_node_id:'edge-a',partial:false,metrics_nodes_observed:0,metrics_nodes_expected:3,totals:{},nodes:[]};
  const {elements} = page('admin.html', async () => fail ? {ok:false,status:503} : response(data));
  await flush();
  fail = true;
  await elements.get('refresh').events.click();
  assert.equal(elements.get('message').dataset.state, 'error');
  assert.equal(elements.get('totals').textContent, 'No measurements loaded.');
  assert.equal(elements.get('observer').textContent, 'Observer —');
  assert.equal(elements.get('refresh').disabled, false);
});

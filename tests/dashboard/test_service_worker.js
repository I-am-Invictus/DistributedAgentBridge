const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function worker() {
  const listeners = {};
  const stores = new Map();
  let network = async () => { throw new Error('offline'); };
  const caches = {
    async open(name) {
      if (!stores.has(name)) stores.set(name, new Map());
      const store = stores.get(name);
      return {
        async addAll(urls) { for (const url of urls) store.set(url, new Response('installed')); },
        async match(request) { const url = new URL(typeof request === 'string' ? request : request.url, 'https://dashboard.test'); return store.get(url.pathname + url.search); },
        async put(request, response) { const url = new URL(typeof request === 'string' ? request : request.url, 'https://dashboard.test'); store.set(url.pathname + url.search, response); },
      };
    },
    async keys() { return [...stores.keys()]; },
    async delete(name) { return stores.delete(name); },
    async match(request) {
      for (const name of stores.keys()) {
        const hit = await (await this.open(name)).match(request);
        if (hit) return hit;
      }
    },
  };
  const self = {
    location: { origin: 'https://dashboard.test' },
    clients: { async claim() {} },
    async skipWaiting() {},
    addEventListener(type, fn) { listeners[type] = fn; },
  };
  const file = path.join(__dirname, '../../src/agent_bridge_dashboard/static/sw.js');
  vm.runInNewContext(fs.readFileSync(file, 'utf8'), { self, caches, URL, Request, Response, fetch: (...args) => network(...args) });
  return {
    stores, caches,
    setNetwork(fn) { network = fn; },
    async lifecycle(type) { let pending; listeners[type]({ waitUntil(promise) { pending = promise; } }); await pending; },
    async request(url, mode = 'navigate') {
      let response;
      const pending = [];
      listeners.fetch({ request: { url: `https://dashboard.test${url}`, mode, method: 'GET' }, respondWith(promise) { response = promise; }, waitUntil(promise) { pending.push(promise); } });
      const result = await response;
      await Promise.all(pending);
      return result;
    },
  };
}

test('navigation prefers the network and retains the latest shell offline', async () => {
  const sw = worker();
  await sw.lifecycle('install');
  sw.setNetwork(async () => new Response('fresh shell'));
  assert.equal(await (await sw.request('/')).text(), 'fresh shell');
  sw.setNetwork(async () => { throw new Error('offline'); });
  assert.equal(await (await sw.request('/index.html')).text(), 'fresh shell');
});

test('activation removes only obsolete dashboard caches', async () => {
  const sw = worker();
  await sw.caches.open('dab-shell-old');
  await sw.caches.open('unrelated-app');
  await sw.lifecycle('install');
  await sw.lifecycle('activate');
  assert.equal(sw.stores.has('dab-shell-old'), false);
  assert.equal(sw.stores.has('unrelated-app'), true);
  assert.equal([...sw.stores.keys()].filter(name => name.startsWith('dab-shell-')).length, 1);
});

test('asset requests do not read another application cache', async () => {
  const sw = worker();
  await (await sw.caches.open('unrelated-app')).put('/static/app.js', new Response('foreign'));
  await sw.lifecycle('install');
  sw.setNetwork(async () => new Response('network'));
  assert.equal(await (await sw.request('/static/app.js', 'no-cors')).text(), 'network');
});

test('successfully fetched versioned assets remain available offline', async () => {
  const sw = worker();
  await sw.lifecycle('install');
  sw.setNetwork(async () => new Response('versioned asset'));
  assert.equal(await (await sw.request('/static/app.js?v=new', 'no-cors')).text(), 'versioned asset');
  sw.setNetwork(async () => { throw new Error('offline'); });
  assert.equal(await (await sw.request('/static/app.js?v=new', 'no-cors')).text(), 'versioned asset');
});

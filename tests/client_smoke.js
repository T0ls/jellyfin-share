// Runs app/static/client.js against a minimal fake DOM and plugin, opens both dialogs, and prints the visible
// text of each as JSON. It catches runtime errors (such as undeclared names) that `node --check` cannot.
// Usage: node tests/client_smoke.js <client.js>. Driven by tests/test_client.py.
'use strict';
const fs = require('fs');
const vm = require('vm');

const listeners = new WeakMap();
const created = [];
function element(tag) {
    return {
        tagName: tag, children: [], style: { setProperty() {} }, dataset: {}, hidden: false, disabled: false,
        textContent: '', className: '', value: '', title: '', open: false,
        classList: { toggle() {}, add() {}, remove() {} },
        setAttribute() {}, getAttribute() { return null; },
        append(...kids) { this.children.push(...kids); },
        prepend(...kids) { this.children.unshift(...kids); },
        replaceChildren(...kids) { this.children = kids; },
        remove() {},
        addEventListener(type, handler) {
            const map = listeners.get(this) || {};
            (map[type] = map[type] || []).push(handler);
            listeners.set(this, map);
        },
        querySelectorAll() { return []; },
        getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0 }; },
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
}
async function fire(node, type) {
    for (const handler of (listeners.get(node) || {})[type] || []) await handler({ target: node });
}
function visibleText(node, out = []) {
    if (!node || typeof node !== 'object' || node.hidden) return out;
    if (node.textContent) out.push(node.textContent);
    if (node.title) out.push(`title:${node.title}`);
    for (const child of node.children || []) visibleText(child, out);
    return out;
}
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

const B = 'b'.repeat(32), C = 'd'.repeat(32);
const responses = {
    Received: [404, { code: 'not_received', message: 'This item is not a share or borrow' }],
    Items: [200, { itemId: 'a'.repeat(32), kind: 'movie', recipients: [
        { id: B, name: 'Bob', shared: true, borrowed: false, suspended: false, via: null,
          viewers: [{ id: B, name: 'Bob' }, { id: C, name: 'Carol' }] },
        { id: C, name: 'Carol', shared: true, borrowed: true, suspended: true, via: { id: B, name: 'Bob' },
          viewers: [{ id: C, name: 'Carol' }] }] }],
    Catalog: [200, { libraries: [{ id: '1'.repeat(32), name: 'Alice Movies', kind: 'movie', owners: [] }] }],
    CatalogPage: [200, { startIndex: 0, total: 2, items: [
        { id: '2'.repeat(32), name: 'Film', year: 2004, kind: 'movie', received: true, borrowed: true,
          via: { id: B, name: 'Bob' }, canReturn: false },
        { id: '3'.repeat(32), name: 'Other', year: null, kind: 'movie', received: false, borrowed: false,
          via: null, canReturn: false }] }],
};
const errors = [];
process.on('unhandledRejection', error => errors.push(String(error && error.stack || error)));
const document = {
    readyState: 'complete', head: element('head'), body: element('body'),
    getElementById() { return null; },
    createElement(tag) { const node = element(tag); created.push(node); return node; },
    addEventListener() {},
};
const item = 'a'.repeat(32);
const context = {
    document, console, URL, URLSearchParams, AbortController, queueMicrotask, setTimeout, clearTimeout,
    setInterval: () => 0, addEventListener() {},
    history: { pushState() {}, replaceState() {} },
    location: { href: `http://jellyfin/web/#/details?id=${item}`, hash: `#/details?id=${item}` },
    localStorage: { getItem() { return null; } },
    getComputedStyle() { return { backgroundColor: 'rgb(32, 32, 32)', color: 'rgb(255, 255, 255)' }; },
    fetch: async url => {
        const path = String(url);
        const key = path.includes('/Received/') ? 'Received' : path.includes('/Catalog/') ? 'CatalogPage'
            : path.includes('/Catalog') ? 'Catalog' : 'Items';
        const [status, body] = responses[key];
        return { ok: status < 400, status, json: async () => body };
    },
    ApiClient: {
        accessToken: () => 'token', serverId: () => 'server', getUrl: path => `http://jellyfin/${path}`,
        getCurrentUserId: () => C, getItem: async () => ({ Type: 'Movie', Name: 'Film' }),
    },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context, { filename: 'client.js' });

(async () => {
    const byId = id => created.find(node => node.id === id);
    const dialog = created.find(node => node.tagName === 'dialog');
    const result = {};
    await fire(byId('jellyfin-share-control'), 'click');
    await wait(50);
    result.share = visibleText(dialog);
    dialog.close();
    await fire(byId('jellyfin-share-borrow'), 'click');
    await wait(100);
    result.catalog = visibleText(dialog);
    const search = created.find(node => node.type === 'search');
    search.value = 'fi';
    await fire(search, 'input');
    await wait(400);
    result.search = visibleText(dialog);
    result.errors = errors;
    console.log(JSON.stringify(result));
})().catch(error => {
    console.log(JSON.stringify({ errors: [...errors, String(error && error.stack || error)] }));
});

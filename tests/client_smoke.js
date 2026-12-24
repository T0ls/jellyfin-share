// Runs app/static/client.js against a minimal fake DOM and plugin, opens both dialogs, and prints the visible
// text of each as JSON. It catches runtime errors (such as undeclared names) that `node --check` cannot.
// Usage: node tests/client_smoke.js <client.js> [language]. Driven by tests/test_client.py.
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
        querySelector() { return null; },
        cloneNode() { const copy = element(this.tagName); created.push(copy); copy.children = [label(), icon()];
            copy.querySelector = selector => copy.children.find(child => selector.includes(child.marker)) || null;
            return copy; },
        after(node) { this.parent?.children.push(node); },
        removeAttribute() {},
        getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0 }; },
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
}
async function fire(node, type) {
    for (const handler of (listeners.get(node) || {})[type] || []) await handler({ target: node, preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} });
}
function visibleText(node, out = []) {
    if (!node || typeof node !== 'object' || node.hidden) return out;
    if (node.textContent) out.push(node.textContent);
    if (node.title) out.push(`title:${node.title}`);
    for (const child of node.children || []) visibleText(child, out);
    return out;
}
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
function label() { const node = element('div'); node.marker = 'listItemBodyText'; return node; }
function icon() { const node = element('span'); node.marker = 'listItemIcon'; return node; }

// The preferences menu of Jellyfin 12.4, reduced to what client.js looks for.
const section = element('div');
const controlsEntry = element('a');
controlsEntry.parent = section;
section.children.push(controlsEntry);
section.querySelector = selector => selector.includes('lnkControlsPreferences') ? controlsEntry : null;
section.querySelectorAll = () => [controlsEntry];
const menuPage = element('div');
menuPage.querySelector = selector => selector.includes('lnkJellyfinShare')
    ? section.children.find(child => child.className && child.className.includes('lnkJellyfinShare')) || null
    : selector.includes('verticalSection') ? section : null;

const B = 'b'.repeat(32), C = 'd'.repeat(32);
const responses = {
    Received: [404, { code: 'not_received', message: 'This item is not a share or borrow' }],
    Items: [200, { itemId: 'a'.repeat(32), kind: 'movie', recipients: [
        { id: B, name: 'Bob', shared: true, borrowed: false, suspended: false, via: null,
          viewers: [{ id: B, name: 'Bob' }, { id: C, name: 'Carol' }] },
        { id: C, name: 'Carol', shared: true, borrowed: true, suspended: true, via: { id: B, name: 'Bob' },
          viewers: [{ id: C, name: 'Carol' }] }] }],
    Me: [200, { revision: 3, canEdit: true, preferences: { showControls: true }, users: [], libraries: [
        { id: '1'.repeat(32), name: 'Alice Movies', kind: 'movie',
          setting: { owners: [C], receive: true, lend: true, lendTo: [B], lendKeep: true, lendUnlisted: true },
          owners: [{ id: C, name: 'Carol' }], viewers: [{ id: B, name: 'Bob' }],
          receivesFor: [{ id: C, name: 'Carol', from: null }],
          senders: [{ id: B, name: 'Bob', eligible: true, reason: null }],
          borrowers: [{ id: B, name: 'Bob', eligible: false, reason: 'opens_library' }],
          lendsTo: [], problems: [] }] }],
    Preferences: [200, { showControls: true }],
    Catalog: [200, { libraries: [{ id: '1'.repeat(32), name: 'Alice Movies', kind: 'movie', owners: [] }] }],
    CatalogPage: [200, { startIndex: 0, total: 2, items: [
        { id: '2'.repeat(32), name: 'Film', year: 2004, kind: 'movie', received: true, borrowed: true,
          via: { id: B, name: 'Bob' }, canReturn: false, kept: 'copying', canKeep: false },
        { id: '3'.repeat(32), name: 'Other', year: null, kind: 'movie', received: false, borrowed: false,
          via: null, canReturn: false, kept: null, canKeep: true }] }],
};
const errors = [];
process.on('unhandledRejection', error => errors.push(String(error && error.stack || error)));
const document = {
    readyState: 'complete', head: element('head'), body: element('body'),
    documentElement: { lang: process.argv[3] || 'en-US' },
    getElementById(id) { return id === 'myPreferencesMenuPage' ? menuPage : null; },
    createElement(tag) { const node = element(tag); created.push(node); return node; },
    addEventListener() {},
};
const item = 'a'.repeat(32);
const context = {
    document, console, URL, URLSearchParams, AbortController, queueMicrotask, setTimeout, clearTimeout,
    setInterval: () => 0,
    history: { pushState() {}, replaceState() {} },
    location: { href: `http://jellyfin/web/#/details?id=${item}`, hash: `#/details?id=${item}` },
    localStorage: { getItem() { return null; } },
    getComputedStyle() { return { backgroundColor: 'rgb(32, 32, 32)', color: 'rgb(255, 255, 255)' }; },
    fetch: async url => {
        const path = String(url);
        const key = path.includes('/Received/') ? 'Received' : path.includes('/Catalog/') ? 'CatalogPage'
            : path.includes('/Catalog') ? 'Catalog' : path.includes('/Me/Preferences') ? 'Preferences'
            : path.includes('/Me') ? 'Me' : 'Items';
        const [status, body] = responses[key];
        return { ok: status < 400, status, json: async () => body, text: async () => JSON.stringify(body) };
    },
    ApiClient: {
        accessToken: () => 'token', serverId: () => 'server', getUrl: path => `http://jellyfin/${path}`,
        getCurrentUserId: () => C, getItem: async () => ({ Type: 'Movie', Name: 'Film' }),
    },
};
context.window = context;
const windowListeners = {};
context.addEventListener = (type, handler) => { (windowListeners[type] = windowListeners[type] || []).push(handler); };
vm.createContext(context);
const source = fs.readFileSync(process.argv[2], 'utf8');
vm.runInContext(source, context, { filename: 'client.js' });

// Each translation against English: keys missing or extra, and {placeholders} that differ.
function translations() {
    const block = source.split('// STRINGS start')[1].split('// STRINGS end')[0];
    const { STRINGS, ERRORS } = vm.runInNewContext(`${block}; ({ STRINGS, ERRORS })`);
    const holes = text => (text.match(/\{\w+\}/g) || []).sort().join();
    const compare = (reference, other) => ({
        missing: Object.keys(reference).filter(key => !(key in other)),
        extra: Object.keys(other).filter(key => !(key in reference)),
        placeholders: Object.keys(reference).filter(key => key in other && holes(reference[key]) !== holes(other[key])),
    });
    const report = {};
    for (const [language, strings] of Object.entries(STRINGS)) report[language] = compare(STRINGS.en, strings);
    for (const [language, errors] of Object.entries(ERRORS)) report[`errors.${language}`] = compare(ERRORS.it, errors);
    return report;
}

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
    // Open the user's settings from the preferences menu.
    dialog.close();
    context.location.href = 'http://jellyfin/web/#/mypreferencesmenu';
    context.location.hash = '#/mypreferencesmenu';
    for (const handler of windowListeners.hashchange || []) handler();
    await wait(50);
    const entry = section.children.find(child => child.className && child.className.includes('lnkJellyfinShare'));
    result.menu = entry ? visibleText(entry) : [];
    if (entry) {
        await fire(entry, 'click');
        await wait(50);
        result.settings = visibleText(dialog);
    }
    result.translations = translations();
    result.errors = errors;
    console.log(JSON.stringify(result));
})().catch(error => {
    console.log(JSON.stringify({ errors: [...errors, String(error && error.stack || error)] }));
});

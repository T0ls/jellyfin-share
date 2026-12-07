/* Add share controls to Jellyfin Web item details pages. */
(() => {
    'use strict';

    if (document.getElementById('jellyfin-share-control')) return;
    // The sidecar's own API, used only when the Jellyfin plugin is not installed. It is reachable when this
    // script was loaded from the sidecar through the reverse proxy, at /jellyfin-share/client.js.
    const script = document.currentScript;
    const legacyBase = (() => {
        try {
            const url = new URL('./api/items/', script?.src);
            return url.origin === location.origin && /\/jellyfin-share\/api\/items\/$/.test(url.pathname) ? url : null;
        } catch {
            return null;
        }
    })();
    // 'plugin' or 'legacy' once the first request shows whether the plugin is installed.
    let api = legacyBase ? null : 'plugin';

    const control = document.createElement('button');
    control.id = 'jellyfin-share-control';
    control.type = 'button';
    control.className = 'raised emby-button';
    control.textContent = 'Manage sharing';
    control.style.display = 'none';
    Object.assign(control.style, {
        position: 'fixed', bottom: '1rem', right: '1rem', zIndex: '1000',
        backgroundColor: '#222', color: '#fff'
    });

    const dialog = document.createElement('dialog');
    dialog.setAttribute('aria-labelledby', 'jellyfin-share-title');
    Object.assign(dialog.style, {
        backgroundColor: '#222', color: '#fff', border: '1px solid #888',
        borderRadius: '0.5rem', width: 'min(90vw, 26rem)', maxHeight: '80vh'
    });
    const title = document.createElement('h2');
    title.id = 'jellyfin-share-title';
    title.textContent = 'Manage sharing';
    const status = document.createElement('p');
    status.setAttribute('role', 'status');
    const rows = document.createElement('ul');
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'raised emby-button';
    close.textContent = 'Close';
    close.addEventListener('click', () => dialog.close());
    dialog.append(title, status, rows, close);

    function currentItem() {
        const route = new URL(location.hash.slice(1) || location.href, location.href);
        if (!/\/(?:item)?details(?:\.html)?\/?$/i.test(route.pathname)) return null;
        const id = route.searchParams.get('id');
        if (!id || !/^[a-f0-9-]{32,36}$/i.test(id)) return null;
        return { id, serverId: route.searchParams.get('serverId') };
    }

    // Seasons and episodes share their parent series.
    const SHAREABLE_TYPES = new Set(['Movie', 'Series', 'Season', 'Episode']);

    async function isShareable(item) {
        const client = window.ApiClient;
        if (typeof client?.getItem !== 'function' || typeof client?.getCurrentUserId !== 'function' ||
            (item.serverId && client.serverId?.() !== item.serverId)) {
            return true; // Cannot tell locally; the server still validates the item.
        }
        try {
            const details = await client.getItem(client.getCurrentUserId(), item.id);
            return typeof details?.Type !== 'string' || SHAREABLE_TYPES.has(details.Type);
        } catch {
            return true;
        }
    }

    function sessionToken(item) {
        const client = window.ApiClient;
        if (typeof client?.accessToken === 'function' &&
            (!item.serverId || client.serverId?.() === item.serverId)) {
            const token = client.accessToken();
            if (token) return token;
        }
        try {
            const servers = JSON.parse(localStorage.getItem('jellyfin_credentials'))?.Servers;
            if (!Array.isArray(servers)) return null;
            const matches = servers.filter(server => server.AccessToken &&
                (item.serverId ? server.Id === item.serverId :
                    [server.ManualAddress, server.LocalAddress, server.RemoteAddress]
                        .some(address => address && new URL(address, location.origin).origin === location.origin)));
            return matches.length === 1 ? matches[0].AccessToken : null;
        } catch {
            return null;
        }
    }

    // Plugin endpoint on the Jellyfin server, including any configured base path.
    function pluginUrl(item, path) {
        const client = window.ApiClient;
        if (typeof client?.getUrl === 'function' && (!item.serverId || client.serverId?.() === item.serverId)) {
            return new URL(client.getUrl(path), location.href);
        }
        // Jellyfin Web runs at <base path>/web/.
        return new URL(`../${path}`, new URL('.', location.href));
    }

    async function send(url, options, signal) {
        const response = await fetch(url, {
            ...options, cache: 'no-store', credentials: 'omit', redirect: 'error', signal
        });
        return { response, payload: await response.json().catch(() => null) };
    }

    function failure(response, payload) {
        if (response.status === 401) return new Error('Your Jellyfin session has expired. Sign in again.');
        const message = typeof payload?.message === 'string' ? payload.message : payload?.detail;
        return new Error(typeof message === 'string' && message ? message : 'Sharing is temporarily unavailable.');
    }

    // Returns the item's share state: {recipients: [{id, name, shared}]}.
    // change is {recipient, share}, where recipient is the recipient object from the last state.
    async function request(item, signal, change) {
        const token = sessionToken(item);
        // Tokens are placed in a quoted header value, so they must be plain.
        if (!token || !/^[A-Za-z0-9._~+/=-]+$/.test(token)) throw new Error('Sign in to Jellyfin to manage sharing.');
        if (api !== 'legacy') {
            const path = `JellyfinShare/Items/${encodeURIComponent(item.id)}` +
                (change ? `/Shares/${encodeURIComponent(change.recipient.id)}` : '');
            const { response, payload } = await send(pluginUrl(item, path), {
                method: change ? (change.share ? 'PUT' : 'DELETE') : 'GET',
                headers: { Authorization: `MediaBrowser Token="${token}"` }
            }, signal);
            // Jellyfin answers unknown routes without an error code: the plugin is not installed.
            const missing = response.status === 404 && typeof payload?.code !== 'string';
            if (!missing || !legacyBase) {
                if (!response.ok || !Array.isArray(payload?.recipients)) throw failure(response, payload);
                api = 'plugin';
                return payload;
            }
            api = 'legacy';
        }
        const { response, payload } = await send(new URL(item.id, legacyBase), {
            method: change ? 'POST' : 'GET',
            headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body: change ? JSON.stringify({
                recipient: change.recipient.id ?? change.recipient.name, action: change.share ? 'share' : 'unshare'
            }) : undefined
        }, signal);
        if (!response.ok || !payload) throw failure(response, payload);
        if (!change) return payload;
        // The legacy API answers changes with {shared} only.
        return { recipients: [{ ...change.recipient, shared: payload.shared }] };
    }

    let controller;
    dialog.addEventListener('close', () => {
        if (!dialog.open) controller?.abort();
    });

    function renderRecipients(item, recipients, signal) {
        rows.replaceChildren();
        status.textContent = recipients.length ? '' : 'No other user has a personal library for this item type.';
        for (const recipient of recipients) {
            const row = document.createElement('li');
            const name = document.createElement('span');
            name.textContent = recipient.name;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'raised emby-button';
            button.style.marginInlineStart = '0.75rem';
            const label = () => {
                button.textContent = recipient.shared ? 'Unshare' : 'Share';
                button.setAttribute('aria-label', `${button.textContent} with ${recipient.name}`);
            };
            label();
            button.addEventListener('click', async () => {
                button.disabled = true;
                status.textContent = 'Updating sharing…';
                try {
                    const result = await request(item, signal, { recipient, share: !recipient.shared });
                    if (signal.aborted) return;
                    const updated = result.recipients.find(other =>
                        recipient.id ? other.id === recipient.id : other.name === recipient.name);
                    if (updated) recipient.shared = updated.shared;
                    label();
                    status.textContent = recipient.shared
                        ? `Shared with ${recipient.name}.` : `Unshared from ${recipient.name}.`;
                } catch (error) {
                    if (!signal.aborted) status.textContent = error.message;
                } finally {
                    button.disabled = false;
                }
            });
            row.append(name, button);
            rows.append(row);
        }
    }

    control.addEventListener('click', async () => {
        const item = currentItem();
        if (!item) return;
        controller?.abort();
        controller = new AbortController();
        const { signal } = controller;
        rows.replaceChildren();
        status.textContent = 'Loading recipients…';
        dialog.showModal();
        try {
            const result = await request(item, signal);
            if (!signal.aborted) renderRecipients(item, result.recipients, signal);
        } catch (error) {
            if (!signal.aborted) status.textContent = error.message;
        }
    });

    let previousRoute;
    let routeCheck = 0;
    function syncRoute() {
        const current = location.href;
        if (current === previousRoute) return;
        previousRoute = current;
        controller?.abort();
        if (dialog.open) dialog.close();
        control.style.display = 'none';
        const item = currentItem();
        if (!item) return;
        const check = ++routeCheck;
        isShareable(item).then(shareable => {
            if (shareable && check === routeCheck) control.style.display = '';
        });
    }

    function mount() {
        document.body.append(control, dialog);
        syncRoute();
        window.addEventListener('hashchange', syncRoute);
        window.addEventListener('popstate', syncRoute);
        // Jellyfin can also navigate with history.pushState/replaceState, which fire no event.
        for (const method of ['pushState', 'replaceState']) {
            const original = history[method];
            history[method] = function (...args) {
                const result = original.apply(this, args);
                queueMicrotask(syncRoute);
                return result;
            };
        }
        // Fallback for navigation paths not covered above.
        window.setInterval(syncRoute, 2000);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', mount, { once: true });
    } else {
        mount();
    }
})();

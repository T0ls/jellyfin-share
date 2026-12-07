/* Add share controls to Jellyfin Web item details pages. */
(() => {
    'use strict';

    const script = document.currentScript;
    if (!script || document.getElementById('jellyfin-share-control')) return;
    const base = new URL('./api/items/', script.src);
    if (base.origin !== location.origin) return;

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

    async function request(item, signal, change) {
        const token = sessionToken(item);
        if (!token) throw new Error('Sign in to Jellyfin to manage sharing.');
        const response = await fetch(new URL(item.id, base), {
            method: change ? 'POST' : 'GET',
            headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body: change ? JSON.stringify(change) : undefined,
            cache: 'no-store',
            credentials: 'omit',
            redirect: 'error',
            signal
        });
        const payload = await response.json().catch(() => null);
        if (!response.ok || !payload) {
            throw new Error(typeof payload?.detail === 'string' ? payload.detail : 'Sharing is temporarily unavailable.');
        }
        return payload;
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
                    const result = await request(item, signal, {
                        recipient: recipient.id ?? recipient.name, action: recipient.shared ? 'unshare' : 'share'
                    });
                    if (signal.aborted) return;
                    recipient.shared = result.shared;
                    label();
                    status.textContent = result.shared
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

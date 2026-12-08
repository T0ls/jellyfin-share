/* Add share controls to Jellyfin Web item details pages. */
(() => {
    'use strict';

    if (document.getElementById('jellyfin-share-control')) return;

    // Styled like the plugin's settings page: neutral greys over the current Jellyfin theme, accent #00a4dc.
    const style = document.createElement('style');
    style.id = 'jellyfin-share-style';
    style.textContent = `
        /* Only the icon until hovered or focused, then the label slides out. */
        #jellyfin-share-control { position: fixed; bottom: 1rem; right: 1rem; z-index: 1000; margin: 0;
            display: inline-flex; align-items: center; gap: 0; padding: 0.75em; border-radius: 2em;
            box-shadow: 0 0.2em 0.8em rgba(0, 0, 0, 0.4); transition: gap 0.2s ease, padding 0.2s ease; }
        #jellyfin-share-control .material-icons { font-size: 1.4em; }
        #jellyfin-share-control .jfs-control-label { max-width: 0; overflow: hidden; white-space: nowrap; opacity: 0;
            transition: max-width 0.25s ease, opacity 0.2s ease; }
        #jellyfin-share-control:hover, #jellyfin-share-control:focus-visible {
            gap: 0.5em; padding: 0.75em 1.2em 0.75em 0.9em; }
        #jellyfin-share-control:hover .jfs-control-label,
        #jellyfin-share-control:focus-visible .jfs-control-label { max-width: 12em; opacity: 1; }
        @media (prefers-reduced-motion: reduce) {
            #jellyfin-share-control, #jellyfin-share-control .jfs-control-label { transition: none; }
        }
        .jfs-dialog { padding: 0; width: min(92vw, 28rem); max-height: 80vh; overflow: hidden; margin: 10vh auto auto;
            border: 1px solid rgba(128, 128, 128, 0.35); border-radius: 0.5em;
            box-shadow: 0 0.5em 2em rgba(0, 0, 0, 0.5); }
        .jfs-dialog[open] { display: flex; flex-direction: column; }
        .jfs-dialog [hidden] { display: none !important; }
        .jfs-dialog::backdrop { background: rgba(0, 0, 0, 0.6); }
        .jfs-header { display: flex; align-items: flex-start; gap: 0.8em; padding: 0.9em 1.2em;
            background: rgba(128, 128, 128, 0.16); border-bottom: 1px solid rgba(128, 128, 128, 0.3); }
        .jfs-heading { flex: 1; min-width: 0; }
        .jfs-title { margin: 0; font-size: 1.2em; font-weight: 600; }
        .jfs-subtitle { display: flex; flex-wrap: wrap; align-items: center; gap: 0.3em 0.6em; margin: 0.3em 0 0;
            font-size: 0.9em; }
        .jfs-subtitle:empty { display: none; }
        .jfs-item-name { opacity: 0.8; overflow-wrap: anywhere; }
        .jfs-badge { font-size: 0.75em; padding: 0.15em 0.7em; border-radius: 1em; white-space: nowrap;
            background: rgba(128, 128, 128, 0.3); letter-spacing: 0.04em; text-transform: uppercase; }
        .jfs-badge-shared { background: #00a4dc; color: #fff; }
        .jfs-close { flex: none; margin: -0.3em -0.5em 0 0; padding: 0.2em 0.4em; border: 0; border-radius: 0.25em;
            background: none; color: inherit; font: inherit; font-size: 1.4em; line-height: 1; cursor: pointer;
            opacity: 0.7; }
        .jfs-close:hover, .jfs-close:focus-visible { opacity: 1; background: rgba(128, 128, 128, 0.2); }
        .jfs-body { padding: 0.4em 1.2em 1.2em; overflow-y: auto; }
        .jfs-search { display: block; width: 100%; box-sizing: border-box; margin: 0.8em 0 0.2em; padding: 0.55em 0.8em;
            border: 1px solid rgba(128, 128, 128, 0.35); border-radius: 0.25em; background: rgba(128, 128, 128, 0.1);
            color: inherit; font: inherit; }
        .jfs-search:focus { outline: none; border-color: #00a4dc; }
        .jfs-list { list-style: none; margin: 0; padding: 0; }
        .jfs-row { display: flex; align-items: center; gap: 0.8em; padding: 0.7em 0;
            border-bottom: 1px solid rgba(128, 128, 128, 0.2); }
        .jfs-row:last-child { border-bottom: 0; }
        .jfs-avatar { flex: none; position: relative; display: grid; place-items: center; width: 2.4em; height: 2.4em;
            border-radius: 50%; overflow: hidden; background: rgba(128, 128, 128, 0.3); font-weight: 600; }
        .jfs-avatar img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
        .jfs-who { flex: 1; min-width: 0; }
        .jfs-name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .jfs-state { display: block; margin-top: 0.15em; font-size: 0.85em; opacity: 0.7; }
        .jfs-row .jfs-action { flex: none; min-width: 6.5em; margin: 0; padding: 0.55em 1em; font-size: 0.9em; }
        .jfs-footer { padding: 0 1.2em 1em; }
        .jfs-footer:has(.jfs-message:empty) { display: none; }
        .jfs-message { margin: 0; padding: 0.6em 0.9em; border-left: 3px solid rgba(128, 128, 128, 0.6);
            border-radius: 0.25em; background: rgba(128, 128, 128, 0.12); }
        .jfs-message:empty { display: none; }
        .jfs-message.jfs-error { border-left-color: #ff9800; background: rgba(255, 152, 0, 0.12); }
        .jfs-message.jfs-success { border-left-color: #00a4dc; background: rgba(0, 164, 220, 0.12); }
        .jfs-empty { margin: 1.2em 0 0.4em; text-align: center; opacity: 0.7; }
    `;

    const control = document.createElement('button');
    control.id = 'jellyfin-share-control';
    control.type = 'button';
    control.className = 'raised button-submit emby-button';
    const controlIcon = document.createElement('span');
    controlIcon.className = 'material-icons share';
    controlIcon.setAttribute('aria-hidden', 'true');
    const controlLabel = document.createElement('span');
    controlLabel.className = 'jfs-control-label';
    controlLabel.textContent = 'Manage sharing';
    // The label is hidden until hover, so name the button for screen readers.
    control.setAttribute('aria-label', 'Manage sharing');
    control.append(controlIcon, controlLabel);
    control.style.display = 'none';

    const dialog = document.createElement('dialog');
    dialog.className = 'jfs-dialog';
    dialog.setAttribute('aria-labelledby', 'jellyfin-share-title');
    const header = document.createElement('div');
    header.className = 'jfs-header';
    const heading = document.createElement('div');
    heading.className = 'jfs-heading';
    const title = document.createElement('h2');
    title.id = 'jellyfin-share-title';
    title.className = 'jfs-title';
    title.textContent = 'Manage sharing';
    const subtitle = document.createElement('p');
    subtitle.className = 'jfs-subtitle';
    heading.append(title, subtitle);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'jfs-close';
    close.setAttribute('aria-label', 'Close');
    close.textContent = '×';
    close.addEventListener('click', () => dialog.close());
    header.append(heading, close);
    const body = document.createElement('div');
    body.className = 'jfs-body';
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'jfs-search';
    search.placeholder = 'Search users';
    search.setAttribute('aria-label', 'Search users');
    search.hidden = true;
    const rows = document.createElement('ul');
    rows.className = 'jfs-list';
    const empty = document.createElement('p');
    empty.className = 'jfs-empty';
    empty.hidden = true;
    const status = document.createElement('p');
    status.className = 'jfs-message';
    status.setAttribute('role', 'status');
    body.append(search, rows, empty);
    // Outside the scrolling list, so results stay visible next to the row that was changed.
    const footer = document.createElement('div');
    footer.className = 'jfs-footer';
    footer.append(status);
    dialog.append(header, body, footer);
    // Close when clicking the backdrop, outside the dialog box.
    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const box = dialog.getBoundingClientRect();
        if (event.clientX < box.left || event.clientX > box.right ||
            event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });

    function setStatus(text, kind) {
        status.textContent = text;
        status.classList.toggle('jfs-error', kind === 'error');
        status.classList.toggle('jfs-success', kind === 'success');
    }

    // Follow the active Jellyfin theme, light or dark.
    function applyTheme() {
        const page = getComputedStyle(document.body);
        const transparent = /^(?:transparent|rgba\(0, 0, 0, 0\))$/.test(page.backgroundColor);
        dialog.style.backgroundColor = transparent ? '#202020' : page.backgroundColor;
        dialog.style.color = transparent ? '#fff' : page.color;
    }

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
        const path = `JellyfinShare/Items/${encodeURIComponent(item.id)}` +
            (change ? `/Shares/${encodeURIComponent(change.recipient.id)}` : '');
        const { response, payload } = await send(pluginUrl(item, path), {
            method: change ? (change.share ? 'PUT' : 'DELETE') : 'GET',
            headers: { Authorization: `MediaBrowser Token="${token}"` }
        }, signal);
        if (!response.ok || !Array.isArray(payload?.recipients)) throw failure(response, payload);
        return payload;
    }

    let controller;
    dialog.addEventListener('close', () => {
        if (!dialog.open) controller?.abort();
    });

    const KIND_LABELS = { movie: 'Movie', series: 'Series' };

    function avatar(recipient, item) {
        const box = document.createElement('span');
        box.className = 'jfs-avatar';
        box.setAttribute('aria-hidden', 'true');
        box.textContent = (recipient.name.trim()[0] || '?').toUpperCase();
        const client = window.ApiClient;
        if (recipient.id && typeof client?.getUrl === 'function' &&
            (!item.serverId || client.serverId?.() === item.serverId)) {
            const image = document.createElement('img');
            image.alt = '';
            image.loading = 'lazy';
            image.addEventListener('error', () => image.remove(), { once: true });
            image.src = client.getUrl(`Users/${encodeURIComponent(recipient.id)}/Images/Primary`,
                { maxHeight: 96, quality: 90 });
            box.append(image);
        }
        return box;
    }

    function describe(item, result) {
        subtitle.replaceChildren();
        const kind = KIND_LABELS[result.kind];
        if (kind) {
            const badge = document.createElement('span');
            badge.className = 'jfs-badge';
            badge.textContent = kind;
            subtitle.append(badge);
        }
        const client = window.ApiClient;
        if (typeof client?.getItem !== 'function' || typeof client?.getCurrentUserId !== 'function' ||
            (item.serverId && client.serverId?.() !== item.serverId)) return;
        // Name the item that is actually shared: the series for a season or an episode.
        client.getItem(client.getCurrentUserId(), result.itemId || item.id).then(details => {
            if (typeof details?.Name !== 'string' || !dialog.open) return;
            const name = document.createElement('span');
            name.className = 'jfs-item-name';
            name.textContent = details.Name;
            subtitle.prepend(name);
        }).catch(() => {});
    }

    function renderRecipients(item, recipients, signal) {
        rows.replaceChildren();
        search.value = '';
        search.hidden = recipients.length < 7;
        empty.hidden = recipients.length > 0;
        empty.textContent = 'No other user can receive this item.';
        setStatus('');
        for (const recipient of recipients) {
            const row = document.createElement('li');
            row.className = 'jfs-row';
            const who = document.createElement('span');
            who.className = 'jfs-who';
            const name = document.createElement('span');
            name.className = 'jfs-name';
            name.textContent = recipient.name;
            const state = document.createElement('span');
            state.className = 'jfs-state';
            who.append(name, state);
            const button = document.createElement('button');
            button.type = 'button';
            const paint = busy => {
                state.replaceChildren();
                if (recipient.shared) {
                    const badge = document.createElement('span');
                    badge.className = 'jfs-badge jfs-badge-shared';
                    badge.textContent = 'Shared';
                    state.append(badge);
                } else {
                    state.textContent = 'Not shared';
                }
                button.className = `raised emby-button jfs-action${recipient.shared ? '' : ' button-submit'}`;
                button.textContent = busy ? (recipient.shared ? 'Unsharing…' : 'Sharing…')
                    : (recipient.shared ? 'Unshare' : 'Share');
                button.setAttribute('aria-label', `${recipient.shared ? 'Unshare' : 'Share'} with ${recipient.name}`);
            };
            paint(false);
            button.addEventListener('click', async () => {
                button.disabled = true;
                paint(true);
                setStatus('');
                try {
                    const result = await request(item, signal, { recipient, share: !recipient.shared });
                    if (signal.aborted) return;
                    const updated = result.recipients.find(other =>
                        recipient.id ? other.id === recipient.id : other.name === recipient.name);
                    if (updated) recipient.shared = updated.shared;
                    setStatus(recipient.shared ? `Shared with ${recipient.name}.`
                        : `No longer shared with ${recipient.name}.`, 'success');
                } catch (error) {
                    if (!signal.aborted) setStatus(error.message, 'error');
                } finally {
                    button.disabled = false;
                    paint(false);
                }
            });
            row.dataset.name = recipient.name.toLocaleLowerCase();
            row.append(avatar(recipient, item), who, button);
            rows.append(row);
        }
    }

    search.addEventListener('input', () => {
        const query = search.value.trim().toLocaleLowerCase();
        let shown = 0;
        for (const row of rows.children) {
            row.hidden = !row.dataset.name.includes(query);
            if (!row.hidden) shown++;
        }
        empty.hidden = shown > 0;
        empty.textContent = 'No user matches your search.';
    });

    control.addEventListener('click', async () => {
        const item = currentItem();
        if (!item) return;
        controller?.abort();
        controller = new AbortController();
        const { signal } = controller;
        rows.replaceChildren();
        subtitle.replaceChildren();
        search.hidden = true;
        empty.hidden = true;
        setStatus('Loading users…');
        applyTheme();
        dialog.showModal();
        try {
            const result = await request(item, signal);
            if (signal.aborted) return;
            describe(item, result);
            renderRecipients(item, result.recipients, signal);
        } catch (error) {
            if (!signal.aborted) setStatus(error.message, 'error');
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
        document.head.append(style);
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

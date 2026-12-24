/* Add share controls to Jellyfin Web item details pages. */
(() => {
    'use strict';

    if (document.getElementById('jellyfin-share-control')) return;

    // Styled like the plugin's settings page: neutral greys over the current Jellyfin theme, accent #00a4dc.
    const style = document.createElement('style');
    style.id = 'jellyfin-share-style';
    style.textContent = `
        /* Only the icon until hovered or focused, then the label slides out. */
        .jfs-control { position: fixed; bottom: 1rem; right: 1rem; z-index: 1000; margin: 0;
            display: inline-flex; align-items: center; gap: 0; padding: 0.75em; border-radius: 2em;
            box-shadow: 0 0.2em 0.8em rgba(0, 0, 0, 0.4); transition: gap 0.2s ease, padding 0.2s ease; }
        .jfs-control .material-icons { font-size: 1.4em; }
        .jfs-control .jfs-control-label { max-width: 0; overflow: hidden; white-space: nowrap; opacity: 0;
            transition: max-width 0.25s ease, opacity 0.2s ease; }
        .jfs-control:hover, .jfs-control:focus-visible {
            gap: 0.5em; padding: 0.75em 1.2em 0.75em 0.9em; }
        .jfs-control:hover .jfs-control-label,
        .jfs-control:focus-visible .jfs-control-label { max-width: 12em; opacity: 1; }
        @media (prefers-reduced-motion: reduce) {
            .jfs-control, .jfs-control .jfs-control-label { transition: none; }
        }
        .jfs-dialog { padding: 0; width: min(94vw, 44rem); max-height: 88vh; overflow: hidden; margin: 6vh auto auto;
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
        /* White on Jellyfin's blue is too faint on a light dialog: a darker blue keeps 4.5:1. */
        .jfs-light .jfs-badge-shared { background: #0077a8; }
        .jfs-close { flex: none; margin: -0.3em -0.5em 0 0; padding: 0.2em 0.4em; border: 0; border-radius: 0.25em;
            background: none; color: inherit; font: inherit; font-size: 1.4em; line-height: 1; cursor: pointer;
            opacity: 0.7; }
        .jfs-close:hover, .jfs-close:focus-visible { opacity: 1; background: rgba(128, 128, 128, 0.2); }
        /* The dialog focuses the close button when it opens; show a ring only for keyboard focus. */
        .jfs-close:focus:not(:focus-visible) { outline: none; }
        .jfs-body { padding: 0.4em 1.2em 1.2em; overflow-y: auto; }
        .jfs-search { display: block; width: 100%; box-sizing: border-box; margin: 0.8em 0 0.2em; padding: 0.55em 0.8em;
            border: 1px solid rgba(128, 128, 128, 0.35); border-radius: 0.25em; background: rgba(128, 128, 128, 0.1);
            color: inherit; font: inherit; }
        .jfs-search:focus { outline: none; border-color: #00a4dc; }
        .jfs-search-box { position: relative; display: block; margin: 0.8em 0 0.2em; }
        .jfs-search-box:has(.jfs-search[hidden]) { display: none; }
        .jfs-search-box .jfs-search { margin: 0; padding-left: 2.3em; }
        .jfs-search-icon { position: absolute; left: 0.55em; top: 50%; transform: translateY(-50%);
            font-size: 1.25em; opacity: 0.6; pointer-events: none; }
        .jfs-list { list-style: none; margin: 0; padding: 0; }
        .jfs-row { display: flex; align-items: center; gap: 0.8em; padding: 0.7em 0;
            border-bottom: 1px solid rgba(128, 128, 128, 0.2); }
        .jfs-row:last-child { border-bottom: 0; }
        .jfs-avatar { flex: none; position: relative; display: grid; place-items: center; width: 2.4em; height: 2.4em;
            border-radius: 50%; overflow: hidden; background: rgba(128, 128, 128, 0.3); font-weight: 600; }
        .jfs-avatar img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
        .jfs-who { flex: 1; min-width: 0; }
        /* Viewers of a copy overlap by 40%, like co-authors on GitHub, with the recipient on top. On hover or
           focus they spread out over the text instead of widening the row, so nothing beside them moves. */
        .jfs-stack { flex: none; display: flex; align-items: center; outline: none; }
        /* Opaque, so an avatar never shows the one beneath it through its translucent grey. */
        .jfs-stack .jfs-avatar { margin-left: -0.95em; box-shadow: 0 0 0 2px var(--jfs-bg, #202020);
            background: linear-gradient(rgba(128, 128, 128, 0.3), rgba(128, 128, 128, 0.3)), var(--jfs-bg, #202020);
            transition: transform 0.2s ease; }
        .jfs-stack .jfs-avatar:first-child { margin-left: 0; }
        .jfs-stack:hover .jfs-avatar, .jfs-stack:focus-visible .jfs-avatar {
            transform: translateX(calc(var(--jfs-i, 0) * 1.2em)); }
        .jfs-stack:focus-visible .jfs-avatar:first-child { box-shadow: 0 0 0 2px var(--jfs-bg, #202020),
            0 0 0 4px #00a4dc; }
        @media (prefers-reduced-motion: reduce) { .jfs-stack .jfs-avatar { transition: none; } }
        .jfs-also { display: block; margin-top: 0.2em; }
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
        .jfs-poster { flex: none; position: relative; display: grid; place-items: center; width: 2.4em; height: 3.6em;
            border-radius: 0.2em; overflow: hidden; background: rgba(128, 128, 128, 0.3); font-weight: 600; }
        .jfs-poster img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
        .jfs-select { appearance: auto; }
        .jfs-select option { color: #000; }
        .jfs-more { display: block; margin: 0.8em auto 0; }
        .jfs-field { display: flex; align-items: center; gap: 0.6em; margin: 0.45em 0; cursor: pointer; }
        .jfs-field input { flex: none; width: 1.1em; height: 1.1em; margin: 0; accent-color: #00a4dc; }
        .jfs-field:has(input:disabled) { cursor: default; opacity: 0.6; }
        .jfs-setting { display: block; }
        .jfs-library { padding: 0.9em 0; border-bottom: 1px solid rgba(128, 128, 128, 0.2); }
        .jfs-library-name { margin: 0 0 0.4em; font-size: 1.05em; font-weight: 600; }
        .jfs-audience { margin-left: 1.7em; }
        .jfs-users { margin-left: 1.7em; }
        .jfs-summary { display: grid; grid-template-columns: max-content 1fr; gap: 0.25em 1em; margin: 0.8em 0 0;
            padding: 0.6em 0.8em; border-radius: 0.25em; background: rgba(128, 128, 128, 0.12); font-size: 0.9em; }
        .jfs-summary dt { opacity: 0.7; }
        .jfs-summary dd { margin: 0; overflow-wrap: anywhere; }
        .jfs-summary .jfs-problem { grid-column: 1 / -1; color: #ff9800; }
        .jfs-save-row { list-style: none; padding-top: 1em; text-align: right; }
        /* Jellyfin's button style shows no disabled state: say there is nothing to save yet. */
        .jfs-dialog .jfs-save:disabled { opacity: 0.5; cursor: default; }
        .jfs-dialog-catalog .jfs-poster { width: 4em; height: 6em; }
    `;

    // --- Languages ------------------------------------------------------------------------------
    // Every language has every key of en (tests/test_client.py checks). {name} placeholders are filled by t().
    // STRINGS start
    const STRINGS = {
        en: {
            listSeparator: ', ',
            manageSharing: 'Manage sharing', borrow: 'Borrow', close: 'Close', search: 'Search',
            searchUsers: 'Search users', searchTitles: 'Search titles', library: 'Library', showMore: 'Show more',
            loading: 'Loading…', loadingUsers: 'Loading users…', loadingLibraries: 'Loading libraries…',
            sessionExpired: 'Your Jellyfin session has expired. Sign in again.',
            unavailable: 'Sharing is temporarily unavailable.',
            signIn: 'Sign in to Jellyfin to manage sharing.',
            movie: 'Movie', series: 'Series',
            seenBy: 'Seen by {names}', alsoSeenBy: 'Also seen by {names}',
            shared: 'Shared', borrowed: 'Borrowed', notShared: 'Not shared', sharedWithYou: 'Shared with you',
            pausedVia: "Paused: sees {name}'s copy", seesVia: "Already sees {name}'s copy",
            noRecipients: 'No other user can receive this item.', noUserMatches: 'No user matches your search.',
            share: 'Share', unshare: 'Unshare', sharing: 'Sharing…', unsharing: 'Unsharing…',
            shareWith: 'Share with {name}', unshareWith: 'Unshare with {name}',
            sharedWith: 'Shared with {name}.', noLongerShared: 'No longer shared with {name}.',
            borrowedFrom: 'Borrowed from {name}', borrowedFromUnknown: 'Borrowed from another library',
            sharedBy: 'Shared by {name}', sharedByUnknown: 'Shared by another user',
            returnRemoves: 'Returning removes it from this library. The original stays.',
            lockedInLibrary: 'It is in a library. Only the owners of this library can remove it.',
            lockedCopy: "It is {name}'s copy. Only the owners of this library can remove it.",
            return: 'Return', returning: 'Returning…', returned: 'Returned',
            returnedNote: 'Returned. It disappears from your library after the next scan.',
            inLibraryOf: "In {name}'s library", available: 'Available', borrowing: 'Borrowing…',
            borrowTitle: 'Borrow {name}', returnTitle: 'Return {name}',
            borrowedTitle: 'Borrowed {name}. It appears in {library} shortly.',
            borrowedTitleYourLibrary: 'Borrowed {name}. It appears in your library shortly.',
            returnedTitle: 'Returned {name}.',
            keep: 'Keep', keeping: 'Keeping…', kept: 'Kept', copying: 'copying…', keepTitle: 'Keep a copy of {name}',
            keepStarted: 'Copying {name} into your library. It stays playable meanwhile.',
            keepFailed: 'The copy failed. Try Keep again.',
            noTitleMatches: 'No title matches your search.', nothingToLend: 'This library has nothing to lend.',
            noLentLibrary: 'No library is lent to you at the moment.',
            reason_owns_no_library: 'owns no library of this kind',
            reason_opens_library: 'can already open this library',
            reason_all_libraries: 'has access to all libraries',
            reason_no_receiving_library: 'owns no library of this kind that receives',
            nobody: 'nobody', deletedUser: 'Deleted user', userWithReason: '{name} ({reason})', receiverFrom: '{name} (from {names})',
            onlyFromChosen: 'Only from chosen users (otherwise from everyone)',
            onlyToChosen: 'Only to chosen users (otherwise to everyone who can borrow)',
            owners: 'Owners', viewers: 'Viewers', receivesFor: 'Receives shares for', canBorrow: 'Can borrow',
            showButtons: 'Show the Share and Borrow buttons',
            buttonsShown: 'The Share and Borrow buttons are shown.',
            buttonsHidden: 'The Share and Borrow buttons are hidden. Turn them back on here.',
            ownNoLibrary: 'You own no library. An administrator chooses library owners.',
            adminManages: 'An administrator manages the settings of your libraries.',
            lendsKeep: 'Borrowers can keep a copy (it uses their disk space)',
            lendsUnlisted: 'Only through links, such as Jellyseerr (not in the Borrow catalog)',
            receivesShares: 'Receives shares', lends: 'Lends: users can borrow from it',
            save: 'Save', saving: 'Saving…', saved: 'Saved.',
            settingsConflict: 'Your library settings changed in the meantime. Close and reopen this window to see them.',
        },
        it: {
            listSeparator: ', ',
            manageSharing: 'Gestisci condivisione', borrow: 'Prendi in prestito', close: 'Chiudi', search: 'Cerca',
            searchUsers: 'Cerca utenti', searchTitles: 'Cerca titoli', library: 'Libreria', showMore: 'Mostra altri',
            loading: 'Caricamento…', loadingUsers: 'Caricamento utenti…', loadingLibraries: 'Caricamento librerie…',
            sessionExpired: 'La sessione di Jellyfin è scaduta. Accedi di nuovo.',
            unavailable: 'La condivisione non è disponibile al momento.',
            signIn: 'Accedi a Jellyfin per gestire la condivisione.',
            movie: 'Film', series: 'Serie',
            seenBy: 'Visto da {names}', alsoSeenBy: 'Visto anche da {names}',
            shared: 'Condiviso', borrowed: 'In prestito', notShared: 'Non condiviso', sharedWithYou: 'Condiviso con te',
            pausedVia: 'In pausa: vede la copia di {name}', seesVia: 'Vede già la copia di {name}',
            noRecipients: 'Nessun altro utente può ricevere questo elemento.',
            noUserMatches: 'Nessun utente corrisponde alla ricerca.',
            share: 'Condividi', unshare: 'Revoca', sharing: 'Condivisione…', unsharing: 'Revoca…',
            shareWith: 'Condividi con {name}', unshareWith: 'Revoca la condivisione con {name}',
            sharedWith: 'Condiviso con {name}.', noLongerShared: 'Non più condiviso con {name}.',
            borrowedFrom: 'In prestito da {name}', borrowedFromUnknown: "In prestito da un'altra libreria",
            sharedBy: 'Condiviso da {name}', sharedByUnknown: 'Condiviso da un altro utente',
            returnRemoves: "Restituendolo lo togli da questa libreria. L'originale resta.",
            lockedInLibrary: 'Si trova in una libreria. Solo i proprietari di questa libreria possono rimuoverlo.',
            lockedCopy: 'È la copia di {name}. Solo i proprietari di questa libreria possono rimuoverla.',
            return: 'Restituisci', returning: 'Restituzione…', returned: 'Restituito',
            returnedNote: 'Restituito. Sparisce dalla tua libreria dopo la prossima scansione.',
            inLibraryOf: 'Nella libreria di {name}', available: 'Disponibile', borrowing: 'Prestito in corso…',
            borrowTitle: 'Prendi in prestito {name}', returnTitle: 'Restituisci {name}',
            borrowedTitle: '{name} preso in prestito. A breve compare in {library}.',
            borrowedTitleYourLibrary: '{name} preso in prestito. A breve compare nella tua libreria.',
            returnedTitle: '{name} restituito.',
            keep: 'Tieni', keeping: 'Copia…', kept: 'Tenuto', copying: 'copia in corso…', keepTitle: 'Tieni una copia di {name}',
            keepStarted: 'Copio {name} nella tua libreria. Intanto resta guardabile.',
            keepFailed: 'Copia non riuscita. Riprova con Tieni.',
            noTitleMatches: 'Nessun titolo corrisponde alla ricerca.',
            nothingToLend: 'Questa libreria non ha nulla da prestare.',
            noLentLibrary: 'Al momento non ti viene prestata nessuna libreria.',
            reason_owns_no_library: 'non possiede librerie di questo tipo',
            reason_opens_library: 'può già aprire questa libreria',
            reason_all_libraries: 'ha accesso a tutte le librerie',
            reason_no_receiving_library: 'non possiede librerie di questo tipo che ricevono',
            nobody: 'nessuno', deletedUser: 'Utente eliminato', userWithReason: '{name} ({reason})', receiverFrom: '{name} (da {names})',
            onlyFromChosen: 'Solo dagli utenti scelti (altrimenti da tutti)',
            onlyToChosen: 'Solo agli utenti scelti (altrimenti a tutti quelli che possono prendere in prestito)',
            owners: 'Proprietari', viewers: 'Utenti con accesso', receivesFor: 'Riceve condivisioni per',
            canBorrow: 'Possono prendere in prestito',
            showButtons: 'Mostra i pulsanti di condivisione e prestito',
            buttonsShown: 'I pulsanti di condivisione e prestito sono visibili.',
            buttonsHidden: 'I pulsanti di condivisione e prestito sono nascosti. Puoi riattivarli da qui.',
            ownNoLibrary: 'Non possiedi nessuna libreria. I proprietari delle librerie li sceglie un amministratore.',
            adminManages: 'Le impostazioni delle tue librerie le gestisce un amministratore.',
            lendsKeep: 'Chi prende in prestito può tenerne una copia (usa il suo spazio)',
            lendsUnlisted: 'Solo tramite link, per esempio da Jellyseerr (non nel catalogo)',
            receivesShares: 'Riceve condivisioni', lends: 'Presta: gli utenti possono prendere in prestito da qui',
            save: 'Salva', saving: 'Salvataggio…', saved: 'Salvato.',
            settingsConflict: 'Le impostazioni delle librerie sono cambiate nel frattempo. Chiudi e riapri questa '
                + 'finestra per vederle.',
        },
        es: {
            listSeparator: ', ',
            manageSharing: 'Gestionar uso compartido', borrow: 'Tomar prestado', close: 'Cerrar', search: 'Buscar',
            searchUsers: 'Buscar usuarios', searchTitles: 'Buscar títulos', library: 'Biblioteca',
            showMore: 'Mostrar más',
            loading: 'Cargando…', loadingUsers: 'Cargando usuarios…', loadingLibraries: 'Cargando bibliotecas…',
            sessionExpired: 'Tu sesión de Jellyfin ha caducado. Vuelve a iniciar sesión.',
            unavailable: 'El uso compartido no está disponible en este momento.',
            signIn: 'Inicia sesión en Jellyfin para gestionar el uso compartido.',
            movie: 'Película', series: 'Serie',
            seenBy: 'Visto por {names}', alsoSeenBy: 'También visto por {names}',
            shared: 'Compartido', borrowed: 'Prestado', notShared: 'No compartido', sharedWithYou: 'Compartido contigo',
            pausedVia: 'En pausa: ve la copia de {name}', seesVia: 'Ya ve la copia de {name}',
            noRecipients: 'Ningún otro usuario puede recibir este elemento.',
            noUserMatches: 'Ningún usuario coincide con la búsqueda.',
            share: 'Compartir', unshare: 'Retirar', sharing: 'Compartiendo…', unsharing: 'Retirando…',
            shareWith: 'Compartir con {name}', unshareWith: 'Dejar de compartir con {name}',
            sharedWith: 'Compartido con {name}.', noLongerShared: 'Ya no se comparte con {name}.',
            borrowedFrom: 'Tomado prestado de {name}', borrowedFromUnknown: 'Tomado prestado de otra biblioteca',
            sharedBy: 'Compartido por {name}', sharedByUnknown: 'Compartido por otro usuario',
            returnRemoves: 'Al devolverlo se quita de esta biblioteca. El original se conserva.',
            lockedInLibrary: 'Está en una biblioteca. Solo los propietarios de esta biblioteca pueden quitarlo.',
            lockedCopy: 'Es la copia de {name}. Solo los propietarios de esta biblioteca pueden quitarla.',
            return: 'Devolver', returning: 'Devolviendo…', returned: 'Devuelto',
            returnedNote: 'Devuelto. Desaparece de tu biblioteca tras el próximo escaneo.',
            inLibraryOf: 'En la biblioteca de {name}', available: 'Disponible', borrowing: 'Tomando prestado…',
            borrowTitle: 'Tomar prestado {name}', returnTitle: 'Devolver {name}',
            borrowedTitle: 'Has tomado prestado {name}. Aparecerá en breve en {library}.',
            borrowedTitleYourLibrary: 'Has tomado prestado {name}. Aparecerá en breve en tu biblioteca.',
            returnedTitle: 'Has devuelto {name}.',
            keep: 'Conservar', keeping: 'Copiando…', kept: 'Conservado', copying: 'copiando…', keepTitle: 'Conservar una copia de {name}',
            keepStarted: 'Copiando {name} en tu biblioteca. Mientras tanto se puede seguir viendo.',
            keepFailed: 'La copia falló. Vuelve a pulsar Conservar.',
            noTitleMatches: 'Ningún título coincide con la búsqueda.',
            nothingToLend: 'Esta biblioteca no tiene nada que prestar.',
            noLentLibrary: 'Ahora mismo no tienes ninguna biblioteca prestada.',
            reason_owns_no_library: 'no es propietario de ninguna biblioteca de este tipo',
            reason_opens_library: 'ya puede abrir esta biblioteca',
            reason_all_libraries: 'tiene acceso a todas las bibliotecas',
            reason_no_receiving_library: 'no es propietario de ninguna biblioteca de este tipo que reciba',
            nobody: 'nadie', deletedUser: 'Usuario eliminado', userWithReason: '{name} ({reason})', receiverFrom: '{name} (de {names})',
            onlyFromChosen: 'Solo de los usuarios elegidos (si no, de todos)',
            onlyToChosen: 'Solo a los usuarios elegidos (si no, a todos los que pueden tomar prestado)',
            owners: 'Propietarios', viewers: 'Usuarios con acceso', receivesFor: 'Recibe contenido compartido para',
            canBorrow: 'Pueden tomar prestado',
            showButtons: 'Mostrar los botones para compartir y tomar prestado',
            buttonsShown: 'Los botones para compartir y tomar prestado están visibles.',
            buttonsHidden: 'Los botones para compartir y tomar prestado están ocultos. Puedes volver a activarlos '
                + 'aquí.',
            ownNoLibrary: 'No eres propietario de ninguna biblioteca. Un administrador elige a los propietarios.',
            adminManages: 'Un administrador gestiona la configuración de tus bibliotecas.',
            lendsKeep: 'Quien toma prestado puede conservar una copia (usa su espacio)',
            lendsUnlisted: 'Solo mediante enlaces, por ejemplo desde Jellyseerr (no en el catálogo)',
            receivesShares: 'Recibe contenido compartido', lends: 'Presta: los usuarios pueden tomar prestado de ella',
            save: 'Guardar', saving: 'Guardando…', saved: 'Guardado.',
            settingsConflict: 'La configuración de tus bibliotecas cambió mientras tanto. Cierra y vuelve a abrir '
                + 'esta ventana para verla.',
        },
        'zh-CN': {
            listSeparator: '、',
            manageSharing: '管理共享', borrow: '借用', close: '关闭', search: '搜索',
            searchUsers: '搜索用户', searchTitles: '搜索标题', library: '媒体库', showMore: '显示更多',
            loading: '正在加载…', loadingUsers: '正在加载用户…', loadingLibraries: '正在加载媒体库…',
            sessionExpired: 'Jellyfin 会话已过期，请重新登录。',
            unavailable: '共享功能暂时不可用。',
            signIn: '请登录 Jellyfin 以管理共享。',
            movie: '电影', series: '剧集',
            seenBy: '可见用户：{names}', alsoSeenBy: '{names} 也能看到',
            shared: '已共享', borrowed: '已借用', notShared: '未共享', sharedWithYou: '与你共享',
            pausedVia: '已暂停：正在使用 {name} 的副本', seesVia: '已能看到 {name} 的副本',
            noRecipients: '没有其他用户可以接收此项目。', noUserMatches: '没有匹配的用户。',
            share: '共享', unshare: '取消共享', sharing: '正在共享…', unsharing: '正在取消…',
            shareWith: '与 {name} 共享', unshareWith: '取消与 {name} 共享',
            sharedWith: '已与 {name} 共享。', noLongerShared: '已取消与 {name} 共享。',
            borrowedFrom: '借自 {name}', borrowedFromUnknown: '借自其他媒体库',
            sharedBy: '由 {name} 共享', sharedByUnknown: '由其他用户共享',
            returnRemoves: '归还后会从此媒体库中移除，原始文件保留。',
            lockedInLibrary: '它位于某个媒体库中，只有该媒体库的所有者可以移除。',
            lockedCopy: '这是 {name} 的副本，只有此媒体库的所有者可以移除。',
            return: '归还', returning: '正在归还…', returned: '已归还',
            returnedNote: '已归还。下次扫描后会从你的媒体库中消失。',
            inLibraryOf: '在 {name} 的媒体库中', available: '可借用', borrowing: '正在借用…',
            borrowTitle: '借用 {name}', returnTitle: '归还 {name}',
            borrowedTitle: '已借用 {name}，稍后会出现在 {library} 中。',
            borrowedTitleYourLibrary: '已借用 {name}，稍后会出现在你的媒体库中。',
            returnedTitle: '已归还 {name}。',
            keep: '保留', keeping: '正在复制…', kept: '已保留', copying: '正在复制…', keepTitle: '保留 {name} 的副本',
            keepStarted: '正在将 {name} 复制到你的媒体库，期间仍可播放。',
            keepFailed: '复制失败，请再次点击保留。',
            noTitleMatches: '没有匹配的标题。', nothingToLend: '此媒体库没有可出借的内容。',
            noLentLibrary: '目前没有向你出借的媒体库。',
            reason_owns_no_library: '没有此类型的媒体库',
            reason_opens_library: '已能打开此媒体库',
            reason_all_libraries: '可访问所有媒体库',
            reason_no_receiving_library: '没有接收共享的此类型媒体库',
            nobody: '无', deletedUser: '已删除的用户', userWithReason: '{name}（{reason}）', receiverFrom: '{name}（来自 {names}）',
            onlyFromChosen: '仅接收所选用户的共享（否则接收所有人的共享）',
            onlyToChosen: '仅出借给所选用户（否则出借给所有可借用的用户）',
            owners: '所有者', viewers: '可访问的用户', receivesFor: '为以下用户接收共享', canBorrow: '可借用的用户',
            showButtons: '显示共享和借用按钮',
            buttonsShown: '共享和借用按钮已显示。',
            buttonsHidden: '共享和借用按钮已隐藏，可在此处重新开启。',
            ownNoLibrary: '你没有任何媒体库。媒体库所有者由管理员指定。',
            adminManages: '你的媒体库设置由管理员管理。',
            lendsKeep: '借用者可以保留副本（占用其磁盘空间）',
            lendsUnlisted: '仅通过链接借用，例如来自 Jellyseerr（不在借用目录中）',
            receivesShares: '接收共享', lends: '出借：用户可以从中借用',
            save: '保存', saving: '正在保存…', saved: '已保存。',
            settingsConflict: '你的媒体库设置已被更改。请关闭并重新打开此窗口查看。',
        },
    };
    // Errors by the plugin API's code. English keeps the sidecar's own message, which names users and libraries;
    // other languages translate the codes whose messages all mean the same, and show the rest in English.
    const ERRORS = {
        it: {
            not_ready: 'La condivisione non è ancora pronta. Riprova tra poco.',
            jellyfin_unavailable: 'Jellyfin non risponde. Riprova tra poco.',
            not_participant: 'Non possiedi nessuna libreria di film o serie, quindi non puoi condividere. I '
                + 'proprietari delle librerie li sceglie un amministratore.',
            owner_editing_disabled: 'Le impostazioni delle tue librerie le gestisce un amministratore.',
            not_owner: 'Solo i proprietari della libreria possono farlo.',
            unsupported_item: 'Si possono condividere e prendere in prestito solo film e serie TV.',
            not_lendable: 'Non puoi prendere in prestito questo elemento.',
            item_unavailable: 'Questo elemento non è disponibile.',
            original_missing: 'Il file originale non esiste più.',
            already_visible: "Questo utente vede già l'elemento tramite la copia di un altro utente.",
            invalid_recipient: "Questo utente non può ricevere l'elemento.",
            no_target_library: 'Questo utente non ha una libreria di questo tipo che riceve condivisioni da te.',
            not_shared: 'Questo elemento non è condiviso con questo utente.',
        },
        es: {
            not_ready: 'El uso compartido aún no está listo. Inténtalo de nuevo en un momento.',
            jellyfin_unavailable: 'Jellyfin no responde. Inténtalo de nuevo en un momento.',
            not_participant: 'No eres propietario de ninguna biblioteca de películas o series, así que no puedes '
                + 'compartir. Un administrador elige a los propietarios.',
            owner_editing_disabled: 'Un administrador gestiona la configuración de tus bibliotecas.',
            not_owner: 'Solo los propietarios de la biblioteca pueden hacerlo.',
            unsupported_item: 'Solo se pueden compartir y tomar prestadas películas y series.',
            not_lendable: 'No puedes tomar prestado este elemento.',
            item_unavailable: 'Este elemento no está disponible.',
            original_missing: 'El archivo original ya no existe.',
            already_visible: 'Este usuario ya ve el elemento a través de la copia de otro usuario.',
            invalid_recipient: 'Este usuario no puede recibir el elemento.',
            no_target_library: 'Este usuario no tiene ninguna biblioteca de este tipo que reciba contenido '
                + 'compartido por ti.',
            not_shared: 'Este elemento no se comparte con este usuario.',
        },
        'zh-CN': {
            not_ready: '共享功能尚未就绪，请稍后重试。',
            jellyfin_unavailable: '无法连接 Jellyfin，请稍后重试。',
            not_participant: '你没有电影或剧集媒体库，因此无法共享。媒体库所有者由管理员指定。',
            owner_editing_disabled: '你的媒体库设置由管理员管理。',
            not_owner: '只有媒体库的所有者可以执行此操作。',
            unsupported_item: '只能共享和借用电影与剧集。',
            not_lendable: '你无法借用此项目。',
            item_unavailable: '此项目不可用。',
            original_missing: '原始文件已不存在。',
            already_visible: '此用户已通过其他用户的副本看到此项目。',
            invalid_recipient: '此用户无法接收此项目。',
            no_target_library: '此用户没有接收你共享内容的此类型媒体库。',
            not_shared: '此项目未与此用户共享。',
        },
    };
    // STRINGS end

    // Jellyfin Web sets <html lang> to the display language in the user's settings, or the browser's.
    function detectLanguage() {
        const chosen = String(document.documentElement?.lang || window.navigator?.language || '').toLowerCase();
        // Simplified Chinese only: Traditional (zh-tw, zh-hk) falls back to English.
        if (/^zh(?:$|-(?:cn|sg|hans))/.test(chosen)) return 'zh-CN';
        const base = chosen.split('-')[0];
        return base !== 'zh' && STRINGS[base] ? base : 'en';
    }
    let lang = detectLanguage();

    function t(key, params = {}) {
        const text = STRINGS[lang][key] ?? STRINGS.en[key] ?? key;
        return text.replace(/\{(\w+)\}/g, (match, name) => (name in params ? String(params[name]) : match));
    }

    function joinNames(values) {
        return values.join(t('listSeparator'));
    }

    function floatingButton(id, icon) {
        const button = document.createElement('button');
        button.id = id;
        button.type = 'button';
        button.className = 'raised button-submit emby-button jfs-control';
        const buttonIcon = document.createElement('span');
        buttonIcon.className = `material-icons ${icon}`;
        buttonIcon.setAttribute('aria-hidden', 'true');
        const buttonLabel = document.createElement('span');
        buttonLabel.className = 'jfs-control-label';
        button.jfsLabel = buttonLabel;
        button.append(buttonIcon, buttonLabel);
        button.style.display = 'none';
        return button;
    }

    // Share on item pages, Borrow on the home page and library views. Both sit in the same corner.
    const control = floatingButton('jellyfin-share-control', 'share');
    const borrowControl = floatingButton('jellyfin-share-borrow', 'library_add');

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
    const subtitle = document.createElement('p');
    subtitle.className = 'jfs-subtitle';
    heading.append(title, subtitle);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'jfs-close';
    close.textContent = '×';
    close.addEventListener('click', () => dialog.close());
    header.append(heading, close);
    const body = document.createElement('div');
    body.className = 'jfs-body';
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'jfs-search';
    search.hidden = true;
    const searchBox = document.createElement('span');
    searchBox.className = 'jfs-search-box';
    const searchIcon = document.createElement('span');
    searchIcon.className = 'material-icons search jfs-search-icon';
    searchIcon.setAttribute('aria-hidden', 'true');
    searchBox.append(searchIcon, search);
    const librarySelect = document.createElement('select');
    librarySelect.className = 'jfs-search jfs-select';
    librarySelect.hidden = true;
    const more = document.createElement('button');
    more.type = 'button';
    more.className = 'raised emby-button jfs-more';
    more.hidden = true;
    const rows = document.createElement('ul');
    rows.className = 'jfs-list';
    const empty = document.createElement('p');
    empty.className = 'jfs-empty';
    empty.hidden = true;
    const status = document.createElement('p');
    status.className = 'jfs-message';
    status.setAttribute('role', 'status');
    body.append(librarySelect, searchBox, rows, empty, more);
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

    // Labels set once, refreshed on every route change in case the user switched language.
    function relabel() {
        lang = detectLanguage();
        for (const [button, key] of [[control, 'manageSharing'], [borrowControl, 'borrow']]) {
            button.jfsLabel.textContent = t(key);
            // The label is hidden until hover, so name the button for screen readers.
            button.setAttribute('aria-label', t(key));
        }
        close.setAttribute('aria-label', t('close'));
        librarySelect.setAttribute('aria-label', t('library'));
        more.textContent = t('showMore');
    }

    function setStatus(text, kind) {
        status.textContent = text;
        status.classList.toggle('jfs-error', kind === 'error');
        status.classList.toggle('jfs-success', kind === 'success');
    }

    // Follow the active Jellyfin theme, light or dark.
    // Follow the active Jellyfin theme, light or dark. Themes colour different elements (the light theme leaves
    // body transparent), so use the first opaque background among the page's containers.
    const THEME_SOURCES = ['.skinBody', '.backgroundContainer', 'body', 'html'];
    function applyTheme() {
        let background = null;
        for (const selector of THEME_SOURCES) {
            const node = selector === 'body' ? document.body : selector === 'html' ? document.documentElement
                : document.querySelector?.(selector);
            if (!node) continue;
            const color = getComputedStyle(node).backgroundColor;
            const alpha = /^rgba\([^)]*,\s*([\d.]+)\)$/.exec(color || '');
            if (color && color !== 'transparent' && !(alpha && Number(alpha[1]) < 0.5)) {
                background = color;
                break;
            }
        }
        // Dark themes keep the dialog's own dark grey and white text, which stand out from the page. Light themes
        // take the page colours.
        const rgb = /^rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)/.exec(background || '');
        const light = Boolean(rgb) && (0.299 * rgb[1] + 0.587 * rgb[2] + 0.114 * rgb[3]) > 140;
        const text = getComputedStyle(document.body).color;
        dialog.classList.toggle('jfs-light', light);
        dialog.style.backgroundColor = light ? background : '#202020';
        dialog.style.setProperty('--jfs-bg', dialog.style.backgroundColor);
        dialog.style.color = light && text ? text : '#fff';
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
        } catch (error) {
            return error?.status !== 404; // a page the user cannot open: nothing to share
        }
    }

    function currentUserId() {
        try {
            return window.ApiClient?.getCurrentUserId?.()?.replace(/-/g, '').toLowerCase() || null;
        } catch {
            return null;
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
        // Users deleted from Jellyfin come as {id, name, deleted: true}: show a translated label instead.
        const payload = await response.text()
            .then(text => JSON.parse(text, (key, value) =>
                value?.deleted === true && typeof value.name === 'string' ? { ...value, name: t('deletedUser') } : value))
            .catch(() => null);
        return { response, payload };
    }

    function failure(response, payload) {
        if (response.status === 401) return new Error(t('sessionExpired'));
        const translated = ERRORS[lang]?.[payload?.code];
        if (translated) return new Error(translated);
        const message = typeof payload?.message === 'string' ? payload.message : payload?.detail;
        return new Error(typeof message === 'string' && message ? message : t('unavailable'));
    }

    // Calls a plugin route. Errors carry the HTTP status and the plugin's code, if any.
    async function api(item, path, { method = 'GET', params, json, signal } = {}) {
        const token = sessionToken(item);
        // Tokens are placed in a quoted header value, so they must be plain.
        if (!token || !/^[A-Za-z0-9._~+/=-]+$/.test(token)) throw new Error(t('signIn'));
        const url = pluginUrl(item, path);
        for (const [name, value] of Object.entries(params || {})) url.searchParams.set(name, value);
        const headers = { Authorization: `MediaBrowser Token="${token}"` };
        if (json !== undefined) headers['Content-Type'] = 'application/json';
        const { response, payload } = await send(url, {
            method, headers, ...(json !== undefined ? { body: JSON.stringify(json) } : {})
        }, signal);
        if (!response.ok) {
            const error = failure(response, payload);
            error.status = response.status;
            error.code = typeof payload?.code === 'string' ? payload.code : null;
            throw error;
        }
        return payload;
    }

    // Returns the item's share state: {recipients: [{id, name, shared, borrowed}]}.
    // change is {recipient, share}, where recipient is the recipient object from the last state.
    async function request(item, signal, change) {
        const path = `JellyfinShare/Items/${encodeURIComponent(item.id)}` +
            (change ? `/Shares/${encodeURIComponent(change.recipient.id)}` : '');
        const payload = await api(item, path, { method: change ? (change.share ? 'PUT' : 'DELETE') : 'GET', signal });
        if (!Array.isArray(payload?.recipients)) throw new Error(t('unavailable'));
        return payload;
    }

    let controller;
    dialog.addEventListener('close', () => {
        if (!dialog.open) controller?.abort();
    });

    function avatar(recipient, item) {
        const box = document.createElement('span');
        box.className = 'jfs-avatar';
        box.setAttribute('aria-hidden', 'true');
        box.textContent = recipient.deleted ? '?' : (recipient.name.trim()[0] || '?').toUpperCase();
        const client = window.ApiClient;
        if (recipient.id && !recipient.deleted && typeof client?.getUrl === 'function' &&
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
        if (result.kind === 'movie' || result.kind === 'series') {
            const badge = document.createElement('span');
            badge.className = 'jfs-badge';
            badge.textContent = t(result.kind);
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

    // Everyone who sees the recipient's copy, as overlapping avatars that spread out on hover.
    function viewerStack(recipient, item) {
        const viewers = Array.isArray(recipient.viewers) && recipient.viewers.length
            ? recipient.viewers : [{ id: recipient.id, name: recipient.name, deleted: recipient.deleted }];
        const stack = document.createElement('span');
        stack.className = 'jfs-stack';
        stack.tabIndex = viewers.length > 1 ? 0 : -1;
        stack.setAttribute('role', 'img');
        stack.setAttribute('aria-label', t('seenBy', { names: joinNames(viewers.map(viewer => viewer.name)) }));
        viewers.forEach((viewer, index) => {
            const face = avatar(viewer, item);
            face.title = viewer.name;
            face.style.zIndex = String(viewers.length - index);
            face.style.setProperty('--jfs-i', String(index));
            stack.append(face);
        });
        return stack;
    }

    function recipientState(recipient) {
        const state = document.createElement('span');
        state.className = 'jfs-state';
        if (recipient.shared && !recipient.suspended) {
            const badge = document.createElement('span');
            badge.className = 'jfs-badge jfs-badge-shared';
            badge.textContent = t(recipient.borrowed ? 'borrowed' : 'shared');
            state.append(badge);
        } else if (recipient.via) {
            state.textContent = t(recipient.suspended ? 'pausedVia' : 'seesVia', { name: recipient.via.name });
        } else {
            state.textContent = t('notShared');
        }
        const others = (recipient.viewers || []).filter(viewer => viewer.id !== recipient.id);
        if (others.length) {
            const also = document.createElement('span');
            also.className = 'jfs-also';
            also.textContent = t('alsoSeenBy', { names: joinNames(others.map(viewer => viewer.name)) });
            state.append(also);
        }
        return state;
    }

    function renderRecipients(item, recipients, signal) {
        const query = search.value.trim().toLocaleLowerCase();
        rows.replaceChildren();
        search.hidden = recipients.length < 7;
        empty.hidden = recipients.length > 0;
        empty.textContent = t('noRecipients');
        for (const recipient of recipients) {
            const row = document.createElement('li');
            row.className = 'jfs-row';
            const who = document.createElement('span');
            who.className = 'jfs-who';
            const name = document.createElement('span');
            name.className = 'jfs-name';
            name.textContent = recipient.name;
            who.append(name, recipientState(recipient));
            row.dataset.name = recipient.name.toLocaleLowerCase();
            row.hidden = Boolean(query) && !row.dataset.name.includes(query);
            row.append(viewerStack(recipient, item), who);
            // Someone who already sees another user's copy cannot get their own.
            if (recipient.shared || !recipient.via) {
                const button = document.createElement('button');
                button.type = 'button';
                const verb = t(recipient.shared ? 'unshare' : 'share');
                button.className = `raised emby-button jfs-action${recipient.shared ? '' : ' button-submit'}`;
                button.textContent = verb;
                button.setAttribute('aria-label', t(recipient.shared ? 'unshareWith' : 'shareWith',
                    { name: recipient.name }));
                button.addEventListener('click', async () => {
                    for (const other of rows.querySelectorAll('.jfs-action')) other.disabled = true;
                    button.textContent = t(recipient.shared ? 'unsharing' : 'sharing');
                    setStatus('');
                    try {
                        const result = await request(item, signal, { recipient, share: !recipient.shared });
                        if (signal.aborted) return;
                        // A change can pause or restore other users' copies, so redraw every row.
                        renderRecipients(item, result.recipients, signal);
                        const updated = result.recipients.find(other => other.id === recipient.id);
                        setStatus(t(updated?.shared ? 'sharedWith' : 'noLongerShared', { name: recipient.name }),
                            'success');
                    } catch (error) {
                        if (signal.aborted) return;
                        setStatus(error.message, 'error');
                        for (const other of rows.querySelectorAll('.jfs-action')) other.disabled = false;
                        button.textContent = verb;
                    }
                });
                row.append(button);
            }
            rows.append(row);
        }
    }

    // Which dialog is open: 'share' (users of an item) or 'catalog' (titles to borrow).
    let mode = 'share';
    search.addEventListener('input', () => {
        if (mode === 'catalog') {
            scheduleCatalogSearch();
            return;
        }
        const query = search.value.trim().toLocaleLowerCase();
        let shown = 0;
        for (const row of rows.children) {
            row.hidden = !row.dataset.name.includes(query);
            if (!row.hidden) shown++;
        }
        empty.hidden = shown > 0;
        empty.textContent = t('noUserMatches');
    });

    function openDialog(newMode, heading, searchLabel) {
        controller?.abort();
        controller = new AbortController();
        mode = newMode;
        dialog.classList.toggle('jfs-dialog-catalog', mode === 'catalog');
        title.textContent = heading;
        search.placeholder = searchLabel;
        search.setAttribute('aria-label', searchLabel);
        search.value = '';
        rows.replaceChildren();
        subtitle.replaceChildren();
        search.hidden = true;
        librarySelect.hidden = true;
        more.hidden = true;
        empty.hidden = true;
        applyTheme();
        if (!dialog.open) dialog.showModal();
        return controller.signal;
    }

    // An item the user received, by a share or a borrow: offer to return it instead of sharing it.
    function renderReceived(item, received, signal) {
        title.textContent = t(received.borrowed ? 'borrowed' : 'sharedWithYou');
        describe(item, received);
        setStatus('');
        const row = document.createElement('li');
        row.className = 'jfs-row';
        const who = document.createElement('span');
        who.className = 'jfs-who';
        const name = document.createElement('span');
        name.className = 'jfs-name';
        const origin = received.borrowed ? received.library?.name : received.from?.name;
        name.textContent = received.borrowed
            ? (origin ? t('borrowedFrom', { name: origin }) : t('borrowedFromUnknown'))
            : (origin ? t('sharedBy', { name: origin }) : t('sharedByUnknown'));
        const state = document.createElement('span');
        state.className = 'jfs-state';
        const mine = received.by?.id === currentUserId();
        state.textContent = received.canReturn ? t('returnRemoves')
            : mine || !received.by ? t('lockedInLibrary') : t('lockedCopy', { name: received.by.name });
        who.append(name, state);
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'raised emby-button jfs-action';
        button.textContent = t('return');
        button.addEventListener('click', async () => {
            button.disabled = true;
            button.textContent = t('returning');
            setStatus('');
            try {
                await api(item, `JellyfinShare/Received/${encodeURIComponent(item.id)}`, { method: 'DELETE', signal });
                if (signal.aborted) return;
                button.textContent = t('returned');
                setStatus(t('returnedNote'), 'success');
            } catch (error) {
                if (signal.aborted) return;
                button.disabled = false;
                button.textContent = t('return');
                setStatus(error.message, 'error');
            }
        });
        row.append(who);
        if (received.canReturn !== false) row.append(button);
        rows.replaceChildren(row);
    }

    control.addEventListener('click', async () => {
        const item = currentItem();
        if (!item) return;
        const signal = openDialog('share', t('manageSharing'), t('searchUsers'));
        setStatus(t('loadingUsers'));
        try {
            const received = await api(item, `JellyfinShare/Received/${encodeURIComponent(item.id)}`, { signal })
                .catch(() => null); // not_received, an older plugin or sidecar: offer sharing.
            if (signal.aborted) return;
            if (received?.kind) {
                renderReceived(item, received, signal);
                return;
            }
            const result = await request(item, signal);
            if (signal.aborted) return;
            describe(item, result);
            renderRecipients(item, result.recipients, signal);
            setStatus('');
        } catch (error) {
            if (!signal.aborted) setStatus(error.message, 'error');
        }
    });

    // --- Borrowing ----------------------------------------------------------------------------

    const CATALOG_PAGE = 50;
    const SERVER = {}; // Catalog calls are not tied to an item, so they use the current server.
    let catalogCache = { token: null, time: 0, libraries: [] };
    let catalog = { library: null, start: 0, controller: null, timer: 0 };

    // The libraries lent to the user, re-read every few minutes and when the user changes.
    async function lentLibraries(fresh) {
        const token = sessionToken(SERVER);
        if (!token) return [];
        if (!fresh && catalogCache.token === token && Date.now() - catalogCache.time < 300000) {
            return catalogCache.libraries;
        }
        let libraries = [];
        try {
            const result = await api(SERVER, 'JellyfinShare/Catalog');
            libraries = Array.isArray(result?.libraries) ? result.libraries : [];
        } catch {
            // An older plugin or sidecar, or sharing unavailable: hide borrowing.
        }
        catalogCache = { token, time: Date.now(), libraries };
        return libraries;
    }

    function poster(entry) {
        const box = document.createElement('span');
        box.className = 'jfs-poster';
        box.setAttribute('aria-hidden', 'true');
        box.textContent = (entry.name.trim()[0] || '?').toUpperCase();
        const client = window.ApiClient;
        if (typeof client?.getUrl === 'function') {
            const image = document.createElement('img');
            image.alt = '';
            image.loading = 'lazy';
            image.addEventListener('error', () => image.remove(), { once: true });
            image.src = client.getUrl(`Items/${encodeURIComponent(entry.id)}/Images/Primary`,
                { fillHeight: 288, quality: 90 });
            box.append(image);
        }
        return box;
    }

    function catalogRow(entry, signal) {
        const row = document.createElement('li');
        row.className = 'jfs-row';
        const who = document.createElement('span');
        who.className = 'jfs-who';
        const name = document.createElement('span');
        name.className = 'jfs-name';
        name.textContent = entry.year ? `${entry.name} (${entry.year})` : entry.name;
        const state = document.createElement('span');
        state.className = 'jfs-state';
        who.append(name, state);
        const button = document.createElement('button');
        button.type = 'button';
        const paint = busy => {
            state.replaceChildren();
            if (entry.received && entry.via) {
                // Another user's copy, in a library this user can open: nothing to borrow or return.
                state.textContent = t('inLibraryOf', { name: entry.via.name });
            } else if (entry.received) {
                const badge = document.createElement('span');
                badge.className = 'jfs-badge jfs-badge-shared';
                badge.textContent = t(entry.kept === 'kept' ? 'kept' : entry.borrowed ? 'borrowed' : 'sharedWithYou');
                state.append(badge);
                if (entry.kept === 'copying') state.append(' ', t('copying'));
                if (entry.kept === 'failed') state.append(' ', t('keepFailed'));
            } else {
                state.textContent = t('available');
            }
            button.hidden = entry.received && !entry.canReturn;
            button.className = `raised emby-button jfs-action${entry.received ? '' : ' button-submit'}`;
            button.textContent = t(busy === true ? (entry.received ? 'returning' : 'borrowing')
                : (entry.received ? 'return' : 'borrow'));
            button.setAttribute('aria-label', t(entry.received ? 'returnTitle' : 'borrowTitle', { name: entry.name }));
            keep.hidden = entry.canKeep !== true;
            keep.textContent = t(busy === 'keep' ? 'keeping' : 'keep');
            keep.setAttribute('aria-label', t('keepTitle', { name: entry.name }));
        };
        const keep = document.createElement('button');
        keep.type = 'button';
        keep.className = 'raised emby-button jfs-action jfs-keep';
        paint(false);
        button.addEventListener('click', async () => {
            button.disabled = true;
            paint(true);
            setStatus('');
            try {
                const result = await api(SERVER, `JellyfinShare/Borrows/${encodeURIComponent(entry.id)}`,
                    { method: entry.received ? 'DELETE' : 'PUT', signal });
                if (signal.aborted) return;
                entry.received = result?.received === true;
                entry.borrowed = result?.borrowed === true;
                entry.via = result?.via || null;
                entry.canReturn = result?.canReturn === true;
                entry.kept = result?.kept ?? null;
                entry.canKeep = result?.canKeep === true;
                setStatus(!entry.received ? t('returnedTitle', { name: entry.name })
                    : result.library?.name ? t('borrowedTitle', { name: entry.name, library: result.library.name })
                        : t('borrowedTitleYourLibrary', { name: entry.name }), 'success');
            } catch (error) {
                if (!signal.aborted) setStatus(error.message, 'error');
            } finally {
                button.disabled = false;
                paint(false);
            }
        });
        keep.addEventListener('click', async () => {
            keep.disabled = button.disabled = true;
            paint('keep');
            setStatus('');
            try {
                const result = await api(SERVER, `JellyfinShare/Borrows/${encodeURIComponent(entry.id)}/Keep`,
                    { method: 'PUT', signal });
                if (signal.aborted) return;
                Object.assign(entry, { received: result?.received === true, borrowed: result?.borrowed === true,
                    via: result?.via || null, canReturn: result?.canReturn === true, kept: result?.kept ?? null,
                    canKeep: result?.canKeep === true });
                setStatus(t('keepStarted', { name: entry.name }), 'success');
            } catch (error) {
                if (!signal.aborted) setStatus(error.message, 'error');
            } finally {
                keep.disabled = button.disabled = false;
                paint(false);
            }
        });
        // shortcut: progress shows when the catalog is reopened, no polling; poll if users miss it.
        row.append(poster(entry), who, keep, button);
        return row;
    }

    async function loadCatalog(reset) {
        const dialogSignal = controller.signal;
        if (reset) {
            catalog.controller?.abort();
            catalog.controller = new AbortController();
            catalog.start = 0;
            rows.replaceChildren();
        }
        const { signal } = catalog.controller;
        const library = catalog.library;
        const query = search.value.trim();
        more.hidden = true;
        empty.hidden = true;
        setStatus(t('loading'));
        try {
            const page = await api(SERVER, `JellyfinShare/Catalog/${encodeURIComponent(library.id)}`, {
                params: { startIndex: catalog.start, limit: CATALOG_PAGE, ...(query ? { search: query } : {}) },
                signal
            });
            if (signal.aborted || dialogSignal.aborted) return;
            const items = Array.isArray(page?.items) ? page.items : [];
            for (const entry of items) {
                if (typeof entry?.id === 'string' && typeof entry.name === 'string') {
                    rows.append(catalogRow(entry, dialogSignal));
                }
            }
            catalog.start = (Number.isInteger(page?.startIndex) ? page.startIndex : catalog.start) + CATALOG_PAGE;
            more.hidden = !Number.isInteger(page?.total) || catalog.start >= page.total;
            empty.hidden = rows.children.length > 0;
            empty.textContent = t(query ? 'noTitleMatches' : 'nothingToLend');
            setStatus('');
        } catch (error) {
            if (!signal.aborted && !dialogSignal.aborted) setStatus(error.message, 'error');
        }
    }

    function scheduleCatalogSearch() {
        window.clearTimeout(catalog.timer);
        catalog.timer = window.setTimeout(() => {
            if (mode === 'catalog' && dialog.open) loadCatalog(true);
        }, 300);
    }

    more.addEventListener('click', () => loadCatalog(false));
    librarySelect.addEventListener('change', () => {
        catalog.library = catalogCache.libraries.find(library => library.id === librarySelect.value) || null;
        if (catalog.library) loadCatalog(true);
    });
    dialog.addEventListener('close', () => {
        catalog.controller?.abort();
        window.clearTimeout(catalog.timer);
    });

    borrowControl.addEventListener('click', async () => {
        const signal = openDialog('catalog', t('borrow'), t('searchTitles'));
        setStatus(t('loadingLibraries'));
        const libraries = await lentLibraries(true);
        if (signal.aborted) return;
        if (!libraries.length) {
            setStatus(t('noLentLibrary'));
            borrowControl.style.display = 'none';
            return;
        }
        librarySelect.replaceChildren(...libraries.map(library => {
            const option = document.createElement('option');
            option.value = library.id;
            const owners = Array.isArray(library.owners) ? joinNames(library.owners.map(owner => owner.name)) : '';
            option.textContent = owners ? `${library.name} (${owners})` : library.name;
            return option;
        }));
        librarySelect.hidden = libraries.length < 2;
        search.hidden = false;
        catalog.library = libraries.find(library => library.id === catalog.library?.id) || libraries[0];
        librarySelect.value = catalog.library.id;
        loadCatalog(true);
    });

    // An item page the user cannot open, typically from Seerr's "Play on Jellyfin" link to another user's item.
    // Jellyfin 12.4 shows an empty page then (its item lookups answer 404), so offer to borrow the item.
    async function offerBorrow(item) {
        const client = window.ApiClient;
        if (typeof client?.getItem !== 'function' || typeof client?.getCurrentUserId !== 'function' ||
            (item.serverId && client.serverId?.() !== item.serverId)) return;
        try {
            await client.getItem(client.getCurrentUserId(), item.id);
            return; // the user can open it
        } catch (error) {
            if (error?.status !== 404) return;
        }
        let entry;
        try {
            entry = await api(item, `JellyfinShare/Borrows/${encodeURIComponent(item.id)}`);
        } catch {
            return; // not lent to this user, or an older plugin or sidecar: leave Jellyfin's page as it is
        }
        // Jellyfin rewrites Seerr's #!/ link to #/, so the route can change again meanwhile: compare the item.
        if (currentItem()?.id !== item.id || typeof entry?.itemId !== 'string' || typeof entry.name !== 'string') return;
        const signal = openDialog('catalog', t('borrow'), t('searchTitles'));
        setStatus('');
        rows.replaceChildren(catalogRow({ ...entry, id: entry.itemId }, signal));
    }

    // The home page and library views, where borrowing fits. Not item pages, the player, or settings.
    function isBrowsePage() {
        const route = new URL(location.hash.slice(1) || location.href, location.href);
        return /\/(?:home|movies|tv|list)(?:\.html)?\/?$/i.test(route.pathname);
    }

    // --- The user's own settings (Profile → Settings → Jellyfin Share) -------------------------------

    const REASONS = new Set(['owns_no_library', 'opens_library', 'all_libraries', 'no_receiving_library']);
    let preferenceCache = { token: null, time: 0, showControls: true };

    // Whether to show the Share and Borrow buttons. Older plugins and sidecars have no preference: show them.
    async function showControls(fresh) {
        const token = sessionToken(SERVER);
        if (!token) return true;
        if (!fresh && preferenceCache.token === token && Date.now() - preferenceCache.time < 300000) {
            return preferenceCache.showControls;
        }
        let shown = true;
        try {
            const result = await api(SERVER, 'JellyfinShare/Me/Preferences');
            shown = result?.showControls !== false;
        } catch {
            // Keep the default.
        }
        preferenceCache = { token, time: Date.now(), showControls: shown };
        return shown;
    }

    function names(people) {
        return Array.isArray(people) && people.length ? joinNames(people.map(person => person.name)) : t('nobody');
    }

    function field(labelText, control) {
        const label = document.createElement('label');
        label.className = 'jfs-field';
        const text = document.createElement('span');
        text.textContent = labelText;
        label.append(control, text);
        return label;
    }

    function checkbox(checked, disabled) {
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.checked = Boolean(checked);
        input.disabled = Boolean(disabled);
        return input;
    }

    // "Everyone" or a list of chosen users, each disabled with the reason when they cannot take part.
    function audience(state, enabledKey, listKey, candidates, chosenText, readOnly, onChange) {
        const box = document.createElement('div');
        box.className = 'jfs-audience';
        const choose = checkbox(Array.isArray(state[listKey]), readOnly || !state[enabledKey]);
        const users = document.createElement('div');
        users.className = 'jfs-users';
        const paint = () => {
            users.hidden = !state[enabledKey] || !Array.isArray(state[listKey]);
            choose.disabled = readOnly || !state[enabledKey];
        };
        for (const candidate of candidates || []) {
            const chosen = Array.isArray(state[listKey]) && state[listKey].includes(candidate.id);
            const input = checkbox(chosen, readOnly || (!candidate.eligible && !chosen));
            input.addEventListener('change', () => {
                const list = new Set(state[listKey] || []);
                if (input.checked) list.add(candidate.id); else list.delete(candidate.id);
                state[listKey] = [...list];
                onChange();
            });
            users.append(field(!candidate.eligible && REASONS.has(candidate.reason)
                ? t('userWithReason', { name: candidate.name, reason: t(`reason_${candidate.reason}`) })
                : candidate.name, input));
        }
        choose.addEventListener('change', () => {
            state[listKey] = choose.checked ? [] : null;
            for (const input of users.querySelectorAll('input')) input.checked = false;
            paint();
            onChange();
        });
        box.append(field(chosenText, choose), users);
        box.repaint = paint;
        paint();
        return box;
    }

    function summary(entry) {
        const list = document.createElement('dl');
        list.className = 'jfs-summary';
        const receivers = (entry.receivesFor || []).map(user =>
            user.from ? t('receiverFrom', { name: user.name, names: names(user.from) }) : user.name);
        for (const [term, value] of [[t('owners'), names(entry.owners)], [t('viewers'), names(entry.viewers)],
            [t('receivesFor'), joinNames(receivers) || t('nobody')], [t('canBorrow'), names(entry.lendsTo)]]) {
            const dt = document.createElement('dt');
            dt.textContent = term;
            const dd = document.createElement('dd');
            dd.textContent = value;
            list.append(dt, dd);
        }
        for (const problem of entry.problems || []) {
            const note = document.createElement('dd');
            note.className = 'jfs-problem';
            note.textContent = problem.message;
            list.append(note);
        }
        return list;
    }

    function renderSettings(me, signal) {
        const readOnly = me.canEdit === false;
        const edits = {};
        let revision = me.revision;
        let previewTimer = 0;
        const summaries = {};
        rows.replaceChildren();
        empty.hidden = true;

        const controlsRow = document.createElement('li');
        controlsRow.className = 'jfs-row jfs-setting';
        const controlsInput = checkbox(me.preferences?.showControls !== false, false);
        controlsInput.addEventListener('change', async () => {
            controlsInput.disabled = true;
            try {
                const result = await api(SERVER, 'JellyfinShare/Me/Preferences',
                    { method: 'PUT', json: { showControls: controlsInput.checked }, signal });
                preferenceCache = { token: sessionToken(SERVER), time: Date.now(),
                    showControls: result?.showControls !== false };
                setStatus(t(controlsInput.checked ? 'buttonsShown' : 'buttonsHidden'), 'success');
            } catch (error) {
                if (signal.aborted) return;
                controlsInput.checked = !controlsInput.checked;
                setStatus(error.message, 'error');
            } finally {
                controlsInput.disabled = false;
            }
        });
        controlsRow.append(field(t('showButtons'), controlsInput));
        rows.append(controlsRow);

        const libraries = Array.isArray(me.libraries) ? me.libraries : [];
        if (!libraries.length) {
            empty.hidden = false;
            empty.textContent = t('ownNoLibrary');
        }
        if (libraries.length && readOnly) {
            const note = document.createElement('li');
            note.className = 'jfs-row jfs-state';
            note.textContent = t('adminManages');
            rows.append(note);
        }

        const body = () => ({
            libraries: Object.fromEntries(Object.entries(edits).map(([id, state]) => [id, {
                receive: state.receive, lend: state.lend,
                ...(state.receive && Array.isArray(state.receiveFrom) ? { receiveFrom: state.receiveFrom } : {}),
                ...(state.lend && Array.isArray(state.lendTo) ? { lendTo: state.lendTo } : {}),
                ...(state.lend && state.lendKeep ? { lendKeep: true } : {}),
                ...(state.lend && state.lendUnlisted ? { lendUnlisted: true } : {}),
            }])),
        });
        const showSummaries = result => {
            for (const entry of result?.libraries || []) {
                summaries[entry.id]?.replaceWith(summaries[entry.id] = summary(entry));
            }
        };
        const changed = () => {
            save.disabled = false;
            window.clearTimeout(previewTimer);
            previewTimer = window.setTimeout(async () => {
                try {
                    const result = await api(SERVER, 'JellyfinShare/Me/Libraries/Preview',
                        { method: 'POST', json: body(), signal });
                    if (!signal.aborted) showSummaries(result);
                } catch (error) {
                    if (!signal.aborted) setStatus(error.message, 'error');
                }
            }, 300);
        };

        for (const entry of libraries) {
            const setting = entry.setting || {};
            const state = edits[entry.id] = {
                receive: setting.receive !== false, receiveFrom: setting.receiveFrom ?? null,
                lend: setting.lend === true, lendTo: setting.lendTo ?? null, lendKeep: setting.lendKeep === true,
                lendUnlisted: setting.lendUnlisted === true,
            };
            const section = document.createElement('li');
            section.className = 'jfs-library';
            const heading = document.createElement('h3');
            heading.className = 'jfs-library-name';
            heading.textContent = entry.name;
            const badge = document.createElement('span');
            badge.className = 'jfs-badge';
            badge.textContent = entry.kind === 'movie' || entry.kind === 'series' ? t(entry.kind) : entry.kind;
            heading.append(' ', badge);
            const receiveFrom = audience(state, 'receive', 'receiveFrom', entry.senders, t('onlyFromChosen'),
                readOnly, changed);
            const lendTo = audience(state, 'lend', 'lendTo', entry.borrowers, t('onlyToChosen'), readOnly, changed);
            const receive = checkbox(state.receive, readOnly);
            receive.addEventListener('change', () => {
                state.receive = receive.checked;
                receiveFrom.repaint();
                changed();
            });
            const lend = checkbox(state.lend, readOnly);
            const lendKeep = checkbox(state.lendKeep, readOnly);
            lendKeep.addEventListener('change', () => {
                state.lendKeep = lendKeep.checked;
                changed();
            });
            const keepField = field(t('lendsKeep'), lendKeep);
            keepField.hidden = !state.lend;
            const lendUnlisted = checkbox(state.lendUnlisted, readOnly);
            lendUnlisted.addEventListener('change', () => {
                state.lendUnlisted = lendUnlisted.checked;
                changed();
            });
            const unlistedField = field(t('lendsUnlisted'), lendUnlisted);
            unlistedField.hidden = !state.lend;
            lend.addEventListener('change', () => {
                state.lend = lend.checked;
                keepField.hidden = unlistedField.hidden = !state.lend;
                lendTo.repaint();
                changed();
            });
            summaries[entry.id] = summary(entry);
            section.append(heading, field(t('receivesShares'), receive), receiveFrom,
                field(t('lends'), lend), keepField, unlistedField, lendTo, summaries[entry.id]);
            rows.append(section);
        }

        const save = document.createElement('button');
        save.type = 'button';
        save.className = 'raised button-submit emby-button jfs-save';
        save.textContent = t('save');
        save.disabled = true;
        save.hidden = readOnly || !libraries.length;
        save.addEventListener('click', async () => {
            save.disabled = true;
            setStatus(t('saving'));
            try {
                const result = await api(SERVER, 'JellyfinShare/Me/Libraries',
                    { method: 'PUT', json: { revision, ...body() }, signal });
                if (signal.aborted) return;
                revision = result.revision;
                showSummaries(result);
                setStatus(t('saved'), 'success');
            } catch (error) {
                if (signal.aborted) return;
                save.disabled = false;
                setStatus(error.code === 'conflict' ? t('settingsConflict') : error.message, 'error');
            }
        });
        const saveRow = document.createElement('li');
        saveRow.className = 'jfs-save-row';
        saveRow.append(save);
        rows.append(saveRow);
    }

    async function openSettings() {
        const signal = openDialog('settings', 'Jellyfin Share', t('search'));
        setStatus(t('loading'));
        try {
            const me = await api(SERVER, 'JellyfinShare/Me', { signal });
            if (signal.aborted) return;
            setStatus('');
            renderSettings(me, signal);
        } catch (error) {
            if (!signal.aborted) setStatus(error.message, 'error');
        }
    }

    // Add "Jellyfin Share" to the user's preferences menu, next to Jellyfin's own entries.
    const MENU_ENTRY = 'jellyfin-share-preferences';
    function isPreferencesMenu() {
        const route = new URL(location.hash.slice(1) || location.href, location.href);
        return /\/mypreferencesmenu(?:\.html)?\/?$/i.test(route.pathname);
    }

    // Jellyfin 12.4 renders the menu anew on every visit, after the user has loaded, as
    // #myPreferencesMenuPage > … > .verticalSection (personal entries, then .adminSection and .userSection).
    function addMenuEntry(attempt = 0) {
        if (!isPreferencesMenu()) return;
        const page = document.getElementById('myPreferencesMenuPage');
        if (page?.querySelector('.lnkJellyfinShare')) return;
        const section = page?.querySelector('.verticalSection:not(.adminSection):not(.userSection)');
        const entries = section ? [...section.querySelectorAll('a.listItem-border')] : [];
        const model = section?.querySelector('.lnkControlsPreferences') || entries[entries.length - 1];
        if (!model) {
            if (attempt < 40) window.setTimeout(() => addMenuEntry(attempt + 1), 250);
            return;
        }
        const entry = model.cloneNode(true);
        entry.className = 'emby-button lnkJellyfinShare listItem-border';
        entry.id = MENU_ENTRY;
        entry.setAttribute('href', '#');
        entry.style.display = 'block';
        const label = entry.querySelector('.listItemBodyText');
        if (label) label.textContent = 'Jellyfin Share';
        const icon = entry.querySelector('.listItemIcon');
        if (icon) icon.className = 'material-icons listItemIcon listItemIcon-transparent share';
        // Capture phase, so Jellyfin's link handling never navigates to the cloned entry's page.
        entry.addEventListener('click', event => {
            event.preventDefault();
            event.stopImmediatePropagation();
            openSettings();
        }, true);
        model.after(entry);
    }

    let previousRoute;
    let routeCheck = 0;
    function syncRoute() {
        const current = location.href;
        if (current === previousRoute) return;
        previousRoute = current;
        relabel();
        controller?.abort();
        if (dialog.open) dialog.close();
        control.style.display = 'none';
        borrowControl.style.display = 'none';
        const check = ++routeCheck;
        if (isPreferencesMenu()) addMenuEntry();
        const item = currentItem();
        if (item) offerBorrow(item);
        showControls(false).then(shown => {
            if (!shown || check !== routeCheck) return;
            if (!item) {
                if (isBrowsePage()) {
                    lentLibraries(false).then(libraries => {
                        if (libraries.length && check === routeCheck) borrowControl.style.display = '';
                    });
                }
                return;
            }
            isShareable(item).then(shareable => {
                if (shareable && check === routeCheck) control.style.display = '';
            });
        });
    }

    function mount() {
        document.head.append(style);
        document.body.append(control, borrowControl, dialog);
        syncRoute();
        window.addEventListener('hashchange', event => {
            // Jellyfin rewrites Seerr's #!/ links to #/, often back to the URL already open: check the page again.
            if (String(event?.newURL || '').includes('#!/')) previousRoute = null;
            syncRoute();
        });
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

/**
 * Social Accounts Page (Social Accounts — Phase 4)
 * =================================================
 * Renders «الحسابات الاجتماعية» — five platform cards (X, TikTok,
 * Instagram, YouTube, Facebook) with their real link states.
 *
 * Every button is wired to a REAL endpoint of social_bp:
 *   • «بدء»   → GET  /api/social/<id>/connect  → provider consent page
 *   • «فصل»   → POST /api/social/<id>/unlink   → removes the caller's
 *                own link (soft-unlink semantics live server-side)
 *   • states  → GET  /api/social/accounts       (linked accounts, NO
 *                token material of any kind)
 *   • metadata→ GET  /api/social/providers      (single server-side
 *                registry; the local list below mirrors it and is
 *                only the offline skeleton — see docs)
 *
 * Design: the Mini App's black & gold identity (RTL, Arabic, mobile
 * first) with the reference layout — badge, logo, title, description,
 * action button — one card per platform, nothing else.
 *
 * After the OAuth round trip the provider redirects back with a
 * fixed one-shot marker `#<provider>=<outcome>` (built ONLY from
 * registry ids — never user input); this module consumes it, shows
 * the Arabic result message on the RIGHT card, and refreshes the
 * account states in place — no full-page state reload needed.
 *
 * UI-only: no money logic, no tokens in the page, no identity from
 * anywhere but the verified initData header.
 */
const SocialAccountsPage = (() => {

    const ACCOUNTS_URL = '/api/social/accounts';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';

    /**
     * The five cards in the reference order.  Labels/descriptions
     * mirror social_providers.PROVIDER_META (the server registry
     * stays authoritative — /providers is consulted when reachable
     * so a label change ships server-side first).
     */
    const PROVIDERS = [
        { id: 'twitter', label: 'X',
          description: 'ربط حسابك في X للمهام الاجتماعية' },
        { id: 'tiktok', label: 'TikTok',
          description: 'ربط حسابك في TikTok للمهام الاجتماعية' },
        { id: 'instagram', label: 'Instagram',
          description: 'يتطلب حساب Instagram Professional ' +
                      '(Business/Creator) مرتبطًا بصفحة Facebook' },
        { id: 'youtube', label: 'YouTube',
          description: 'ربط قناتك في YouTube للمهام الاجتماعية' },
        { id: 'facebook', label: 'Facebook',
          description: 'ربط حسابك في Facebook (عبر تطبيق Meta المشترك)' },
    ];

    /** Arabic messages for the fixed `#<provider>=<outcome>` markers. */
    const OUTCOMES = {
        linked: '✅ تمت بنجاح — الحساب مرتبط الآن',
        denied: 'لم تتم الموافقة على الربط',
        invalid_state: 'انتهت جلسة الربط، أعد المحاولة',
        invalid_request: 'طلب الربط غير صالح، أعد المحاولة',
        oauth_failed: 'فشل الربط — تحقق من الحساب وحاول مرة أخرى',
        account_taken: 'هذا الحساب مرتبط بمستخدم آخر',
        professional_required:
            'يتطلب ربط Instagram حسابًا احترافيًا (Business/Creator) ' +
            'مرتبطًا بصفحة Facebook',
        config_error: 'إعداد الربط غير مكتمل — تواصل مع الإدارة',
        storage_failed: 'تعذّر حفظ الربط، حاول مرة أخرى',
        server_configuration: 'إعداد الربط غير مكتمل — تواصل مع الإدارة',
        network: 'تعذّر الاتصال بالخادم، حاول مرة أخرى',
    };

    /** Per-card transient state: idle | connecting | linked. */
    const _state = {};
    let _page = null;

    /* ── Shared bits ────────────────────────────────────────────── */

    /** Verified Telegram initData — same source every module uses. */
    function _initData() {
        return (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData)
            ? TelegramApp.getInitData()
            : '';
    }

    function _headers(json) {
        const headers = {};
        headers[INIT_DATA_HEADER] = _initData();
        if (json) {
            headers['Content-Type'] = 'application/json';
        }
        return headers;
    }

    /** Existing project haptic helper pattern (same as wallet.js). */
    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    /**
     * Platform glyphs — inline SVG only (the repo forbids generated
     * image assets in JS files: no raster-file references at all).
     */
    function _logo(id) {
        const glyphs = {
            twitter:
                '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                '<path fill="currentColor" d="M17.5 3h3.1l-6.8 7.8L21.8 21h-6.3l-4.9-6.4L5 21H1.9l7.3-8.3L2.4 3h6.4l4.4 5.9L17.5 3zm-1.1 16.1h1.7L7.7 4.8H5.9l10.5 14.3z"/></svg>',
            tiktok:
                '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                '<path fill="currentColor" d="M16.6 3c.4 2.1 1.9 3.6 4.1 3.9v3c-1.6.1-3.1-.4-4.4-1.3v6.1c0 3.4-2.7 6.1-6.1 6.1S4.1 18.1 4.1 14.7s2.7-6.1 6.1-6.1c.4 0 .7 0 1.1.1v3.2c-.3-.1-.7-.2-1.1-.2-1.6 0-2.9 1.3-2.9 2.9s1.3 2.9 2.9 2.9 2.9-1.3 2.9-2.9V3h3.6z"/></svg>',
            instagram:
                '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                '<path fill="none" stroke="currentColor" stroke-width="1.8" ' +
                'd="M7 3.8h10a3.2 3.2 0 0 1 3.2 3.2v10a3.2 3.2 0 0 1-3.2 3.2H7A3.2 3.2 0 0 1 3.8 17V7A3.2 3.2 0 0 1 7 3.8z"/>' +
                '<circle cx="12" cy="12" r="3.6" fill="none" ' +
                'stroke="currentColor" stroke-width="1.8"/>' +
                '<circle cx="17.1" cy="6.9" r="1.1" fill="currentColor"/></svg>',
            youtube:
                '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                '<path fill="currentColor" d="M21.6 7.2a2.5 2.5 0 0 0-1.8-1.8C18.2 5 12 5 12 5s-6.2 0-7.8.4A2.5 2.5 0 0 0 2.4 7.2 26 26 0 0 0 2 12a26 26 0 0 0 .4 4.8 2.5 2.5 0 0 0 1.8 1.8C5.8 19 12 19 12 19s6.2 0 7.8-.4a2.5 2.5 0 0 0 1.8-1.8A26 26 0 0 0 22 12a26 26 0 0 0-.4-4.8zM10 15V9l5.2 3L10 15z"/></svg>',
            facebook:
                '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                '<path fill="currentColor" d="M13.5 21v-7.4h2.5l.4-2.9h-2.9V8.9c0-.8.2-1.4 1.4-1.4h1.6V4.9c-.3 0-1.2-.1-2.3-.1-2.3 0-3.9 1.4-3.9 4v2.2H7.7v2.9h2.6V21h3.2z"/></svg>',
        };
        return glyphs[id] || '';
    }

    /* ── Card rendering ─────────────────────────────────────────── */

    function _card(provider) {
        const card = document.createElement('section');
        card.className = 'social-card';
        card.setAttribute('data-testid', `social-card-${provider.id}`);
        card.setAttribute('data-provider', provider.id);

        card.innerHTML = `
            <span class="social-card-badge" data-testid="social-badge-${provider.id}">ضروري</span>
            <span class="social-card-logo" aria-hidden="true">${_logo(provider.id)}</span>
            <div class="social-card-body">
                <span class="social-card-title"
                      data-testid="social-title-${provider.id}">${provider.label}</span>
                <span class="social-card-desc">${provider.description}</span>
                <span class="social-card-state" data-testid="social-state-${provider.id}">غير مرتبط</span>
                <span class="social-card-name" data-testid="social-name-${provider.id}" hidden></span>
                <span class="social-card-error" data-testid="social-error-${provider.id}"
                      role="alert" hidden></span>
            </div>
            <div class="social-card-actions">
                <button type="button" class="social-card-cta"
                        data-testid="social-connect-${provider.id}">
                    بدء
                </button>
                <button type="button" class="social-card-unlink"
                        data-testid="social-unlink-${provider.id}" hidden>
                    فصل الحساب
                </button>
            </div>
        `;

        card.querySelector(
            `[data-testid="social-connect-${provider.id}"]`
        ).addEventListener('click', () => _connect(provider.id));
        card.querySelector(
            `[data-testid="social-unlink-${provider.id}"]`
        ).addEventListener('click', () => _unlink(provider.id));

        return card;
    }

    /** Apply one account row (or null) to its card — in place. */
    function _renderAccount(pid, account) {
        if (!_page) {
            return;
        }
        const connected = !!account;
        _state[pid] = connected ? 'linked' : 'idle';

        const state = _page.querySelector(`[data-testid="social-state-${pid}"]`);
        const name = _page.querySelector(`[data-testid="social-name-${pid}"]`);
        const connect = _page.querySelector(
            `[data-testid="social-connect-${pid}"]`
        );
        const unlink = _page.querySelector(
            `[data-testid="social-unlink-${pid}"]`
        );
        if (state) {
            state.textContent = connected ? 'مرتبط' : 'غير مرتبط';
            state.classList.toggle('is-linked', connected);
        }
        if (name) {
            if (connected) {
                const label = account.display_name || account.username;
                name.textContent = label ? `الحساب: ${label}` : '';
                name.hidden = !label;
            } else {
                name.hidden = true;
            }
        }
        if (connect) {
            connect.hidden = connected;
            connect.disabled = false;
            connect.textContent = 'بدء';
        }
        if (unlink) {
            unlink.hidden = !connected;
            unlink.disabled = false;
        }
    }

    function _setError(pid, message) {
        if (!_page) {
            return;
        }
        const box = _page.querySelector(`[data-testid="social-error-${pid}"]`);
        if (!box) {
            return;
        }
        box.textContent = message || '';
        box.hidden = !message;
    }

    /* ── Real actions ───────────────────────────────────────────── */

    async function _connect(pid) {
        _haptic();
        _setError(pid, '');
        const connect = _page.querySelector(
            `[data-testid="social-connect-${pid}"]`
        );
        _state[pid] = 'connecting';
        if (connect) {
            connect.disabled = true;
            connect.textContent = 'جارٍ الربط…';
        }
        try {
            const response = await fetch(
                `/api/social/${pid}/connect`, { headers: _headers(false) }
            );
            const data = await response.json().catch(() => (null));
            if (!response.ok || !data || !data.authorize_url) {
                const code = (data && data.error) || 'network';
                _setError(pid, OUTCOMES[code] || OUTCOMES.network);
                _renderAccount(pid, null);
                return;
            }
            // Leave for the provider's consent page; the fixed
            // `#<provider>=<outcome>` marker brings the result back.
            window.location.href = data.authorize_url;
        } catch (err) {
            _setError(pid, OUTCOMES.network);
            _renderAccount(pid, null);
        }
    }

    async function _unlink(pid) {
        _haptic();
        _setError(pid, '');
        const unlink = _page.querySelector(
            `[data-testid="social-unlink-${pid}"]`
        );
        if (unlink) {
            unlink.disabled = true;
            unlink.textContent = 'جارٍ الفصل…';
        }
        try {
            const response = await fetch(
                `/api/social/${pid}/unlink`,
                { method: 'POST', headers: _headers(false) }
            );
            const data = await response.json().catch(() => (null));
            if (!response.ok || !data || data.ok !== true) {
                _setError(pid, 'تعذّر فصل الحساب، حاول مرة أخرى');
                _renderAccount(pid, null);
                return;
            }
            _renderAccount(pid, null);
        } catch (err) {
            _setError(pid, OUTCOMES.network);
            _renderAccount(pid, null);
        }
    }

    /** Refresh every card from GET /api/social/accounts (in place). */
    async function _refresh() {
        try {
            const response = await fetch(ACCOUNTS_URL, {
                headers: _headers(false),
            });
            const data = await response.json().catch(() => (null));
            if (!response.ok || !data || data.ok !== true) {
                return; // keep the neutral «غير مرتبط» skeleton
            }
            const accounts = Array.isArray(data.accounts) ? data.accounts : [];
            for (const provider of PROVIDERS) {
                const account = accounts.find(
                    (a) => a.provider === provider.id
                ) || null;
                _renderAccount(provider.id, account);
            }
        } catch (err) {
            // Offline/auth failure: the skeleton states stay.
        }
    }

    /**
     * Consume the one-shot `#<provider>=<outcome>` marker left by the
     * OAuth round trip.  Only registry ids and known outcomes are ever
     * accepted (the fragment is rebuilt from allowlisted literals).
     */
    function _consumeRedirectResult() {
        const match = /^#([a-z]+)=([a-z_]+)$/.exec(window.location.hash || '');
        if (!match) {
            return;
        }
        const provider = match[1];
        const outcome = match[2];
        const known = PROVIDERS.some((p) => p.id === provider);
        if (!known) {
            return;
        }
        const message = OUTCOMES[outcome];
        if (message) {
            _setError(provider, message);
        }
        // Drop the marker so a refresh cannot replay it.
        if (window.history && window.history.replaceState) {
            window.history.replaceState(null, '', window.location.pathname);
        }
    }

    /* ── Page ───────────────────────────────────────────────────── */

    /**
     * Build and return the full Social Accounts page DOM element.
     */
    function render() {
        const page = document.createElement('div');
        page.className = 'page page-social';
        page.setAttribute('data-testid', 'social-page');
        _page = page;

        page.innerHTML = `
            <header class="social-header">
                <button type="button" class="social-back"
                        data-testid="social-back"
                        aria-label="الرجوع إلى حسابي">
                    <svg viewBox="0 0 24 24" aria-hidden="true">
                        <path d="M15 5 L8 12 L15 19" fill="none"
                              stroke="currentColor" stroke-width="2.5"
                              stroke-linecap="round" stroke-linejoin="round"/>
                    </svg>
                </button>
                <h2 class="social-title" data-testid="social-page-title">
                    الحسابات الاجتماعية
                </h2>
                <span class="social-header-spacer" aria-hidden="true"></span>
            </header>
            <div class="page-content social-content">
                <p class="social-intro">
                    اربط حساباتك لتفتح مهام المنصات وتنفيذها بحسابك
                    الحقيقي — الحساب المرتبط يُطلب عند بدء المهمة.
                </p>
                <div class="social-list" data-testid="social-accounts-list">
                </div>
            </div>
        `;

        const list = page.querySelector('[data-testid="social-accounts-list"]');
        for (const provider of PROVIDERS) {
            list.appendChild(_card(provider));
        }

        page.querySelector('[data-testid="social-back"]')
            .addEventListener('click', () => {
                _haptic();
                // Back returns to the Account page (the entry point) —
                // the existing router, no second navigation system.
                Navigation.navigateTo('profile');
            });

        _consumeRedirectResult();
        _refresh();

        return page;
    }

    return { render };
})();

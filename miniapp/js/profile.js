/**
 * Account Page Component
 * Renders the «حسابي» page with the caller's own data —
 * and only their own data:
 *
 *   • identity (name, username, photo, Telegram id) from the
 *     SAME source Home's welcome card reads (TelegramApp.getUser())
 *   • account figures (available balance, lifetime earnings,
 *     completed / in-progress tasks) from GET /api/me — the
 *     read-only account summary the backend serves to the
 *     verified initData user
 *   • two wallet shortcuts (الإيداع / السحب) under the account
 *     card: pure navigation + delegation — they open the Wallet
 *     page through the existing router and then run the matching
 *     action through the shared Wallet.openAction() dispatch
 *     (wallet.js).  No money logic, no fetch, no rule duplication
 *     lives in this file; the withdrawal work rules (the backend's
 *     minimum amount and the no-pending-request block) stay owned
 *     by withdrawal.js and the backend, exactly as on the Wallet
 *     page itself — see withdrawal_rules.py for the numbers.
 *
 * Nothing is invented: every figure ships as a neutral «—»
 * placeholder and is replaced only by a value the backend
 * confirmed; a failed, errored or malformed read keeps the
 * placeholder.  The backend defines no XP or progression
 * tier, so none is ever shown.
 */

// ── Feature flag: Social Accounts entry (page + route) ─────────────
// SHOW_SOCIAL_ACCOUNTS_PAGE controls the «الحسابات الاجتماعية»
// entry on this page AND the matching page === 'social' route in
// app.js (any old navigation to that page lands on this Account
// page instead). The entry markup, the social-accounts.js page
// module, every OAuth service and every linked account row stay
// fully intact — this flag only hides the way in. Set it to `true`
// to restore the entry exactly as it is today (pair it with
// SHOW_ACCOUNT_LINKING in home.js to restore the Home section too).
const SHOW_SOCIAL_ACCOUNTS_PAGE = false;

const Profile = (() => {
    const ACCOUNT_URL = '/api/me';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';

    /**
     * Build and return the full Account page DOM element.
     */
    function render() {
        const page = document.createElement('div');
        page.className = 'page page-profile';
        page.setAttribute('data-testid', 'profile-page');

        // Static skeleton only: every user-controlled value
        // is filled below through textContent/setAttribute,
        // never interpolated into markup.
        page.innerHTML = `
            <div class="page-header">
                <h2>حسابي</h2>
            </div>
            <div class="page-content">
                <section class="profile-section" data-testid="profile-identity">
                    <div class="welcome-card">
                        <div class="welcome-avatar" data-testid="profile-avatar"></div>
                        <div class="welcome-info">
                            <span class="welcome-name" data-testid="profile-name">—</span>
                            <span class="welcome-username" data-testid="profile-username" hidden></span>
                        </div>
                    </div>
                </section>
                <section class="profile-section" data-testid="profile-account">
                    <div class="profile-field">
                        <span class="profile-field-label">الرصيد المتاح</span>
                        <span class="profile-field-value profile-money" data-testid="profile-balance">—</span>
                    </div>
                    <div class="profile-field">
                        <span class="profile-field-label">إجمالي الأرباح</span>
                        <span class="profile-field-value profile-money" data-testid="profile-earnings">—</span>
                    </div>
                    <div class="profile-field">
                        <span class="profile-field-label">المهام المكتملة</span>
                        <span class="profile-field-value" data-testid="profile-completed">—</span>
                    </div>
                    <div class="profile-field">
                        <span class="profile-field-label">قيد التنفيذ</span>
                        <span class="profile-field-value" data-testid="profile-progress">—</span>
                    </div>
                </section>
                <section class="profile-section profile-actions"
                         data-testid="profile-actions">
                    <div class="profile-action-col">
                        <button type="button"
                                class="profile-action profile-action-deposit"
                                data-testid="profile-deposit-button">
                            <span class="btn-arrow" aria-hidden="true">⬇</span>
                            <span class="profile-action-label">الإيداع</span>
                        </button>
                        <span class="profile-action-caption">شحن رصيدك</span>
                    </div>
                    <div class="profile-action-col">
                        <button type="button"
                                class="profile-action profile-action-withdraw"
                                data-testid="profile-withdraw-button">
                            <span class="btn-arrow" aria-hidden="true">⬆</span>
                            <span class="profile-action-label">السحب</span>
                        </button>
                        <span class="profile-action-caption">تحويل إلى محفظتك</span>
                    </div>
                </section>
                <section class="profile-section" data-testid="profile-details">
                    <div class="profile-field">
                        <span class="profile-field-label">المعرّف</span>
                        <span class="profile-field-value" data-testid="profile-id">—</span>
                    </div>
                </section>

                <button type="button" class="review-entry" data-goto="review" data-testid="review-entry" hidden>مراجعة الإثباتات</button>
            </div>
        `;

        _fillIdentity(page);
        _loadAccount(page);

        // Social Accounts entry — hidden behind SHOW_SOCIAL_ACCOUNTS_PAGE
        // (product decision: reveal it again once the automatic task
        // verification ships per platform). Static markup only: the
        // section is built as its OWN element below, so the identity
        // template above never interpolates it (reviewer-UI rule: no
        // dynamic interpolation in any innerHTML assignment).
        if (SHOW_SOCIAL_ACCOUNTS_PAGE) {
            const socialSection = document.createElement('section');
            socialSection.className = 'profile-section';
            socialSection.setAttribute(
                'data-testid', 'profile-social-section'
            );
            socialSection.innerHTML = `
                <button type="button" class="profile-social-entry"
                        data-goto="social"
                        data-testid="profile-social-entry">
                    <span class="profile-social-entry-icon"
                          aria-hidden="true">🔗</span>
                    <span class="profile-social-entry-label"
                          >الحسابات الاجتماعية</span>
                    <span class="profile-social-entry-hint"
                          >X · TikTok · Instagram · YouTube · Facebook</span>
                </button>
            `;
            const socialSlot = page.querySelector('.page-content');
            if (socialSlot) {
                socialSlot.appendChild(socialSection);
            }
        }

        // Wallet shortcuts under the account card: each opens the
        // Wallet page through the existing router FIRST, then runs
        // the matching action through the shared Wallet.openAction
        // dispatch (wallet.js) — navigate, then act.
        _wireWalletShortcut(page, 'profile-deposit-button', () => {
            Navigation.navigateTo('wallet');
            Wallet.openAction('deposit');
        });
        _wireWalletShortcut(page, 'profile-withdraw-button', () => {
            Navigation.navigateTo('wallet');
            Wallet.openAction('withdraw');
        });

        return page;
    }

    /* ── Wallet shortcuts (الإيداع / السحب) ────────────────────── */

    /** Existing project haptic helper pattern (same as wallet.js). */
    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    /**
     * Wire one Account-page wallet shortcut.  The listener body the
     * caller provides is always the same two-step contract, in
     * order — navigate FIRST, then act:
     *
     *   1. ``Navigation.navigateTo('wallet')`` — open the Wallet
     *      page through the EXISTING router (the same entry the
     *      Home wallet icon uses; still only one router);
     *   2. ``Wallet.openAction('deposit' | 'withdraw')`` — run the
     *      matching action through the single shared dispatch in
     *      wallet.js, so this file never re-implements «which panel
     *      opens».  The withdrawal work rules (the minimum amount,
     *      no request while another is pending) therefore keep
     *      flowing through the exact same withdrawal.js / backend
     *      path the Wallet page's own buttons use.
     *
     * No fetch, no amount parsing, no money handling lives here.
     */
    function _wireWalletShortcut(page, testid, run) {
        const button = page.querySelector(`[data-testid="${testid}"]`);
        if (!button) {
            return;
        }
        button.addEventListener('click', () => {
            _haptic();
            run();
        });
    }

    /* ── Identity (Telegram user) ────────────────────────── */

    /**
     * Fill the identity card from the Telegram user object —
     * the same extraction convention Home's welcome card uses.
     */
    function _fillIdentity(page) {
        const user = typeof TelegramApp !== 'undefined'
            ? TelegramApp.getUser()
            : null;

        const firstName = user?.first_name || null;
        const lastName = user?.last_name || null;
        const username = user?.username || null;
        const photoUrl = user?.photo_url || null;
        const userId = user?.id ?? null;

        // Avatar: the Telegram photo when it is served over
        // https, otherwise the neutral placeholder — the same
        // avatar pattern Home uses.
        const avatar = page.querySelector('[data-testid="profile-avatar"]');
        if (avatar) {
            if (photoUrl && photoUrl.startsWith('https://')) {
                const img = document.createElement('img');
                img.className = 'avatar-img';
                img.setAttribute('data-testid', 'profile-avatar-img');
                img.alt = '';
                img.src = photoUrl;
                avatar.appendChild(img);
            } else {
                avatar.innerHTML = '<span class="avatar-placeholder">👤</span>';
            }
        }

        // Display name: first_name plus last_name when Telegram
        // provides them; the neutral dash otherwise.
        const name = page.querySelector('[data-testid="profile-name"]');
        if (name) {
            name.textContent = [firstName, lastName]
                .filter(Boolean)
                .join(' ') || '—';
        }

        // Username: the row ships hidden and is revealed only
        // when Telegram actually provides a username.
        const usernameEl = page.querySelector('[data-testid="profile-username"]');
        if (usernameEl) {
            if (username) {
                usernameEl.textContent = `@${username}`;
                usernameEl.hidden = false;
            } else {
                usernameEl.hidden = true;
            }
        }

        // Telegram user id — the account's stable identifier.
        const id = page.querySelector('[data-testid="profile-id"]');
        if (id) {
            id.textContent = userId === null ? '—' : String(userId);
        }
    }

    /* ── Account figures (GET /api/me) ───────────────────── */

    /** Verified Telegram initData — same source the Tasks page uses. */
    function _initData() {
        return (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData)
            ? TelegramApp.getInitData()
            : '';
    }

    function _headers() {
        const headers = {};
        headers[INIT_DATA_HEADER] = _initData();
        return headers;
    }

    async function _parse(response) {
        try {
            return await response.json();
        } catch (error) {
            return null;
        }
    }

    /**
     * Exact atomic USDT display for a units value — the shared
     * WalletData formatter (integer math only) plus the currency
     * label.  Returns null while there is no exact value to show,
     * so the row keeps its neutral placeholder.
     */
    function _formatUsdt(units) {
        if (typeof units !== 'number' ||
            !Number.isSafeInteger(units) || units < 0) {
            return null;
        }
        if (typeof WalletData === 'undefined' || !WalletData ||
            typeof WalletData.formatUsdt !== 'function') {
            return null;
        }
        const text = WalletData.formatUsdt(units);
        if (!text || text === '—') {
            return null;
        }
        return text + ' USDT';
    }

    /** A confirmed non-negative safe-integer count, or null. */
    function _count(value) {
        return (typeof value === 'number' &&
            Number.isSafeInteger(value) && value >= 0)
            ? String(value)
            : null;
    }

    /** Replace one placeholder — only with a confirmed value. */
    function _setText(page, testid, text) {
        const el = page.querySelector(`[data-testid="${testid}"]`);
        if (el && text !== null) {
            el.textContent = text;
        }
    }

    /**
     * Fetch the caller's own account summary.  Every figure is
     * replaced only when the backend confirmed the read AND the
     * value is an exact safe integer; anything else keeps the
     * «—» placeholder — an unknown figure is never guessed.
     */
    async function _loadAccount(page) {
        let data = null;
        let ok = false;
        try {
            const response = await fetch(ACCOUNT_URL, { headers: _headers() });
            data = await _parse(response);
            ok = response.ok && !!data && data.ok === true;
        } catch (error) {
            ok = false;
        }
        if (!ok) {
            return;
        }

        const wallet = data.wallet || {};
        const stats = data.stats || {};

        _setText(page, 'profile-balance',
            _formatUsdt(wallet.availableUnits));
        _setText(page, 'profile-earnings',
            _formatUsdt(stats.earnedUnits));
        _setText(page, 'profile-completed',
            _count(stats.completedTasks));
        _setText(page, 'profile-progress',
            _count(stats.inProgressTasks));
    }

    return { render };
})();

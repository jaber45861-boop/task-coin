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
 *   • MARKET daily check-in card directly below the account
 *     (balance) card, mounted through Market.mountDaily()
 *     (market.js) — the backend owns the one-claim-per-Cairo-day
 *     rule and every credit; this page only hosts the card.
 *
 * Nothing is invented: every figure ships as a neutral «—»
 * placeholder and is replaced only by a value the backend
 * confirmed; a failed, errored or malformed read keeps the
 * placeholder.  The backend defines no XP or progression
 * tier, so none is ever shown.
 */
const Profile = (() => {
    const ACCOUNT_URL = '/api/me';
    const REFERRAL_URL = '/api/referral';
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
                <section class="profile-section" data-testid="profile-market-daily">
                    <div data-testid="market-daily-slot"></div>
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
                <section class="profile-section" data-testid="profile-referral">
                    <h3 class="referral-title" data-testid="referral-title">دعوة الأصدقاء</h3>
                    <p class="referral-caption">شارك رابطك الخاص مع أصدقائك ليسجّلو عبره</p>
                    <input type="text" readonly class="referral-link" data-testid="referral-link" value="" placeholder="—">
                    <div class="referral-buttons">
                        <button type="button" class="referral-btn referral-copy" data-testid="referral-copy">نسخ الرابط</button>
                        <button type="button" class="referral-btn referral-share" data-testid="referral-share">مشاركة عبر تيليجرام</button>
                    </div>
                    <div class="profile-field referral-count">
                        <span class="profile-field-label">المسجّلون عبر رابطك</span>
                        <span class="profile-field-value" data-testid="referral-count">—</span>
                    </div>
                </section>
                <button type="button" class="review-entry" data-goto="review" data-testid="review-entry" hidden>مراجعة الإثباتات</button>
            </div>
        `;

        _fillIdentity(page);
        _loadAccount(page);
        _loadReferral(page);

        // MARKET daily check-in directly below the balance card:
        // a presentation mount only — Market renders the card and
        // the backend owns the daily rule and any credit.
        const dailySlot = page.querySelector(
            '[data-testid="market-daily-slot"]');
        if (dailySlot && typeof Market !== 'undefined' && Market.mountDaily) {
            Market.mountDaily(dailySlot);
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

        // Invite link: copy + Telegram share (presentation only —
        // the link value itself always arrives from GET /api/referral).
        _wireReferral(page);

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

    /* ── Friend invitation (GET /api/referral) ──────────────── */

    /**
     * Fill the invite section.  The link and the count come ONLY
     * from the verified-server response — this page never builds
     * the link itself (no bot name, no user id in the client) —
     * and every failure keeps the neutral placeholders, exactly
     * like the account figures above.
     */
    async function _loadReferral(page) {
        let data = null;
        let ok = false;
        try {
            const response = await fetch(REFERRAL_URL, { headers: _headers() });
            data = await _parse(response);
            ok = response.ok && !!data && data.ok === true;
        } catch (error) {
            ok = false;
        }
        if (!ok) {
            return;
        }
        const linkInput = page.querySelector('[data-testid="referral-link"]');
        if (linkInput && typeof data.link === 'string' && data.link) {
            linkInput.value = data.link;
        }
        _setText(page, 'referral-count', _count(data.invitedCount));
    }

    /**
     * Copy + Telegram-share wiring for the invite section.
     *
     * Copy: navigator.clipboard first, select/execCommand fallback
     * for older webviews — success feedback only after the browser
     * confirmed the copy.
     *
     * Share: the official t.me/share/url sheet, opened through the
     * Telegram WebApp bridge when present (the same path the mobile
     * and desktop Telegram clients handle natively) and window.open
     * in plain browsers.
     */
    function _wireReferral(page) {
        const linkInput = page.querySelector('[data-testid="referral-link"]');
        const copyBtn = page.querySelector('[data-testid="referral-copy"]');
        const shareBtn = page.querySelector('[data-testid="referral-share"]');
        if (!linkInput || !copyBtn || !shareBtn) {
            return;
        }

        copyBtn.addEventListener('click', async () => {
            _haptic();
            const link = linkInput.value;
            if (!link) {
                return;
            }
            let copied = false;
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(link);
                    copied = true;
                }
            } catch (error) {
                copied = false;
            }
            if (!copied) {
                try {
                    linkInput.focus();
                    linkInput.select();
                    copied = document.execCommand('copy');
                } catch (error) {
                    copied = false;
                }
            }
            if (copied) {
                const original = copyBtn.textContent;
                copyBtn.textContent = 'تم النسخ ✓';
                setTimeout(() => {
                    copyBtn.textContent = original;
                }, 1500);
            }
        });

        shareBtn.addEventListener('click', () => {
            _haptic();
            const link = linkInput.value;
            if (!link) {
                return;
            }
            const shareUrl = 'https://t.me/share/url?url='
                + encodeURIComponent(link);
            const webApp = window.Telegram && window.Telegram.WebApp;
            if (webApp && typeof webApp.openTelegramLink === 'function') {
                webApp.openTelegramLink(shareUrl);
            } else {
                window.open(shareUrl, '_blank');
            }
        });
    }

    return { render };
})();

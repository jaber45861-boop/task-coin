/**
 * MARKET Rewards + Airdrop pages.
 *
 * Two display-only surfaces over the `/api/market/*` read APIs:
 *   - MARKET Rewards: daily-login streak card (claim), balances by
 *     source, and the independent ads section (enabled networks +
 *     the user's view history).  Watching an ad never credits from
 *     the client — MARKET is credited only after the network's
 *     verified server callback confirms the view server-side.
 *   - Airdrop: earned / eligible / locked / claimable balances,
 *     total distributed, airdrop status and distribution history.
 *     There is deliberately NO claim/transfer button: no TON
 *     transfer exists until the owner approves the mechanism.
 *
 * Identity comes only from the verified Telegram initData header
 * (same pattern as wallet-data.js / tasks.js); the client never
 * decides balances — every number is rendered from the API.
 */
const Market = (() => {
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';
    const OVERVIEW_URL = '/api/market/overview';
    const CLAIM_URL = '/api/market/daily/claim';
    const NETWORKS_URL = '/api/market/ads/networks';
    const VIEWS_URL = '/api/market/ads/views';
    const AIRDROP_URL = '/api/market/airdrop';

    const SOURCE_LABELS = {
        daily: 'تسجيل الدخول اليومي',
        task: 'المهام',
        ad: 'الإعلانات',
        adjustment: 'تعديلات الإدارة'
    };
    const STATUS_LABELS = {
        not_started: 'الإيردروب لم يبدأ بعد — رصيدك محفوظ ومقفل',
        upcoming: 'الإيردروب قيد التحضير',
        locked: 'الأرصدة مقفلة حالياً',
        active: 'مرحلة التوزيع مفعّلة — رصيدك مؤهل للمطالبة عند فتح المطالبة الرسمية',
        distributing: 'جاري التوزيع على مراحل',
        completed: 'اكتمل التوزيع'
    };
    const VIEW_LABELS = {
        pending: 'بانتظار تأكيد الشبكة',
        credited: 'تم الاحتساب',
        expired: 'انتهت',
        rejected: 'مرفوضة'
    };

    /* ── tiny DOM + API helpers (project patterns) ──────────────── */

    function _el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text != null) node.textContent = text;
        return node;
    }

    function _initData() {
        if (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData) {
            return TelegramApp.getInitData();
        }
        return window.Telegram?.WebApp?.initData || '';
    }

    function _headers(withJson) {
        const headers = {};
        const initData = _initData();
        if (initData) headers[INIT_DATA_HEADER] = initData;
        if (withJson) headers['Content-Type'] = 'application/json';
        return headers;
    }

    async function _get(url) {
        try {
            const response = await fetch(url, { headers: _headers(false) });
            return await response.json();
        } catch (error) {
            return { ok: false };
        }
    }

    async function _post(url, body) {
        try {
            const response = await fetch(url, {
                method: 'POST',
                headers: _headers(true),
                body: JSON.stringify(body || {})
            });
            return await response.json();
        } catch (error) {
            return { ok: false };
        }
    }

    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    function _fmt(amount) {
        return `${amount} MARKET`;
    }

    function _card(title) {
        const card = _el('div', 'market-card');
        if (title) card.appendChild(_el('h3', null, title));
        return card;
    }

    function _row(label, valueText) {
        const row = _el('div', 'market-row');
        row.appendChild(_el('span', null, label));
        row.appendChild(_el('strong', null, valueText));
        return row;
    }

    function _header(page, title, backPage) {
        const header = _el('div', 'page-header');
        if (backPage) {
            const back = _el('button', 'market-back', '‹ رجوع');
            back.type = 'button';
            back.setAttribute('data-goto', backPage);
            header.appendChild(back);
        }
        header.appendChild(_el('h2', null, title));
        return header;
    }

    function _loadError() {
        return _el('p', 'placeholder-text',
            'تعذر تحميل البيانات. افتح التطبيق من تيليجرام وحاول مرة أخرى.');
    }

    /* ── MARKET Rewards page ────────────────────────────────────── */

    function renderRewards() {
        const page = _el('div', 'page page-market');
        page.setAttribute('data-testid', 'market-page');
        page.appendChild(_header(page, '🪙 MARKET Rewards', 'airdrop'));

        const dailyCard = _card('🎁 مكافأة تسجيل الدخول اليومي');
        const dailyBody = _el('div');
        dailyCard.appendChild(dailyBody);
        page.appendChild(dailyCard);

        const balanceCard = _card('💰 رصيد MARKET حسب المصدر');
        const balanceBody = _el('div');
        balanceCard.appendChild(balanceBody);
        page.appendChild(balanceCard);

        const adsCard = _card('📺 شاهد الإعلانات واربح MARKET');
        const adsBody = _el('div');
        adsCard.appendChild(adsBody);
        page.appendChild(adsCard);

        _loadRewards(dailyBody, balanceBody, adsBody);
        return page;
    }

    async function _loadRewards(dailyBody, balanceBody, adsBody) {
        const overview = await _get(OVERVIEW_URL);
        if (!overview || overview.ok !== true) {
            dailyBody.appendChild(_loadError());
            return;
        }
        _fillDaily(dailyBody, overview);
        _fillBalances(balanceBody, overview);
        await _fillAds(adsBody, overview);
    }

    function _fillDaily(body, overview) {
        body.textContent = '';
        const daily = overview.daily || {};
        const enabled = overview.enabled !== false;

        const streakRow = _el('div', 'streak-dots');
        streakRow.setAttribute('data-testid', 'market-streak-dots');
        const filled = daily.claimed_today
            ? daily.current_streak
            : daily.current_streak;
        for (let day = 1; day <= 7; day++) {
            const dot = _el('span',
                'streak-dot' + (day <= filled ? ' filled' : ''), String(day));
            streakRow.appendChild(dot);
        }
        body.appendChild(streakRow);

        if (!enabled) {
            body.appendChild(_el('p', 'market-note',
                'نظام MARKET غير مفعّل حالياً.'));
            return;
        }

        if (daily.claimed_today) {
            body.appendChild(_el('p', 'market-row-text',
                `✅ تم استلام مكافأة اليوم (${_fmt(daily.today_reward)}) — عد غداً لمواصلة السلسلة`));
            return;
        }

        body.appendChild(_el('p', 'market-row-text',
            `اليوم ${daily.next_streak_day} من السلسلة — المكافأة ${_fmt(daily.next_reward)}`));
        const button = _el('button', 'market-btn', 'استلم المكافأة اليومية');
        button.type = 'button';
        button.setAttribute('data-testid', 'market-claim');
        button.addEventListener('click', async () => {
            button.disabled = true;
            _haptic();
            const result = await _post(CLAIM_URL, {});
            if (result && result.ok === true) {
                const fresh = await _get(OVERVIEW_URL);
                if (fresh && fresh.ok === true) {
                    _fillDaily(body, fresh);
                    const dailyEl = body.closest('.market-card');
                    if (dailyEl && dailyEl.nextElementSibling) {
                        const balanceBody = dailyEl.nextElementSibling
                            .querySelector(':scope > div:last-child');
                        if (balanceBody) _fillBalances(balanceBody, fresh);
                    }
                } else {
                    button.disabled = false;
                }
            } else {
                button.disabled = false;
                const note = _el('p', 'market-note',
                    (result && result.message) || 'تعذر الاستلام حالياً.');
                body.appendChild(note);
            }
        });
        body.appendChild(button);
    }

    function _fillBalances(body, overview) {
        body.textContent = '';
        body.appendChild(_row('إجمالي المكتسب', _fmt(overview.balance_earned || 0)));
        const bySource = overview.balance_by_source || {};
        Object.keys(SOURCE_LABELS).forEach((source) => {
            body.appendChild(_row(
                SOURCE_LABELS[source], _fmt(bySource[source] || 0)));
        });
    }

    async function _fillAds(body, overview) {
        body.textContent = '';
        if (overview.enabled === false) {
            body.appendChild(_el('p', 'market-note', 'نظام MARKET غير مفعّل حالياً.'));
            return;
        }

        const [networksData, viewsData] = await Promise.all([
            _get(NETWORKS_URL),
            _get(VIEWS_URL)
        ]);

        if (!networksData || networksData.ok !== true) {
            body.appendChild(_loadError());
            return;
        }

        const networks = networksData.networks || [];
        if (!networks.length) {
            body.appendChild(_el('p', 'market-note',
                'لا توجد شبكات إعلانية مفعّلة حالياً. عد لاحقاً.'));
        } else {
            networks.forEach((network) => {
                const row = _el('div', 'market-network');
                const info = _el('div');
                info.appendChild(_el('strong', 'market-network-name', network.name));
                info.appendChild(_el('span', 'market-note',
                    `المكافأة بعد التأكيد: ${_fmt(network.reward_amount || 0)}`));
                row.appendChild(info);

                const button = _el('button', 'market-btn market-btn-small', 'شاهد الآن');
                button.type = 'button';
                button.setAttribute('data-testid', 'market-watch');
                button.addEventListener('click', async () => {
                    button.disabled = true;
                    _haptic();
                    const created = await _post(VIEWS_URL, { network_id: network.id });
                    if (created && created.ok === true) {
                        body.appendChild(_el('p', 'market-note',
                            'تم تسجيل المشاهدة — تُحتسب المكافأة بعد تأكيد الشبكة الإعلانية.'));
                        // For Adsun, also start the existing watch flow in
                        // the mounted slot below; the MARKET credit still
                        // arrives only via the verified server callback.
                        if (network.name === 'adsun') {
                            const adsunButton = body.querySelector(
                                '[data-testid="market-adsun-slot"] [data-testid="adsun-watch"]');
                            if (adsunButton) adsunButton.click();
                        }
                        _fillViews(body, (await _get(VIEWS_URL)).views || []);
                    } else {
                        button.disabled = false;
                        body.appendChild(_el('p', 'market-note',
                            (created && created.message) || 'تعذر بدء المشاهدة حالياً.'));
                    }
                });
                row.appendChild(button);
                body.appendChild(row);
            });

            // The existing Adsun watch surface (unchanged EGP flow),
            // mounted in its own slot for networks that use it.
            if (typeof Adsun !== 'undefined' && typeof Adsun.mount === 'function') {
                const slot = _el('div', 'adsun-slot');
                slot.setAttribute('data-testid', 'market-adsun-slot');
                body.appendChild(slot);
                Adsun.mount(slot);
            }
        }

        body.appendChild(_el('h4', 'market-subhead', 'مشاهداتي الأخيرة'));
        const viewsBody = _el('div');
        body.appendChild(viewsBody);
        _fillViews(viewsBody,
            (viewsData && viewsData.ok === true) ? (viewsData.views || []) : []);
    }

    function _fillViews(body, views) {
        body.textContent = '';
        if (!views || !views.length) {
            body.appendChild(_el('p', 'market-note', 'لا توجد مشاهدات مسجلة بعد.'));
            return;
        }
        views.slice(0, 10).forEach((view) => {
            const row = _el('div', 'market-row');
            const label = view.network_name || 'إعلان';
            row.appendChild(_el('span', null, label));
            const chip = _el('span',
                `market-chip chip-${view.status}`,
                VIEW_LABELS[view.status] || view.status);
            row.appendChild(chip);
            body.appendChild(row);
        });
    }

    /* ── Airdrop page ───────────────────────────────────────────── */

    function renderAirdrop() {
        const page = _el('div', 'page page-airdrop');
        page.setAttribute('data-testid', 'airdrop-page');
        page.appendChild(_header(page, '🪂 Airdrop', null));

        const summaryCard = _card('رصيد MARKET');
        const summaryBody = _el('div');
        summaryCard.appendChild(summaryBody);
        page.appendChild(summaryCard);

        const historyCard = _card('سجل التوزيعات');
        const historyBody = _el('div');
        historyCard.appendChild(historyBody);
        page.appendChild(historyCard);

        const earnButton = _el('button', 'market-btn', '🪙 MARKET Rewards — اكسب المزيد');
        earnButton.type = 'button';
        earnButton.setAttribute('data-goto', 'market');
        earnButton.setAttribute('data-testid', 'airdrop-goto-market');
        page.appendChild(earnButton);

        page.appendChild(_el('p', 'market-note',
            'رصيد MARKET نقاط مكافأة داخل التطبيق. لا يوجد زر مطالبة أو تحويل ' +
            'فعلي حالياً، ولا يضمن الرصيد أي سعر صرف أو سيولة نقدية مستقبلية.'));

        _loadAirdrop(summaryBody, historyBody);
        return page;
    }

    async function _loadAirdrop(summaryBody, historyBody) {
        const data = await _get(AIRDROP_URL);
        if (!data || data.ok !== true) {
            summaryBody.appendChild(_loadError());
            return;
        }

        const statusText = STATUS_LABELS[data.airdrop_status] || STATUS_LABELS.not_started;
        summaryBody.appendChild(_el('p', 'market-status', statusText));
        summaryBody.appendChild(_row('الرصيد المكتسب', _fmt(data.balance_earned || 0)));
        summaryBody.appendChild(_row('الرصيد المؤهل للتوزيع', _fmt(data.balance_eligible || 0)));
        summaryBody.appendChild(_row('الرصيد المقفل', _fmt(data.balance_locked || 0)));
        summaryBody.appendChild(_row('الرصيد المتاح للمطالبة', _fmt(data.balance_claimable || 0)));
        summaryBody.appendChild(_row('إجمالي ما تم توزيعه', _fmt(data.total_distributed || 0)));

        const distributions = data.distributions || [];
        if (!distributions.length) {
            historyBody.appendChild(_el('p', 'market-note', 'لا توجد توزيعات معتمدة بعد.'));
            return;
        }
        distributions.forEach((entry) => {
            const when = entry.completed_at || entry.allocated_at || '';
            historyBody.appendChild(_row(
                when ? `توزيع — ${when}` : 'توزيع',
                `+${entry.amount} MARKET`));
        });
    }

    return {
        renderRewards,
        renderAirdrop
    };
})();

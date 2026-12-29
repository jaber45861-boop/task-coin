/**
 * MARKET Rewards + Airdrop pages.
 *
 * Two display-only surfaces over the `/api/market/*` read APIs:
 *   - MARKET Rewards: daily-login streak card (claim), balances by
 *     source, and the independent ads section (enabled networks +
 *     the user's view history).  The same daily card is mounted on
 *     the Account page (حسابي) directly below the balance card via
 *     mountDaily() — one component, one backend, no duplicate logic.
 *     Watching an ad never credits from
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
    const COIN_IMG = 'assets/market-coin.png';
    const FALLBACK_SCHEDULE = [2, 4, 6, 8, 10, 12, 15];
    let _dailyTimer = null;
    let _balanceBody = null;
    let _dailyRetryTimer = null;
    let _dailyRefreshPromise = null;
    let _dailyRenderSeq = 0;
    const DAILY_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 16000, 30000];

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

        // The daily section renders its own black/gold card (same
        // component the Account page mounts below the balance).
        const dailyBody = _el('div', 'market-daily-slot');
        dailyBody.setAttribute('data-testid', 'market-daily-slot');
        page.appendChild(dailyBody);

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
        _balanceBody = balanceBody;
        _fillDaily(dailyBody, overview);
        _fillBalances(balanceBody, overview);
        await _fillAds(adsBody, overview);
    }

    /* ── Daily countdown (next Africa/Cairo midnight) ─────────── */

    function _clearDailyTimer() {
        if (_dailyTimer) {
            clearInterval(_dailyTimer);
            _dailyTimer = null;
        }
        if (_dailyRetryTimer) {
            clearTimeout(_dailyRetryTimer);
            _dailyRetryTimer = null;
        }
    }

    function _nextCairoMidnightMs() {
        // Fallback for older API payloads without next_day_starts_at:
        // seconds left in the current Africa/Cairo day, from Intl.
        try {
            const parts = new Intl.DateTimeFormat('en-US', {
                timeZone: 'Africa/Cairo', hour12: false,
                hour: '2-digit', minute: '2-digit', second: '2-digit'
            }).formatToParts(new Date());
            const get = (type) => {
                const part = parts.find((p) => p.type === type);
                return part ? parseInt(part.value, 10) : 0;
            };
            const sinceMidnight = (get('hour') % 24) * 3600
                + get('minute') * 60 + get('second');
            return Date.now() + (86400 - sinceMidnight) * 1000;
        } catch (e) {
            return Date.now() + 3600000;
        }
    }

    function _startDailyCountdown(valueEl, body, daily) {
        _clearDailyTimer();
        let target = (daily && daily.next_day_starts_at)
            ? Date.parse(daily.next_day_starts_at) : NaN;
        if (!Number.isFinite(target)) target = _nextCairoMidnightMs();
        const tick = () => {
            if (!document.contains(valueEl)) {
                _clearDailyTimer();
                return;
            }
            const diff = target - Date.now();
            if (diff <= 0) {
                _clearDailyTimer();
                valueEl.textContent = '00:00:00';
                _markDailyStale(body);
                _refreshDailyWithRetry(body, 0);
                return;
            }
            const totalSeconds = Math.floor(diff / 1000);
            const pad = (n) => String(n).padStart(2, '0');
            valueEl.textContent = `${pad(Math.floor(totalSeconds / 3600))}:`
                + `${pad(Math.floor((totalSeconds % 3600) / 60))}:`
                + `${pad(totalSeconds % 60)}`;
        };
        tick();
        _dailyTimer = setInterval(tick, 1000);
    }

    // The payload on screen belongs to the previous Cairo day (or
    // predates a claim we just made): hide the claim button — never
    // act on stale eligibility; the backend stays the only
    // authority — and say the card is refreshing.  The fresh render
    // replaces this state entirely.
    function _markDailyStale(body) {
        const button = body.querySelector('[data-testid="market-claim"]');
        if (button) {
            button.disabled = true;
            button.style.display = 'none';
        }
        if (!body.querySelector('[data-testid="market-daily-updating"]')) {
            const note = _el('p', 'market-note market-daily-updating',
                'جارٍ تحديث حالة تسجيل الدخول…');
            note.setAttribute('data-testid', 'market-daily-updating');
            const card = body.querySelector('.market-daily');
            (card || body).appendChild(note);
        }
    }

    // Single-flight overview refresh with exponential backoff.  A
    // failed midnight refresh must never strand the card on
    // yesterday's state: retry (1s→2s→4s→8s→16s→30s, then every
    // 30s) while the card stays mounted, and never overlap
    // requests — callers join the running fetch (then refetch once,
    // so a payload captured before the caller's own claim POST is
    // never rendered), and a pending retry timer blocks new cycles.
    // A render that lands meanwhile (render sequence change)
    // supersedes this cycle instead of being overwritten by it.
    async function _refreshDailyWithRetry(body, attempt) {
        if (_dailyRetryTimer) return;
        if (_dailyRefreshPromise) {
            try { await _dailyRefreshPromise; } catch (e) { /* the running cycle owns the outcome */ }
            if (!document.contains(body)) return;
            if (_dailyRetryTimer) return;
            return _refreshDailyWithRetry(body, attempt);
        }
        if (!document.contains(body)) return;
        const seq = _dailyRenderSeq;
        _dailyRefreshPromise = (async () => {
            try {
                return await _get(OVERVIEW_URL);
            } catch (e) {
                return null;
            }
        })();
        let fresh = null;
        try {
            fresh = await _dailyRefreshPromise;
        } catch (e) {
            fresh = null;
        }
        _dailyRefreshPromise = null;
        if (!document.contains(body) || seq !== _dailyRenderSeq) return;
        if (fresh && fresh.ok === true) {
            _fillDaily(body, fresh);
            if (_balanceBody) _fillBalances(_balanceBody, fresh);
            return;
        }
        const delay = DAILY_RETRY_DELAYS_MS[
            Math.min(attempt, DAILY_RETRY_DELAYS_MS.length - 1)];
        _dailyRetryTimer = setTimeout(() => {
            _dailyRetryTimer = null;
            _refreshDailyWithRetry(body, attempt + 1);
        }, delay);
    }

    /* ── Daily login card (Rewards page + Account page) ───────── */

    function _fillDaily(body, overview) {
        _clearDailyTimer();
        _dailyRenderSeq++;
        body.textContent = '';
        const daily = overview.daily || {};
        const enabled = overview.enabled !== false;
        const schedule = (daily.schedule && daily.schedule.length === 7)
            ? daily.schedule : FALLBACK_SCHEDULE;

        const card = _el('div', 'market-daily');
        card.setAttribute('data-testid', 'market-daily');

        const head = _el('div', 'market-daily-head');
        const headText = _el('div', 'market-daily-head-text');
        headText.appendChild(_el('h3', null, '📅 تسجيل الدخول اليومي'));
        headText.appendChild(_el('p', 'market-daily-subtitle',
            'سجل حضورك يومياً واحصل على مكافآت متزايدة'));
        head.appendChild(headText);
        const logo = document.createElement('img');
        logo.className = 'market-daily-logo';
        logo.src = COIN_IMG;
        logo.alt = 'MARKET';
        logo.setAttribute('data-testid', 'market-daily-logo');
        head.appendChild(logo);
        card.appendChild(head);

        const todayIdx = daily.today_streak_day
            ? Math.min(Math.max(daily.today_streak_day, 1), 7)
            : Math.min(Math.max(
                (daily.claimed_today
                    ? daily.current_streak
                    : daily.next_streak_day) || 1, 1), 7);
        const doneUpTo = Math.min(Math.max(daily.current_streak || 0, 0), 7);

        // RTL page: day 1 renders rightmost, day 7+ leftmost.
        const daysRow = _el('div', 'streak-dots market-daily-days');
        daysRow.setAttribute('data-testid', 'market-streak-dots');
        for (let day = 1; day <= 7; day++) {
            const isToday = day === todayIdx;
            const isDone = daily.claimed_today
                ? day <= doneUpTo
                : day < todayIdx;
            let cls = 'market-day';
            if (isDone) cls += ' is-done';
            if (isToday) cls += ' is-today';
            if (!isDone && !isToday) cls += ' is-future';
            const cell = _el('div', cls);
            cell.setAttribute('data-day', String(day));
            cell.setAttribute('data-testid', `market-day-${day}`);
            cell.appendChild(_el('span', 'market-day-label',
                day === 7 ? 'اليوم 7+' : `اليوم ${day}`));
            const coin = _el('span', 'market-day-coin');
            const img = document.createElement('img');
            img.src = COIN_IMG;
            img.alt = '';
            img.setAttribute('aria-hidden', 'true');
            coin.appendChild(img);
            if (isToday && daily.claimed_today) {
                coin.appendChild(_el('span', 'market-day-check', '✓'));
            }
            cell.appendChild(coin);
            cell.appendChild(_el('span', 'market-day-amount',
                String(schedule[day - 1])));
            daysRow.appendChild(cell);
        }
        card.appendChild(daysRow);

        const countdown = _el('div', 'market-daily-countdown');
        countdown.setAttribute('data-testid', 'market-daily-countdown');
        countdown.appendChild(_el('span', 'market-daily-countdown-label',
            'التسجيل التالي بعد'));
        const countdownValue = _el('strong',
            'market-daily-countdown-value', '--:--:--');
        countdownValue.setAttribute('data-testid',
            'market-daily-countdown-value');
        countdown.appendChild(countdownValue);
        card.appendChild(countdown);

        if (!enabled) {
            card.appendChild(_el('p', 'market-note market-daily-state',
                'نظام MARKET غير مفعّل حالياً — ستتاح مكافأة تسجيل '
                + 'الدخول اليومي هنا عند تفعيله.'));
        } else if (daily.claimed_today) {
            card.appendChild(_el('p',
                'market-daily-state market-daily-claimed',
                `✅ تم تسجيل حضور اليوم (${_fmt(daily.today_reward)})`
                + ' — عد غداً لمواصلة السلسلة'));
        } else {
            card.appendChild(_el('p', 'market-daily-state',
                `اليوم ${todayIdx} من السلسلة — المكافأة ${_fmt(daily.next_reward)}`));
            const button = _el('button', 'market-btn market-daily-claim',
                'استلم المكافأة اليومية');
            button.type = 'button';
            button.setAttribute('data-testid', 'market-claim');
            button.addEventListener('click', async () => {
                button.disabled = true;
                _haptic();
                const result = await _post(CLAIM_URL, {});
                if (result && result.ok === true) {
                    // Refetch through the single-flight path: the
                    // button stays hidden until fresh state lands,
                    // and a failed refetch retries with backoff
                    // instead of stranding the card on stale data.
                    _markDailyStale(body);
                    _refreshDailyWithRetry(body, 0);
                } else {
                    button.disabled = false;
                    card.appendChild(_el('p', 'market-note',
                        (result && result.message) || 'تعذر الاستلام حالياً.'));
                }
            });
            card.appendChild(button);
        }

        card.appendChild(_el('p', 'market-daily-note',
            'ℹ️ تفويت يوم كامل يعيد السلسلة إلى اليوم الأول. يُحسب '
            + 'اليوم بتوقيت القاهرة (Africa/Cairo) ويتجدد عند منتصف الليل.'));

        body.appendChild(card);
        _startDailyCountdown(countdownValue, body, daily);
    }

    /**
     * Mount the daily card into an existing page (Account page,
     * below the balance card).  Presentation only: every value and
     * the one-claim-per-Cairo-day rule stay owned by the backend.
     */
    async function mountDaily(slot) {
        if (!slot) return;
        slot.textContent = '';
        slot.appendChild(_el('p', 'market-note',
            'جارٍ تحميل تسجيل الدخول اليومي…'));
        const overview = await _get(OVERVIEW_URL);
        if (!overview || overview.ok !== true) {
            slot.textContent = '';
            slot.appendChild(_loadError());
            return;
        }
        _fillDaily(slot, overview);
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
        renderAirdrop,
        mountDaily
    };
})();

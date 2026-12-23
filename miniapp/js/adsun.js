/**
 * Adsun rewarded-ad card («شاهد إعلان واربح»)
 * --------------------------------------------
 * A STANDALONE card inside the Tasks section — mounted into the
 * server-rendered slot that tasks.js exposes.  It changes nothing
 * about the normal task list, statuses or flows.
 *
 * Each click asks the server which ad path is on:
 * - in-app: the official Adsun SDK runs ONLY inside a sandboxed iframe
 *   served by our backend, never in this page.  The frame gets the
 *   launch data WITHOUT its `hash`, so it cannot authenticate to us.
 * - bot delivery (in-app off): the server fetches the ad and the bot
 *   sends it to the private chat.
 *
 * Boundaries:
 * - identity comes only from the verified Telegram initData header
 *   (TelegramApp.getInitData) — this file never collects, derives or
 *   sends a Telegram user id, and the POST body is empty
 * - the only Adsun setting that reaches the browser is the in-app block
 *   id (public by design): no token, secret or amount
 * - a click or a frame message never credits money: Adsun's server
 *   calls the backend Reward URL, and this card shows success only
 *   after the SERVER reports the new reward
 * - the admin can switch ads or rewards off (the server enforces it):
 *   with ads off the card is hidden; with rewards off it promises and
 *   waits for no reward
 * - this card is the REWARDED path only.  The entry interstitial is
 *   entry-ad.js, with its own setting; it reuses only the frame
 *   helpers exported below (`host`)
 */
const Adsun = (() => {
    const REQUEST_URL = '/api/adsun/request';
    const STATE_URL = '/api/adsun/miniapp';
    const FRAME_URL = '/api/adsun/frame';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';
    const CHANNEL = 'tc-adsun';

    const LOAD_TIMEOUT_MS = 20000;   // frame + SDK script
    const START_TIMEOUT_MS = 45000;  // ad requested → on screen
    const AD_TIMEOUT_MS = 300000;    // safety net for a stuck ad
    const VERIFY_INTERVAL_MS = 2000;
    const VERIFY_ATTEMPTS = 15;      // about 30 s for Adsun's server call

    // Local fallbacks keyed by the backend's stable error codes, plus
    // the in-app ad states.
    const MESSAGES = {
        loading: 'جارٍ التحميل…',
        sent: 'تم إرسال الإعلان — افتح محادثة البوت لمشاهدته',
        no_ad: 'الإعلان غير متاح حالياً',
        cooldown: 'انتظر قليلاً قبل طلب إعلان جديد',
        send_failed: 'تعذر إرسال الإعلان — تأكد أنك فتحت محادثة البوت أولاً',
        service: 'خطأ في الخدمة، حاول لاحقاً',
        ad_loading: 'جارٍ تحميل الإعلان…',
        play_failed: 'تعذر تشغيل الإعلان، حاول مرة أخرى',
        skipped: 'لم تكتمل مشاهدة الإعلان — لا توجد مكافأة',
        not_suitable: 'لم تُحتسب هذه المشاهدة — لا توجد مكافأة',
        session_expired: 'انتهت صلاحية الجلسة — أغلق التطبيق وافتحه من جديد',
        verifying: 'اكتملت المشاهدة — جارٍ التحقق من المكافأة…',
        confirmed: 'تم تأكيد المكافأة وتحديث رصيدك',
        pending: 'اكتملت المشاهدة — لم يصل تأكيد المكافأة بعد، وتُضاف إلى رصيدك عند تأكيدها فقط',
        daily_cap: 'بلغت الحد اليومي لمكافآت الإعلانات، حاول لاحقاً',
        ads_off: 'الإعلانات متوقفة حالياً',
        no_reward: 'انتهى الإعلان — المكافآت متوقفة حالياً'
    };

    // Card title and description per offer.  Until the server answers,
    // no reward is promised.
    const CARD_TEXT = {
        unknown: ['شاهد إعلان', 'شاهد الإعلان حتى النهاية.'],
        paid: ['شاهد إعلان واربح',
            'شاهد الإعلان حتى النهاية واحصل على مكافأتك بعد التحقق من إتمام المشاهدة.'],
        unpaid: ['شاهد إعلان', 'المكافآت متوقفة حالياً — المشاهدة لا تضيف رصيداً.']
    };

    // How the frame says an ad ended → the state the card shows
    // (anything else: the ad could not be played).
    const OUTCOMES = new Map([
        ['no_ad', 'no_ad'],
        ['too_soon', 'cooldown'],
        ['skipped', 'skipped'],
        ['not_suitable', 'not_suitable'],
        ['session_expired', 'session_expired']
    ]);

    let busy = false;
    let status = null;   // last {text, kind}: survives page re-renders
    let ad = null;       // the in-app ad being shown or verified
    let lastLinkAt = 0;
    // The admin's switches as last reported (display only); `rewards`
    // stays null until the server has said.
    let switches = { ads: true, rewards: null };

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

    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    function _paintStatus(node) {
        if (!node) {
            return;
        }
        if (!status) {
            node.hidden = true;
            return;
        }
        node.textContent = status.text;
        node.className = 'tasks-notice tasks-notice-' + status.kind;
        node.hidden = false;
    }

    function _showStatus(text, kind) {
        status = text ? { text, kind } : null;
        _paintStatus(document.querySelector('[data-testid="adsun-status"]'));
    }

    function _setBusy(value) {
        busy = value;
        const button = document.querySelector('[data-testid="adsun-watch"]');
        if (button) {
            button.disabled = value;
        }
    }

    /** Map the server's stable error code onto the explicit states. */
    function _messageFor(data) {
        if (data && data.message) {
            return data.message;
        }
        const code = data && data.error;
        if (code === 'no_ad') {
            return MESSAGES.no_ad;
        }
        if (code === 'cooldown') {
            return MESSAGES.cooldown;
        }
        if (code === 'send_failed') {
            return MESSAGES.send_failed;
        }
        return MESSAGES.service;
    }

    /**
     * Mount the card into the tasks-page slot.  Idempotent: page
     * re-renders must not duplicate the card or its listener.
     */
    function mount(slot) {
        if (!slot || slot.dataset.mounted === '1') {
            return;
        }
        slot.dataset.mounted = '1';
        slot.innerHTML = `
            <article class="task-card adsun-card" data-testid="adsun-card">
                <div class="task-card-top">
                    <span class="task-title" data-testid="adsun-title">${CARD_TEXT.unknown[0]}</span>
                    <span class="task-status" data-testid="adsun-badge">إعلان</span>
                </div>
                <p class="task-description" data-testid="adsun-description">${CARD_TEXT.unknown[1]}</p>
                <div class="task-actions" data-testid="adsun-actions">
                    <button type="button" class="task-action-btn" data-testid="adsun-watch">شاهد إعلان</button>
                    <div class="tasks-notice" data-testid="adsun-status" hidden></div>
                </div>
            </article>
        `;
        const button = slot.querySelector('[data-testid="adsun-watch"]');
        if (button) {
            button.disabled = busy;
            button.addEventListener('click', _request);
        }
        _paintStatus(slot.querySelector('[data-testid="adsun-status"]'));
        _syncCard(slot);
    }

    /** Paint a new card from the last known switches, then refresh. */
    async function _syncCard(slot) {
        const card = slot.querySelector('[data-testid="adsun-card"]');
        const paint = () => {
            if (card) {
                card.hidden = !switches.ads;
            }
            _paintOffer(slot);
        };
        paint();
        await _fetchState();
        paint();
    }

    function _paintOffer(root) {
        let offer = 'unknown';
        if (switches.rewards !== null) {
            offer = switches.rewards ? 'paid' : 'unpaid';
        }
        const [title, description] = CARD_TEXT[offer];
        const titleNode = root.querySelector('[data-testid="adsun-title"]');
        const textNode = root.querySelector('[data-testid="adsun-description"]');
        if (titleNode && textNode) {
            titleNode.textContent = title;
            textNode.textContent = description;
        }
    }

    /** One click, one ad: in-app when the server offers it, else the bot. */
    async function _request() {
        if (busy) {
            return;
        }
        _setBusy(true);
        _haptic();
        _showStatus(MESSAGES.loading, 'info');

        const state = await _fetchState();
        _paintOffer(document);
        if (state.data && state.data.adsEnabled === false) {
            _showStatus(MESSAGES.ads_off, 'info');
            _setBusy(false);
        } else if (state.data && state.data.capReached === true) {
            // Watching now would earn nothing: say so before any ad.
            _showStatus(MESSAGES.daily_cap, 'info');
            _setBusy(false);
        } else if (state.data && state.data.ok === true && state.data.enabled === true) {
            _openAd(state.data);
        } else if ((state.data && state.data.ok === true) || state.httpStatus === 404) {
            await _requestBotAd();
        } else {
            _showStatus(_messageFor(state.data), 'error');
            _setBusy(false);
        }
    }

    /** The server's view of the in-app ad and the recorded rewards. */
    async function _fetchState() {
        try {
            const response = await fetch(STATE_URL, { headers: _headers() });
            const data = await response.json().catch(() => null);
            if (data && data.ok === true) {
                switches = {
                    ads: data.adsEnabled !== false,
                    rewards: data.rewardsEnabled !== false
                };
            }
            return { httpStatus: response.status, data };
        } catch (error) {
            return { httpStatus: 0, data: null };
        }
    }

    /** Ask the SERVER for one bot ad (the server calls Adsun + the bot). */
    async function _requestBotAd() {
        let data = null;
        try {
            const response = await fetch(REQUEST_URL, {
                method: 'POST',
                headers: _headers()
            });
            data = await response.json().catch(() => null);
        } catch (error) {
            data = null;
        }

        _setBusy(false);

        if (data && data.ok === true) {
            _showStatus(data.message || MESSAGES.sent, 'success');
            return;
        }
        _showStatus(_messageFor(data), 'error');
    }

    /** An iframe for the sandboxed SDK document. */
    function _createFrame(testid) {
        const frame = document.createElement('iframe');
        frame.className = 'adsun-frame';
        frame.setAttribute('data-testid', testid);
        // Scripts only: no same-origin, popups, forms or top navigation.
        frame.setAttribute('sandbox', 'allow-scripts');
        frame.setAttribute('allow', 'autoplay');
        frame.setAttribute('referrerpolicy', 'no-referrer');
        frame.setAttribute('title', 'إعلان');
        frame.setAttribute('src', FRAME_URL);
        return frame;
    }

    /** Full-screen ad frame; the SDK runs inside it, sandboxed. */
    function _openAd(state) {
        const overlay = document.createElement('div');
        overlay.className = 'adsun-overlay';
        overlay.setAttribute('data-testid', 'adsun-overlay');
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', 'إعلان');

        const frame = _createFrame('adsun-frame');

        const cover = document.createElement('div');
        cover.className = 'adsun-cover';
        cover.setAttribute('data-testid', 'adsun-cover');
        cover.textContent = MESSAGES.ad_loading;

        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'task-action-btn adsun-cancel';
        cancel.setAttribute('data-testid', 'adsun-cancel');
        cancel.textContent = 'إلغاء';

        overlay.appendChild(frame);
        overlay.appendChild(cover);
        overlay.appendChild(cancel);

        const current = {
            id: Date.now().toString(36) + Math.random().toString(36).slice(2),
            blockId: String(state.blockId),
            baseline: Number(state.rewardCount) || 0,
            paid: state.rewardsEnabled !== false,
            overlay,
            frame,
            cover,
            cancel,
            started: false,
            open: true,
            verification: null,
            verified: false,
            timer: null
        };
        ad = current;
        cancel.addEventListener('click', () => _closeAd(current, 'cancelled'));
        // The frame document loads once.  Another load means it was
        // navigated away (the page's CSP blanks it), taking the SDK's
        // own controls with it: give the user a way out again.
        let loads = 0;
        frame.addEventListener('load', () => {
            loads += 1;
            if (loads > 1) {
                cancel.hidden = false;
            }
        });
        _arm(current, LOAD_TIMEOUT_MS);
        document.body.appendChild(overlay);
        _showStatus(MESSAGES.ad_loading, 'info');
    }

    function _arm(current, milliseconds) {
        clearTimeout(current.timer);
        current.timer = setTimeout(() => _closeAd(current, 'error'), milliseconds);
    }

    /** Frame → page: only the live ad frame is heard; it drives UI only. */
    function _onMessage(event) {
        const current = ad;
        if (!current || !current.open || event.origin !== 'null'
                || event.source !== current.frame.contentWindow) {
            return;
        }
        const data = event.data;
        if (!data || data.channel !== CHANNEL) {
            return;
        }
        if (data.type === 'frame_ready') {
            _startAd(current);
            return;
        }
        if (data.session !== current.id) {
            return;
        }
        if (data.type === 'showing') {         // SDK loaded, ad requested
            current.cover.hidden = true;
            _arm(current, START_TIMEOUT_MS);
        } else if (data.type === 'started') {  // on screen: SDK controls it
            current.cover.hidden = true;
            current.cancel.hidden = true;
            _arm(current, AD_TIMEOUT_MS);
        } else if (data.type === 'reward') {
            if (current.paid) {
                _verify(current);
            }
        } else if (data.type === 'open_link') {
            _openLink(data.url);
        } else if (data.type === 'result') {
            _closeAd(current, data.outcome);
        }
    }

    /** Launch data minus `hash`: the frame cannot authenticate to our API. */
    function _withoutHash(initData) {
        return String(initData || '').split('&').filter((pair) => {
            let key = pair.split('=')[0];
            try {
                key = decodeURIComponent(key);
            } catch (error) {
                return false;
            }
            return key.toLowerCase() !== 'hash';
        }).join('&');
    }

    function _inset(value) {
        return value ? {
            top: value.top || 0,
            bottom: value.bottom || 0,
            left: value.left || 0,
            right: value.right || 0
        } : undefined;
    }

    function _startAd(current) {
        if (current.started) {
            return;
        }
        current.started = true;
        _sendStart(current.frame, current.id, current.blockId);
    }

    /** Tell a ready frame which block to show. */
    function _sendStart(frame, session, blockId) {
        const webApp = window.Telegram?.WebApp || {};
        // '*' because the sandboxed frame has an opaque origin; the data
        // goes only to the window we created, and never includes `hash`.
        frame.contentWindow.postMessage({
            channel: CHANNEL,
            type: 'start',
            session,
            blockId,
            initData: _withoutHash(_initData()),
            platform: webApp.platform,
            version: webApp.version,
            colorScheme: webApp.colorScheme,
            themeParams: { ...webApp.themeParams },
            safeAreaInset: _inset(webApp.safeAreaInset),
            contentSafeAreaInset: _inset(webApp.contentSafeAreaInset)
        }, '*');
    }

    /** Ad clicks leave the sandbox only through Telegram, https only. */
    function _openLink(value) {
        let url;
        try {
            url = new URL(String(value));
        } catch (error) {
            return;
        }
        const now = Date.now();
        if (url.protocol !== 'https:' || now - lastLinkAt < 1000
                || (navigator.userActivation && !navigator.userActivation.isActive)) {
            return;
        }
        lastLinkAt = now;
        const webApp = window.Telegram?.WebApp;
        if (url.hostname === 't.me' && webApp?.openTelegramLink) {
            webApp.openTelegramLink(url.href);
        } else if (webApp?.openLink) {
            webApp.openLink(url.href);
        } else {
            window.open(url.href, '_blank', 'noopener');
        }
    }

    /** Remove the ad frame and settle the card exactly once. */
    function _closeAd(current, outcome) {
        if (!current.open) {
            return;
        }
        current.open = false;
        clearTimeout(current.timer);
        current.overlay.remove();
        if (outcome === 'done') {
            if (current.paid) {
                _verify(current);
            } else {
                _showStatus(MESSAGES.no_reward, 'info');
            }
        } else if (!current.verification) {
            if (outcome === 'cancelled') {
                _showStatus(null);
            } else {
                _showStatus(MESSAGES[OUTCOMES.get(outcome) || 'play_failed'], 'error');
            }
        }
        _release(current);
    }

    /** Start (once) the server-side confirmation of a completed view. */
    function _verify(current) {
        if (current.verification) {
            return;
        }
        current.verification = _confirmWithServer(current).finally(() => {
            current.verified = true;
            _release(current);
        });
    }

    /** The button reopens once the frame is gone and the check is over. */
    function _release(current) {
        if (ad === current && !current.open
                && (!current.verification || current.verified)) {
            ad = null;
            _setBusy(false);
        }
    }

    /** Only the SERVER confirms a reward: wait for its new record. */
    async function _confirmWithServer(current) {
        _showStatus(MESSAGES.verifying, 'info');
        for (let attempt = 0; attempt < VERIFY_ATTEMPTS; attempt += 1) {
            await new Promise((resolve) => setTimeout(resolve, VERIFY_INTERVAL_MS));
            const { data } = await _fetchState();
            if (data && data.ok === true
                    && Number(data.rewardCount) > current.baseline) {
                const balance = data.balance
                    ? ` — رصيدك الآن ${data.balance} USDT`
                    : '';
                _showStatus(MESSAGES.confirmed + balance, 'success');
                return;
            }
            if (data && data.rewardsEnabled === false) {
                _showStatus(MESSAGES.no_reward, 'info');
                return;
            }
        }
        _showStatus(MESSAGES.pending, 'info');
    }

    window.addEventListener('message', _onMessage);

    // The frame protocol, shared with the entry interstitial.
    const host = {
        createFrame: _createFrame,
        sendStart: _sendStart,
        openLink: _openLink
    };

    return { mount, host };
})();

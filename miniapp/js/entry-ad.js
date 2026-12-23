/**
 * Entry interstitial («إعلان الدخول»)
 * -----------------------------------
 * One Adsun Interstitial when the Mini App opens, before the app and its
 * tasks can be used.  Independent of the rewarded ad card (adsun.js):
 * its own server setting (ADSUN_INTERSTITIAL_BLOCK_ID), endpoint and
 * state.  It never credits, checks or promises money.
 *
 * The app stays inert until the SDK's ad cycle ends: the sandboxed frame
 * reports `result` once `show()` settles (watched, closed, no ad or
 * error).  Silence ends it too, so the user is never stuck: no server
 * answer within 5 s, no ad on screen within 15 s of opening, or an ad
 * still there 2 minutes after it appeared.
 */
const EntryAd = (() => {
    const STATE_URL = '/api/adsun/interstitial';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';
    const CHANNEL = 'tc-adsun';
    const BLOCK_ID = /^int-[0-9]+$/;

    const CONFIG_TIMEOUT_MS = 5000;   // the server's answer
    const SHOW_TIMEOUT_MS = 15000;    // opening → ad on screen
    const AD_TIMEOUT_MS = 120000;     // safety net once on screen

    let opened = false;   // one entry ad per app entry
    let gate = null;      // live while the app is blocked

    function start() {
        if (opened) {
            return;
        }
        opened = true;
        try {
            _block();
            _load(gate);
        } catch (error) {
            _release(gate);
        }
    }

    /** Cover the app with a loading screen and make it inert. */
    function _block() {
        const overlay = document.createElement('div');
        overlay.className = 'entry-ad';
        overlay.setAttribute('data-testid', 'entry-ad');
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', 'إعلان');
        overlay.innerHTML = `
            <div class="entry-ad-loading" data-testid="entry-ad-loading" role="status">
                <span class="entry-ad-spinner" aria-hidden="true"></span>
                <span data-testid="entry-ad-text">جارٍ التحميل…</span>
            </div>
        `;
        const current = {
            id: Date.now().toString(36) + Math.random().toString(36).slice(2),
            overlay,
            behind: Array.from(document.body.children).filter((el) => !el.inert),
            loading: overlay.querySelector('[data-testid="entry-ad-loading"]'),
            text: overlay.querySelector('[data-testid="entry-ad-text"]'),
            frame: null,
            blockId: null,
            sent: false,
            configTimer: null,
            timer: null
        };
        gate = current;
        current.behind.forEach((el) => { el.inert = true; });
        document.body.appendChild(overlay);
        current.configTimer = setTimeout(() => _release(current), CONFIG_TIMEOUT_MS);
        current.timer = setTimeout(() => _release(current), SHOW_TIMEOUT_MS);
    }

    /** Ask the SERVER whether there is an entry ad, then show it. */
    async function _load(current) {
        try {
            const initData = (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData)
                ? TelegramApp.getInitData()
                : '';
            const response = await fetch(STATE_URL, {
                headers: { [INIT_DATA_HEADER]: initData }
            });
            const data = await response.json();
            if (gate !== current) {
                return;   // already given up
            }
            clearTimeout(current.configTimer);
            if (data.ok !== true || data.enabled !== true
                    || !BLOCK_ID.test(data.blockId)) {
                _release(current);
                return;
            }
            _openFrame(current, data.blockId);
        } catch (error) {
            _release(current);
        }
    }

    function _openFrame(current, blockId) {
        const frame = Adsun.host.createFrame('entry-ad-frame');
        current.frame = frame;
        current.blockId = blockId;
        current.text.textContent = 'جارٍ تحميل الإعلان…';
        // A second load means the frame was navigated away (the CSP
        // blanks it): the ad is gone.
        let loads = 0;
        frame.addEventListener('load', () => {
            loads += 1;
            if (loads > 1) {
                _release(current);
            }
        });
        current.overlay.appendChild(frame);
    }

    /** Frame → page: only the live entry frame is heard. */
    function _onMessage(event) {
        const current = gate;
        if (!current || !current.frame || event.origin !== 'null'
                || event.source !== current.frame.contentWindow) {
            return;
        }
        const data = event.data;
        if (!data || data.channel !== CHANNEL) {
            return;
        }
        if (data.type === 'frame_ready') {
            if (!current.sent) {
                current.sent = true;
                Adsun.host.sendStart(current.frame, current.id, current.blockId);
            }
        } else if (data.session !== current.id) {
            return;
        } else if (data.type === 'showing') {   // SDK loaded, ad requested
            // Let the SDK's own screen through; keep the spinner on top.
            current.loading.className = 'entry-ad-loading is-clear';
        } else if (data.type === 'started') {   // on screen
            current.loading.hidden = true;
            clearTimeout(current.timer);
            current.timer = setTimeout(() => _release(current), AD_TIMEOUT_MS);
        } else if (data.type === 'open_link') {
            Adsun.host.openLink(data.url);
        } else if (data.type === 'result') {    // show() settled
            _release(current);
        }
        // 'reward' is never acted on: an interstitial never pays.
    }

    /** Give the app back, exactly once. */
    function _release(current) {
        if (!current || gate !== current) {
            return;
        }
        gate = null;
        clearTimeout(current.configTimer);
        clearTimeout(current.timer);
        current.overlay.remove();
        current.behind.forEach((el) => { el.inert = false; });
    }

    window.addEventListener('message', _onMessage);

    return { start };
})();

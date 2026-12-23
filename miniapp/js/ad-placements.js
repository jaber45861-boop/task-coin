/**
 * Ad Placement Manager («مدير مواضع الإعلانات»)
 * ---------------------------------------------
 * Every Adsun Interstitial in the app is run here.  Each placement has
 * its own settings: the server block setting behind its URL (unset =
 * that placement is off, the others are untouched), whether it runs
 * again, and how long it may take.  Nothing is shared between them.
 *
 * `run(name, next)` shows the placement's ad, then calls `next` exactly
 * once: after the ad ended or was closed, failed, or there was none.
 * The ad is never a condition: it never credits, checks, charges or
 * promises money.  While it runs the page is inert and any further
 * `run` is ignored, so repeated taps and repeated callbacks can neither
 * stack ads nor continue twice.
 *
 * The SDK runs only in the sandboxed frame shared with adsun.js
 * (`Adsun.host`), which reports `result` once `show()` settles.  Silence
 * ends the wait too, so the user is never stuck: no server answer within
 * `answerMs`, no ad on screen within `onScreenMs` of the `run`, or an ad
 * still there `stuckMs` after it appeared.
 *
 * The rewarded ad card (adsun.js) is not a placement: its path and
 * settings are its own.
 */
const AdPlacements = (() => {
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';
    const CHANNEL = 'tc-adsun';
    const BLOCK_ID = /^int-[0-9]+$/;

    // `testid` names the screen's elements; `repeats` says whether a
    // later `run` shows another ad or goes straight to `next`.
    const PLACEMENTS = {
        // «إعلان الدخول»: once per app open, before the app is usable.
        miniapp_entry: {
            stateUrl: '/api/adsun/interstitial',
            testid: 'entry-ad',
            repeats: false,
            answerMs: 5000,
            onScreenMs: 15000,
            stuckMs: 120000
        },
        // «السحب»: on every press, before the withdrawal form opens.
        withdrawal_click: {
            stateUrl: '/api/adsun/interstitial/withdrawal_click',
            testid: 'withdrawal-ad',
            repeats: true,
            answerMs: 5000,
            onScreenMs: 10000,
            stuckMs: 120000
        }
    };

    const ran = new Set();   // placements run since the app opened
    let gate = null;         // the one ad being run

    /**
     * Run a placement, then `next`.  Returns false, and never calls
     * `next`, while another ad is running.
     */
    function run(name, next = () => {}) {
        if (gate) {
            return false;
        }
        const placement = Object.prototype.hasOwnProperty.call(PLACEMENTS, name)
            ? PLACEMENTS[name]
            : null;
        if (!placement || (!placement.repeats && ran.has(name))) {
            next();
            return true;
        }
        ran.add(name);
        const current = {
            placement,
            next,
            id: Date.now().toString(36) + Math.random().toString(36).slice(2),
            overlay: null,
            behind: [],
            loading: null,
            text: null,
            frame: null,
            blockId: null,
            sent: false,
            answerTimer: null,
            timer: null
        };
        gate = current;
        try {
            _cover(current);
            _load(current);
        } catch (error) {
            _finish(current);
        }
        return true;
    }

    /** Cover the app with a loading screen and make it inert. */
    function _cover(current) {
        const { testid, answerMs, onScreenMs } = current.placement;
        const overlay = document.createElement('div');
        overlay.className = 'entry-ad';
        overlay.setAttribute('data-testid', testid);
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', 'إعلان');
        overlay.innerHTML = `
            <div class="entry-ad-loading" data-testid="${testid}-loading" role="status">
                <span class="entry-ad-spinner" aria-hidden="true"></span>
                <span data-testid="${testid}-text">جارٍ التحميل…</span>
            </div>
        `;
        current.overlay = overlay;
        current.behind = Array.from(document.body.children).filter((el) => !el.inert);
        current.loading = overlay.querySelector(`[data-testid="${testid}-loading"]`);
        current.text = overlay.querySelector(`[data-testid="${testid}-text"]`);
        current.behind.forEach((el) => { el.inert = true; });
        document.body.appendChild(overlay);
        current.answerTimer = setTimeout(() => _finish(current), answerMs);
        current.timer = setTimeout(() => _finish(current), onScreenMs);
    }

    /** Ask the SERVER whether this placement has an ad, then show it. */
    async function _load(current) {
        try {
            const initData = (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData)
                ? TelegramApp.getInitData()
                : '';
            const response = await fetch(current.placement.stateUrl, {
                headers: { [INIT_DATA_HEADER]: initData }
            });
            const data = await response.json();
            if (gate !== current) {
                return;   // already given up
            }
            clearTimeout(current.answerTimer);
            if (data.ok !== true || data.enabled !== true
                    || !BLOCK_ID.test(data.blockId)) {
                _finish(current);
                return;
            }
            _openFrame(current, data.blockId);
        } catch (error) {
            _finish(current);
        }
    }

    function _openFrame(current, blockId) {
        const frame = Adsun.host.createFrame(`${current.placement.testid}-frame`);
        current.frame = frame;
        current.blockId = blockId;
        current.text.textContent = 'جارٍ تحميل الإعلان…';
        // A second load means the frame was navigated away (the CSP
        // blanks it): the ad is gone.
        let loads = 0;
        frame.addEventListener('load', () => {
            loads += 1;
            if (loads > 1) {
                _finish(current);
            }
        });
        current.overlay.appendChild(frame);
    }

    /** Frame → page: only the running ad's frame is heard. */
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
            current.timer = setTimeout(
                () => _finish(current), current.placement.stuckMs);
        } else if (data.type === 'open_link') {
            Adsun.host.openLink(data.url);
        } else if (data.type === 'result') {    // show() settled
            _finish(current);
        }
        // 'reward' is never acted on: an interstitial never pays.
    }

    /** Uncover the app and continue, exactly once per `run`. */
    function _finish(current) {
        if (gate !== current) {
            return;
        }
        gate = null;
        clearTimeout(current.answerTimer);
        clearTimeout(current.timer);
        if (current.overlay) {
            current.overlay.remove();
        }
        current.behind.forEach((el) => { el.inert = false; });
        current.next();
    }

    window.addEventListener('message', _onMessage);

    return { run };
})();

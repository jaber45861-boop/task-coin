/**
 * Adsun rewarded-ad card («شاهد إعلان واربح»)
 * --------------------------------------------
 * A STANDALONE card inside the Tasks section — mounted into the
 * server-rendered slot that tasks.js exposes.  It changes nothing
 * about the normal task list, statuses or flows.
 *
 * Boundaries:
 * - identity comes only from the verified Telegram initData header
 *   (TelegramApp.getInitData) — this file never collects, derives
 *   or sends a Telegram user id, and the POST body is empty
 * - no Adsun configuration ever reaches the browser: no token, no
 *   block id, no reward secret, no amount, no direct Adsun calls —
 *   the server talks to Adsun and delivers the ad through the bot
 * - states are explicit and stable (the server's Arabic `message`
 *   wins when present): loading / sent / no ad / service error
 * - reward confirmation is NOT this card's business: Adsun's server
 *   calls the backend Reward URL; a click here never credits money
 */
const Adsun = (() => {
    const REQUEST_URL = '/api/adsun/request';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';

    // Local fallbacks keyed by the backend's stable error codes.
    const MESSAGES = {
        loading: 'جارٍ التحميل…',
        sent: 'تم إرسال الإعلان — افتح محادثة البوت لمشاهدته',
        no_ad: 'الإعلان غير متاح حالياً',
        cooldown: 'انتظر قليلاً قبل طلب إعلان جديد',
        send_failed: 'تعذر إرسال الإعلان — تأكد أنك فتحت محادثة البوت أولاً',
        service: 'خطأ في الخدمة، حاول لاحقاً'
    };

    let busy = false;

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

    function _statusNode() {
        return document.querySelector('[data-testid="adsun-status"]');
    }

    function _showStatus(text, kind) {
        const node = _statusNode();
        if (!node) {
            return;
        }
        node.textContent = text;
        node.className = 'tasks-notice ' + (
            kind === 'success' ? 'tasks-notice-success' : 'tasks-notice-error'
        );
        node.hidden = false;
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
                    <span class="task-title" data-testid="adsun-title">شاهد إعلان واربح</span>
                    <span class="task-status" data-testid="adsun-badge">إعلان</span>
                </div>
                <p class="task-description" data-testid="adsun-description">شاهد الإعلان حتى النهاية واحصل على مكافأتك بعد التحقق من إتمام المشاهدة.</p>
                <div class="task-actions" data-testid="adsun-actions">
                    <button type="button" class="task-action-btn" data-testid="adsun-watch">شاهد إعلان</button>
                    <div class="tasks-notice" data-testid="adsun-status" hidden></div>
                </div>
            </article>
        `;
        const button = slot.querySelector('[data-testid="adsun-watch"]');
        if (button) {
            button.addEventListener('click', _request);
        }
    }

    /** Ask the SERVER for one ad (the server calls Adsun + the bot). */
    async function _request() {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();

        const button = document.querySelector('[data-testid="adsun-watch"]');
        if (button) {
            button.disabled = true;
        }
        _showStatus(MESSAGES.loading, 'error');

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

        busy = false;
        if (button) {
            button.disabled = false;
        }

        if (data && data.ok === true) {
            _showStatus(data.message || MESSAGES.sent, 'success');
            return;
        }
        _showStatus(_messageFor(data), 'error');
    }

    return { mount };
})();

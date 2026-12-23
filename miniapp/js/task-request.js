/**
 * Task Request Form (Mini App «إضافة مهمة ➕»)
 * ============================================
 * Overlay dialog opened from the Home «إضافة مهمة» CTA: the user
 * proposes a task, it is sent to admin review, and the dialog shows
 * the request's live status (قيد المراجعة / مرفوضة / تحتاج إلى تعديل /
 * منشورة) plus the user's own request list.
 *
 * Boundaries (mirrors tasks.js / withdrawal.js):
 * - identity comes only from the verified Telegram initData header
 *   (TelegramApp.getInitData); this file never supplies a user id
 * - POST   /api/task-requests            → create a pending request
 * - GET    /api/task-requests            → the caller's own requests
 * - PATCH  /api/task-requests/<id>       → edit + resubmit a request
 *   the admin returned for changes, or edit a task that is already
 *   published (title / description / target only — it goes back to
 *   review and is published again as a new version)
 * - there is NO approve/reject control here: those exist only on the
 *   Telegram admin side, and the server rejects any such attempt
 * - every field is validated server-side; the small client checks
 *   below are only for quick feedback, never for security
 * - server Arabic messages (with stable-code fallbacks) decide every
 *   state; API strings are injected as text — never as markup
 */
const TaskRequestUI = (() => {
    const LIST_URL = '/api/task-requests';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';

    // Arabic fallbacks keyed by the backend's stable error codes.
    const ERROR_MESSAGES = {
        unauthenticated: 'افتح التطبيق من تيليجرام أولاً',
        invalid_request: 'الطلب غير صالح',
        invalid_payload: 'بيانات المهمة غير صالحة',
        request_not_found: 'الطلب غير موجود',
        invalid_status: 'لا يمكن تعديل هذا الطلب في وضعه الحالي',
        server_error: 'حدث خطأ غير متوقع، حاول مرة أخرى',
        network: 'تعذر الاتصال بالخادم، حاول مرة أخرى'
    };

    const STATUS_LABELS = {
        pending: '⏳ قيد المراجعة',
        approved: '✅ منشورة',
        rejected: '❌ مرفوضة',
        changes_requested: '✏️ تحتاج إلى تعديل'
    };

    // Labels/whitelists mirror task_taxonomy (server stays authoritative).
    const PROVIDER_LABELS = {
        telegram: 'Telegram',
        instagram: 'Instagram',
        tiktok: 'TikTok',
        vk: 'VK',
        linkedin: 'LinkedIn',
        reddit: 'Reddit',
        likee: 'Likee',
        youtube: 'YouTube',
        website: '🌐 موقع ويب',
        google_play: 'Google Play',
        app_store: 'App Store',
        crypto: '🪙 منصة كريبتو',
        other: 'أخرى'
    };

    const ACTION_LABELS = {
        join_channel: 'انضمام لقناة',
        follow: 'متابعة',
        like: 'إعجاب',
        comment: 'تعليق',
        visit: 'زيارة',
        open: 'فتح',
        download: 'تحميل',
        watch: 'مشاهدة',
        start: 'بدء',
        submit_proof: 'إرسال إثبات'
    };

    const ACTIONS_BY_PROVIDER = {
        telegram: ['join_channel', 'start', 'visit', 'submit_proof'],
        instagram: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        tiktok: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        vk: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        linkedin: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        reddit: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        likee: ['follow', 'like', 'comment', 'visit', 'submit_proof'],
        youtube: ['watch', 'like', 'comment', 'visit', 'submit_proof'],
        website: ['visit', 'open', 'submit_proof'],
        google_play: ['download', 'open', 'submit_proof'],
        app_store: ['download', 'open', 'submit_proof'],
        crypto: ['visit', 'open', 'submit_proof'],
        other: ['visit', 'open', 'download', 'watch', 'start',
                'follow', 'like', 'comment', 'submit_proof']
    };

    let overlay = null;
    let busy = false;
    let requestsCache = [];
    // When the admin returned a request for changes, or the user edits a
    // published task, the form edits that request (PATCH); null → a
    // fresh proposal (POST).
    let editRequestId = null;
    // Funded at the first approval, so they stay as they are on a
    // published task (the server keeps the stored values regardless).
    const LOCKED_WHEN_PUBLISHED = [
        'taskreq-provider', 'taskreq-action', 'taskreq-reward',
        'taskreq-max-executions', 'taskreq-repeat-policy',
        'taskreq-repeat-hours'
    ];
    let justSubmitted = false;

    /** Verified Telegram initData, using the existing auth infrastructure. */
    function _initData() {
        return (typeof TelegramApp !== 'undefined' && TelegramApp.getInitData)
            ? TelegramApp.getInitData()
            : '';
    }

    function _headers() {
        const headers = {};
        headers[INIT_DATA_HEADER] = _initData();
        headers['Content-Type'] = 'application/json';
        return headers;
    }

    /** Escape untrusted text before it enters innerHTML. */
    function _esc(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    /** Existing project haptic helper pattern (same as navigation.js). */
    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    function _messageFor(data) {
        if (data && typeof data.message === 'string' && data.message) {
            return data.message;
        }
        if (data && typeof data.error === 'string' && ERROR_MESSAGES[data.error]) {
            return ERROR_MESSAGES[data.error];
        }
        return ERROR_MESSAGES.network;
    }

    async function _parse(response) {
        try {
            return await response.json();
        } catch (error) {
            return null;
        }
    }

    function _statusLabel(status) {
        return STATUS_LABELS[status] || status;
    }

    /* ── Overlay shell ──────────────────────────────────────────── */

    function _buildShell() {
        const el = document.createElement('div');
        el.className = 'taskreq-overlay';
        el.setAttribute('data-testid', 'taskreq-overlay');
        return el;
    }

    /**
     * Open the «إضافة مهمة» dialog. The user's own requests load
     * fresh on every open, so a fresh admin decision is never stale.
     */
    async function open() {
        if (overlay) {
            return;
        }
        _haptic();
        overlay = _buildShell();
        document.body.appendChild(overlay);
        justSubmitted = false;
        editRequestId = null;
        _renderLoading();

        try {
            const response = await fetch(LIST_URL, { headers: _headers() });
            const data = await _parse(response);
            if (!response.ok || !data || data.ok !== true) {
                _renderMessage(_messageFor(data));
                return;
            }
            requestsCache = Array.isArray(data.requests) ? data.requests : [];
            const editable = requestsCache.find(
                (r) => r.status === 'changes_requested'
            );
            editRequestId = editable ? editable.request_id : null;
            _renderMain();
        } catch (error) {
            _renderMessage(_messageFor(null));
        }
    }

    function close() {
        if (overlay) {
            overlay.remove();
            overlay = null;
            busy = false;
            editRequestId = null;
            justSubmitted = false;
        }
    }

    /* ── Loading / plain message states ────────────────────────── */

    function _cardStart(title) {
        return `
            <div class="taskreq-card" role="dialog" aria-modal="true"
                 aria-label="إضافة مهمة">
                <div class="taskreq-head">
                    <h3 class="taskreq-title">${_esc(title)}</h3>
                    <button type="button" class="taskreq-close"
                            data-testid="taskreq-close"
                            aria-label="إغلاق">✕</button>
                </div>`;
    }

    function _renderLoading() {
        overlay.innerHTML = `${_cardStart('إضافة مهمة')}
            <div class="taskreq-status" data-testid="taskreq-loading">
                جارٍ التحميل…
            </div>
        </div>`;
        _wireClose();
    }

    function _renderMessage(message) {
        overlay.innerHTML = `${_cardStart('إضافة مهمة')}
            <div class="taskreq-error" data-testid="taskreq-error">
                ${_esc(message)}
            </div>
            <button type="button" class="taskreq-submit"
                    data-testid="taskreq-retry">إعادة المحاولة</button>
        </div>`;
        _wireClose();
        const retry = overlay.querySelector('[data-testid="taskreq-retry"]');
        if (retry) {
            retry.addEventListener('click', () => {
                _haptic();
                // Drop the failed shell first — open() is a no-op
                // while an overlay element already exists.
                if (overlay) {
                    overlay.remove();
                    overlay = null;
                }
                open();
            });
        }
    }

    function _wireClose() {
        const closeBtn = overlay.querySelector(
            '[data-testid="taskreq-close"]'
        );
        if (closeBtn) {
            closeBtn.addEventListener('click', close);
        }
    }

    /* ── Main view: status banner + own list + form ────────────── */

    function _renderMain() {
        const justSubmittedBlock = justSubmitted ? `
            <div class="taskreq-success" data-testid="taskreq-success">
                تم إرسال المهمة للمراجعة من الإدارة.
            </div>
            <div class="taskreq-chip taskreq-chip-pending"
                 data-testid="taskreq-last-status">⏳ قيد المراجعة</div>
        ` : '';

        overlay.innerHTML = `${_cardStart('إضافة مهمة')}
            ${justSubmittedBlock}
            <div class="taskreq-list-wrap" data-testid="taskreq-list-wrap">
                <span class="taskreq-section-label">طلباتي</span>
                <div class="taskreq-list" data-testid="taskreq-list"></div>
            </div>
            <div class="taskreq-editnote" data-testid="taskreq-editnote"
                 hidden></div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-title">عنوان المهمة</label>
                <input class="taskreq-input" id="taskreq-title" type="text"
                       maxlength="200" autocomplete="off"
                       data-testid="taskreq-title" placeholder="مثال: متابعة حسابي على Instagram">
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-description">وصف المهمة</label>
                <textarea class="taskreq-input taskreq-textarea" rows="3"
                          maxlength="1000" id="taskreq-description"
                          data-testid="taskreq-description"
                          placeholder="تعليمات التنفيذ للمستخدم"></textarea>
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-provider">نوع المهمة (المنصة)</label>
                <select class="taskreq-select" id="taskreq-provider"
                        data-testid="taskreq-provider"></select>
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-action">الإجراء</label>
                <select class="taskreq-select" id="taskreq-action"
                        data-testid="taskreq-action"></select>
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-target">رابط/هدف المهمة (اختياري)</label>
                <input class="taskreq-input" id="taskreq-target" type="text"
                       maxlength="500" autocomplete="off"
                       data-testid="taskreq-target" placeholder="https://…">
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-reward">المكافأة (USDT)</label>
                <input class="taskreq-input" id="taskreq-reward" type="text"
                       inputmode="decimal" autocomplete="off"
                       data-testid="taskreq-reward" placeholder="0.5">
            </div>
            <div class="taskreq-field"
                 data-testid="taskreq-max-executions-field">
                <label class="taskreq-label"
                       for="taskreq-max-executions">
                    <span class="taskreq-label-icon" aria-hidden="true"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" x2="20" y1="9" y2="9"/><line x1="4" x2="20" y1="15" y2="15"/><line x1="10" x2="8" y1="3" y2="21"/><line x1="16" x2="14" y1="3" y2="21"/></svg></span>
                    إجمالي عدد التنفيذات
                </label>
                <input class="taskreq-input" id="taskreq-max-executions"
                       type="text" inputmode="numeric" pattern="[0-9]*"
                       autocomplete="off"
                       data-testid="taskreq-max-executions"
                       placeholder="مثال: 10">
                <div class="taskreq-hint"
                     data-testid="taskreq-max-executions-hint">
                    الحد الأقصى لجميع المستخدمين معًا — اتركه فارغًا
                    لعدم محدودية العدد.
                </div>
            </div>
            <div class="taskreq-field">
                <label class="taskreq-label" for="taskreq-repeat-policy">سياسة التكرار</label>
                <select class="taskreq-select" id="taskreq-repeat-policy"
                        data-testid="taskreq-repeat-policy">
                    <option value="one_time">مرة واحدة لكل مستخدم</option>
                    <option value="repeatable">قابلة للتكرار</option>
                </select>
            </div>
            <div class="taskreq-field" data-testid="taskreq-repeat-hours-field"
                 hidden>
                <label class="taskreq-label" for="taskreq-repeat-hours">
                    فاصل التكرار (ساعات)
                </label>
                <select class="taskreq-select" id="taskreq-repeat-hours"
                        data-testid="taskreq-repeat-hours">
                    <option value="1">كل ساعة</option>
                    <option value="3">كل 3 ساعات</option>
                    <option value="6">كل 6 ساعات</option>
                    <option value="12">كل 12 ساعة</option>
                    <option value="24">كل 24 ساعة</option>
                </select>
            </div>
            <div class="taskreq-error" data-testid="taskreq-form-error"
                 hidden></div>
            <button type="button" class="taskreq-submit"
                    data-testid="taskreq-submit">إرسال للمراجعة</button>
            <button type="button" class="taskreq-secondary"
                    data-testid="taskreq-new" hidden>إرسال طلب جديد</button>
        </div>`;
        _wireClose();
        _renderList();
        _fillProviderOptions();
        _wireProviderFilter();
        _wireRepeatToggle();
        _applyEditMode();
        overlay.querySelector('[data-testid="taskreq-submit"]')
            .addEventListener('click', _submit);
        const newBtn = overlay.querySelector('[data-testid="taskreq-new"]');
        if (newBtn) {
            newBtn.addEventListener('click', () => {
                _haptic();
                editRequestId = null;
                _clearForm();
                _applyEditMode();
                _formError('');
            });
        }
    }

    function _renderList() {
        const list = overlay.querySelector('[data-testid="taskreq-list"]');
        if (!list) {
            return;
        }
        if (!requestsCache.length) {
            list.innerHTML = `<span class="taskreq-empty"
                data-testid="taskreq-empty">لا توجد لديك طلبات مهام بعد.</span>`;
            return;
        }
        list.innerHTML = requestsCache.map((r) => {
            // Defense-in-depth: an unknown status is server data
            // just like title/reason, so it is escaped at the
            // injection point too. Known labels pass through _esc
            // unchanged — the rendered text never differs.
            const published = _isPublished(r);
            const label = published && r.status === 'pending'
                ? '⏳ التعديل قيد المراجعة'
                : STATUS_LABELS[r.status] || r.status;
            const chipClass = 'taskreq-chip taskreq-chip-' + _esc(r.status);
            // An approved request carries a reason only when the admin
            // rejected its latest edit and kept the approved version.
            const reasonPrefix = r.status === 'approved' ? 'رُفض التعديل: ' : '';
            const reason = r.reason
                ? `<span class="taskreq-reason"
                         data-testid="taskreq-reason">${_esc(reasonPrefix + r.reason)}</span>`
                : '';
            const edit = published && r.status === 'approved'
                ? `<button type="button" class="taskreq-secondary"
                         data-testid="taskreq-edit-published"
                         data-request-id="${_esc(r.request_id)}">تعديل المهمة</button>`
                : '';
            return `<div class="taskreq-item"
                     data-testid="taskreq-item" data-status="${_esc(r.status)}">
                <span class="taskreq-item-title">${_esc(r.title)}</span>
                <span class="${chipClass}">${_esc(label)}</span>
                ${reason}
                ${edit}
            </div>`;
        }).join('');
        list.querySelectorAll('[data-testid="taskreq-edit-published"]')
            .forEach((button) => {
                button.addEventListener('click', () => {
                    _haptic();
                    editRequestId = Number(button.dataset.requestId);
                    _formError('');
                    _applyEditMode();
                    const note = overlay.querySelector(
                        '[data-testid="taskreq-editnote"]'
                    );
                    if (note && note.scrollIntoView) {
                        note.scrollIntoView({ block: 'start' });
                    }
                });
            });
    }

    /** The request already has a live task behind it. */
    function _isPublished(request) {
        return request.task_id !== null && request.task_id !== undefined;
    }

    function _editableRequest() {
        return requestsCache.find(
            (r) => r.request_id === editRequestId
        ) || null;
    }

    function _fillProviderOptions() {
        const select = overlay.querySelector(
            '[data-testid="taskreq-provider"]'
        );
        if (!select) {
            return;
        }
        select.innerHTML = Object.keys(PROVIDER_LABELS).map((key) =>
            `<option value="${_esc(key)}">${_esc(PROVIDER_LABELS[key])}</option>`
        ).join('');
        _fillActionOptions();
    }

    function _fillActionOptions() {
        const provider = overlay.querySelector(
            '[data-testid="taskreq-provider"]'
        ).value;
        const actions = ACTIONS_BY_PROVIDER[provider] || [];
        const select = overlay.querySelector(
            '[data-testid="taskreq-action"]'
        );
        select.innerHTML = actions.map((key) =>
            `<option value="${_esc(key)}">${_esc(ACTION_LABELS[key] || key)}</option>`
        ).join('');
    }

    function _wireProviderFilter() {
        overlay.querySelector('[data-testid="taskreq-provider"]')
            .addEventListener('change', () => {
                _fillActionOptions();
            });
    }

    /** The repeat interval applies to repeatable tasks only. */
    function _wireRepeatToggle() {
        const select = overlay.querySelector(
            '[data-testid="taskreq-repeat-policy"]'
        );
        if (select) {
            select.addEventListener('change', _syncRepeatHours);
        }
        _syncRepeatHours();
    }

    function _syncRepeatHours() {
        const select = overlay.querySelector(
            '[data-testid="taskreq-repeat-policy"]'
        );
        const field = overlay.querySelector(
            '[data-testid="taskreq-repeat-hours-field"]'
        );
        if (select && field) {
            field.hidden = select.value !== 'repeatable';
        }
    }

    function _setField(testid, value) {
        const node = overlay.querySelector(`[data-testid="${testid}"]`);
        if (node) {
            node.value = value === null || value === undefined ? '' : value;
        }
    }

    function _clearForm() {
        _setField('taskreq-title', '');
        _setField('taskreq-description', '');
        _setField('taskreq-target', '');
        _setField('taskreq-reward', '');
        _setField('taskreq-max-executions', '');
        const provider = overlay.querySelector(
            '[data-testid="taskreq-provider"]'
        );
        if (provider && provider.options.length) {
            provider.selectedIndex = 0;
        }
        _fillActionOptions();
    }

    /** Prefill the form when the admin returned a request for changes. */
    function _applyEditMode() {
        const note = overlay.querySelector(
            '[data-testid="taskreq-editnote"]'
        );
        const newBtn = overlay.querySelector('[data-testid="taskreq-new"]');
        const request = _editableRequest();
        const published = Boolean(request) && _isPublished(request);
        LOCKED_WHEN_PUBLISHED.forEach((testid) => {
            const node = overlay.querySelector(`[data-testid="${testid}"]`);
            if (node) {
                node.disabled = published;
            }
        });
        if (!request) {
            if (note) {
                note.hidden = true;
            }
            if (newBtn) {
                newBtn.hidden = true;
            }
            return;
        }
        _setField('taskreq-title', request.title);
        _setField('taskreq-description', request.description);
        _setField('taskreq-target', request.target_ref);
        _setField('taskreq-reward', request.reward_units !== null &&
            request.reward_units !== undefined && typeof WalletData !== 'undefined'
            ? WalletData.formatUsdt(request.reward_units)
            : String(request.reward));
        _setField('taskreq-max-executions',
            request.max_executions === null
                || request.max_executions === undefined
                || request.max_executions === ''
                ? '' : String(request.max_executions));
        const provider = overlay.querySelector(
            '[data-testid="taskreq-provider"]'
        );
        if (provider) {
            provider.value = request.provider;
        }
        _fillActionOptions();
        const action = overlay.querySelector(
            '[data-testid="taskreq-action"]'
        );
        if (action) {
            action.value = request.action;
        }
        // Without these the form would resubmit the defaults and
        // silently drop the stored repeat plan.
        _setField('taskreq-repeat-policy', request.repeat_policy || 'one_time');
        if (request.repeat_hours) {
            _setField('taskreq-repeat-hours', String(request.repeat_hours));
        }
        _syncRepeatHours();
        if (note) {
            const reason = request.reason
                ? ` ملاحظة الإدارة: ${request.reason}`
                : '';
            note.textContent = (published
                ? 'مهمة منشورة: يمكنك تعديل العنوان والوصف والرابط. عند الإرسال تتوقف المهمة عن استقبال منفذين جدد حتى تعتمد الإدارة النسخة الجديدة وتنشرها، دون أي خصم جديد.'
                : 'هذا الطلب يحتاج إلى تعديل — عدّل البيانات ثم أعد الإرسال للمراجعة.') + reason;
            note.hidden = false;
        }
        if (newBtn) {
            newBtn.hidden = false;
        }
    }

    function _formError(message) {
        const box = overlay.querySelector(
            '[data-testid="taskreq-form-error"]'
        );
        if (!box) {
            return;
        }
        box.textContent = message || '';
        box.hidden = !message;
    }

    function _field(testid) {
        const node = overlay.querySelector(`[data-testid="${testid}"]`);
        return node ? node.value : '';
    }

    /**
     * Create (POST) or resubmit (PATCH) the proposal. The payload is
     * the full field set; the server validates everything again and
     * derives identity from initData only.
     */
    async function _submit() {
        if (busy) {
            return;
        }
        const payload = {
            title: _field('taskreq-title').trim(),
            description: _field('taskreq-description').trim(),
            provider: _field('taskreq-provider'),
            action: _field('taskreq-action'),
            target_ref: _field('taskreq-target').trim(),
            reward: _field('taskreq-reward').trim(),
            repeat_policy: _field('taskreq-repeat-policy')
        };

        // Quick feedback only — the server is authoritative.
        if (!payload.title || !payload.description || !payload.reward) {
            _formError('أدخل عنوان المهمة ووصفها والمكافأة');
            return;
        }
        // Optional execution plan: an EMPTY field is omitted (server
        // stores None = unlimited, the legacy contract); otherwise it
        // must be a positive integer within the server's ceiling —
        // the server re-validates every value authoritatively.
        const maxExecRaw = _field('taskreq-max-executions').trim();
        if (maxExecRaw !== '') {
            if (!/^[1-9][0-9]{0,6}$/.test(maxExecRaw)
                    || Number(maxExecRaw) > 1000000) {
                _formError('إجمالي عدد التنفيذات يجب أن يكون رقمًا صحيحًا موجبًا بين 1 و1000000.');
                return;
            }
            payload.max_executions = Number(maxExecRaw);
        }

        // The interval applies to repeatable tasks only, so it is sent
        // only then — a one_time task must never carry repeat_hours
        // (the server rejects that combination).  Send a strict integer:
        // the <select> options carry fixed numeric values, so coercion
        // here is safe and never accepts an invalid choice.
        if (payload.repeat_policy === 'repeatable') {
            const hours = Number(_field('taskreq-repeat-hours'));
            if (!Number.isInteger(hours) || ![1, 3, 6, 12, 24].includes(hours)) {
                _formError('اختر فاصل تكرار صالحًا.');
                return;
            }
            payload.repeat_hours = hours;
        }

        _haptic();
        busy = true;
        _formError('');
        const submitBtn = overlay.querySelector(
            '[data-testid="taskreq-submit"]'
        );
        submitBtn.disabled = true;
        submitBtn.textContent = 'جارٍ الإرسال…';

        const url = editRequestId
            ? `${LIST_URL}/${editRequestId}`
            : LIST_URL;
        const method = editRequestId ? 'PATCH' : 'POST';

        try {
            const response = await fetch(url, {
                method: method,
                headers: _headers(),
                body: JSON.stringify(payload)
            });
            const data = await _parse(response);
            if (!response.ok || !data || data.ok !== true) {
                busy = false;
                submitBtn.disabled = false;
                submitBtn.textContent = 'إرسال للمراجعة';
                _formError(_messageFor(data));
                return;
            }
            busy = false;
            justSubmitted = true;
            editRequestId = null;
            // Refresh the caller's own list from the server.
            await _reload();
        } catch (error) {
            busy = false;
            submitBtn.disabled = false;
            submitBtn.textContent = 'إرسال للمراجعة';
            _formError(_messageFor(null));
        }
    }

    async function _reload() {
        try {
            const response = await fetch(LIST_URL, { headers: _headers() });
            const data = await _parse(response);
            if (response.ok && data && data.ok === true) {
                requestsCache = Array.isArray(data.requests)
                    ? data.requests : [];
            }
        } catch (error) {
            // Keep the previous list — the submit already succeeded.
        }
        _renderMain();
    }

    return { open, close };
})();

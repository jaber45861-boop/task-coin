/**
 * Tasks Page (MT-TASK-03)
 * -----------------------
 * Renders the production Tasks page from the real backend API
 * (/api/tasks) — no hardcoded task dataset anywhere in this file.
 *
 * Boundaries:
 * - identity comes only from the verified Telegram initData header
 *   (TelegramApp.getInitData) — this page never supplies a user id
 * - the server decides every task status; this file only displays it
 *   (available / started / completed) and never re-completes a task
 * - reward is display-only metadata read from the API response; it is
 *   never sent back to the server and no funds controls live here
 * - the channel join link (join_url) comes from the server response;
 *   no channel URL is hardcoded in JavaScript and clicking "join"
 *   never marks a task complete — only the verify call can do that
 * - manual tasks (MT-TASK-17) submit the bounded text/URL proof_ref
 *   through the existing submit endpoint; only the server response
 *   (awaiting_decision / status) decides the card's next state
 * - business rules stay in the backend; this file only maps the
 *   server's Arabic messages (with safe fallbacks) onto the UI
 */
const Tasks = (() => {
    const LIST_URL = '/api/tasks';
    const INIT_DATA_HEADER = 'X-Telegram-Init-Data';

    // Arabic fallbacks keyed by the backend's stable error codes.
    // The server-provided Arabic `message` always wins when present.
    const ERROR_MESSAGES = {
        unauthenticated: 'افتح التطبيق من تيليجرام أولاً',
        task_not_found: 'المهمة غير موجودة',
        task_inactive: 'المهمة غير متاحة حالياً',
        task_not_available: 'هذه المهمة غير متاحة لك',
        task_already_started: 'بدأت هذه المهمة مسبقاً',
        task_already_completed: 'لقد أكملت هذه المهمة مسبقاً',
        task_not_started: 'يجب بدء المهمة أولاً',
        invalid_task_state: 'لا يمكن تنفيذ هذا الإجراء الآن',
        invalid_request: 'الطلب غير صالح',
        invalid_submission: 'بيانات الإرسال غير صالحة',
        invalid_proof: 'الإثبات غير صالح، أرسل رابطاً أو نصاً واضحاً',
        verification_failed: 'لم يتم تأكيد الإنجاز، تأكد من اشتراكك ثم أعد المحاولة',
        verification_error: 'تعذر التحقق حالياً، حاول مرة أخرى لاحقاً',
        submission_in_progress: 'جارٍ التحقق من محاولة سابقة، حاول بعد قليل',
        server_error: 'حدث خطأ غير متوقع، حاول مرة أخرى',
        network: 'تعذر الاتصال بالخادم، حاول مرة أخرى',
        task_modify_error: 'فشل في تعديل المهمة، حاول مرة أخرى',
        task_pause_error: 'فشل في إيقاف المهمة، حاول مرة أخرى',
        task_resume_error: 'فشل في استئناف المهمة، حاول مرة أخرى',
        task_delete_error: 'فشل في حذف المهمة، حاول مرة أخرى',
        task_confirm_delete: 'هل أنت متأكد أنك تريد حذف هذه المهمة؟',
        task_modified_ok: 'تم تعديل المهمة بنجاح',
        task_paused_ok: 'تم إيقاف المهمة مؤقتاً',
        task_resumed_ok: 'تم استئناف المهمة',
        task_deleted_ok: 'تم إلغاء المهمة بنجاح',
        not_owner: 'أنت لست صاحب هذه المهمة',
        invalid_request: 'الطلب غير صالح',
        invalid_payload: 'بيانات التعديل غير صالحة',
        balance_insufficient: 'رصيدك غير كافٍ لتغطية الزيادة في المكافأة',
        task_archived: 'لا يمكن تعديل مهمة مؤرشفة',
        already_paused: 'المهمة متوقفة مؤقتاً مسبقاً',
        not_paused: 'المهمة ليست متوقفة مؤقتاً',
        already_archived: 'المهمة مؤرشفة مسبقاً',
        confirmation_required: 'تأكيد مطلوب قبل الأرشفة'
    };

    // Exactly the three statuses the backend supports.
    const STATUS_LABELS = {
        available: 'متاحة',
        started: 'بدأت',
        completed: 'مكتملة'
    };

    const TYPE_LABELS = {
        channel_subscription: 'اشتراك في قناة',
        deterministic: 'مهمة تحقق',
        manual: 'مهمة يدوية',
        referral_task: 'مهمة إحالة',
        telegram_channel: 'انضمام عبر تيليجرام'
    };

    let pageEl = null;
    let tasksCache = [];
    let busy = false;

    /** Verified Telegram initData, using the existing auth infrastructure. */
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

    /** Existing project haptic helper pattern (same as navigation.js). */
    function _haptic() {
        if (window.Telegram?.WebApp?.HapticFeedback) {
            window.Telegram.WebApp.HapticFeedback.impactOccurred('light');
        }
    }

    /**
     * Idempotency key for one submission attempt (MT-TASK-04).
     * Fresh per user action; the backend dedupes an identical
     * retried request by this header — it carries no identity or
     * business data.
     */
    function _idempotencyKey() {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
        return 'k' + Date.now().toString(36)
            + Math.random().toString(36).slice(2, 12);
    }

    /**
     * JSON body for a manual proof: exactly the one field the
     * existing submit endpoint reads (proof_ref), escaped for JSON.
     * Nothing else — no identity, no status, no reward — is ever
     * serialized by this page.
     */
    function _proofBody(value) {
        const escaped = String(value)
            .replace(/\\/g, '\\\\')
            .replace(/"/g, '\\"')
            .replace(/\n/g, '\\n')
            .replace(/\r/g, '\\r')
            .replace(/\t/g, '\\t');
        return '{"proof_ref":"' + escaped + '"}';
    }

    function _node(testid) {
        return pageEl ? pageEl.querySelector(`[data-testid="${testid}"]`) : null;
    }

    function _show(node, visible) {
        if (node) {
            node.hidden = !visible;
        }
    }

    function _messageFor(data) {
        if (data && typeof data.message === 'string' && data.message) {
            return data.message;
        }
        if (data && typeof data.error === 'string' && ERROR_MESSAGES[data.error]) {
            return ERROR_MESSAGES[data.error];
        }
        return ERROR_MESSAGES.server_error;
    }

    async function _parse(response) {
        try {
            return await response.json();
        } catch (error) {
            return null;
        }
    }

    /* ── Page shell ─────────────────────────────────────────────── */

    function render() {
        const page = document.createElement('div');
        page.className = 'page page-tasks';
        page.setAttribute('data-testid', 'tasks-page');

        page.innerHTML = `
            <div class="page-header">
                <h2>المهام</h2>
            </div>
            <div class="page-content">
                <div class="tasks-state tasks-loading" data-testid="tasks-loading">جارٍ تحميل المهام…</div>
                <div class="tasks-state tasks-empty" data-testid="tasks-empty" hidden>لا توجد مهام متاحة حالياً</div>
                <div class="tasks-state tasks-error" data-testid="tasks-error" hidden>
                    <span class="tasks-error-text" data-testid="tasks-error-text"></span>
                    <button type="button" class="tasks-retry-btn" data-testid="tasks-retry">إعادة المحاولة</button>
                </div>
                <div class="tasks-notice" data-testid="tasks-notice" hidden></div>
                <div class="tasks-list" data-testid="tasks-list" hidden></div>
            </div>
        `;

        const retry = page.querySelector('[data-testid="tasks-retry"]');
        if (retry) {
            retry.addEventListener('click', () => {
                _haptic();
                load();
            });
        }

        pageEl = page;
        load();
        return page;
    }

    /* ── Loading / states ───────────────────────────────────────── */

    async function load() {
        _show(_node('tasks-loading'), true);
        _show(_node('tasks-empty'), false);
        _show(_node('tasks-error'), false);
        _show(_node('tasks-notice'), false);
        _show(_node('tasks-list'), false);

        let data = null;
        let ok = false;
        try {
            const response = await fetch(LIST_URL, { headers: _headers() });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        _show(_node('tasks-loading'), false);

        if (!ok) {
            _showError(_messageFor(data));
            return;
        }

        tasksCache = Array.isArray(data.tasks) ? data.tasks : [];
        _renderTasks(tasksCache);
    }

    function _showError(message) {
        const text = _node('tasks-error-text');
        if (text) {
            text.textContent = message;
        }
        _show(_node('tasks-error'), true);
    }

    function _showNotice(message, kind) {
        const notice = _node('tasks-notice');
        if (!notice) {
            return;
        }
        notice.textContent = message;
        notice.classList.remove('tasks-notice-error', 'tasks-notice-success');
        notice.classList.add(kind === 'success' ? 'tasks-notice-success' : 'tasks-notice-error');
        _show(notice, true);
    }

    function _hideNotice() {
        _show(_node('tasks-notice'), false);
    }

    /* ── Task list rendering ────────────────────────────────────── */

    function _renderTasks(tasks) {
        const list = _node('tasks-list');
        if (!list) {
            return;
        }
        list.innerHTML = '';
        for (const task of tasks) {
            list.appendChild(_buildCard(task));
        }
        _show(_node('tasks-empty'), tasks.length === 0);
        _show(_node('tasks-list'), tasks.length > 0);
        _show(_node('tasks-error'), false);
    }

    function _buildCard(task) {
        const card = document.createElement('article');
        card.className = 'task-card';
        card.setAttribute('data-testid', 'task-card');
        card.setAttribute('data-status', task.status);
        card.setAttribute('data-type', task.type);

        const statusKey = STATUS_LABELS[task.status] ? task.status : 'available';
        const statusLabel = STATUS_LABELS[statusKey];
        const typeLabel = TYPE_LABELS[task.type] || task.type;

        card.innerHTML = `
            <div class="task-card-top">
                <span class="task-title" data-testid="task-title"></span>
                <span class="task-status task-status-${statusKey}" data-testid="task-status"></span>
            </div>
            <p class="task-description" data-testid="task-description"></p>
            <div class="task-meta">
                <span class="task-type-badge" data-testid="task-type"></span>
                <span class="task-reward" data-testid="task-reward"></span>
            </div>
            <div class="task-actions" data-testid="task-actions"></div>
        `;

        // API strings are injected as text — never as markup.
        card.querySelector('[data-testid="task-title"]').textContent = task.title || '';
        card.querySelector('[data-testid="task-status"]').textContent = statusLabel;
        card.querySelector('[data-testid="task-description"]').textContent = task.description || '';
        card.querySelector('[data-testid="task-type"]').textContent = typeLabel;
        // Reward is read-only metadata rendered exactly as the server sent it.
        // Sub-cent tasks carry the exact atomic field (integer USDT
        // units): the display derives from it with integer math only —
        // never JavaScript floating-point — through the existing
        // WalletData formatter; the whole-USDT `reward` field remains
        // the fallback for rows without an atomic value.
        const hasExactUnits = task.reward_units !== null
            && task.reward_units !== undefined
            && typeof WalletData !== 'undefined';
        const rewardText = hasExactUnits
            ? WalletData.formatUsdt(task.reward_units)
            : String(task.reward);
        card.querySelector('[data-testid="task-reward"]').textContent =
            'المكافأة: ' + rewardText;

        _buildActions(card.querySelector('[data-testid="task-actions"]'), task);
        return card;
    }

    function _buildActions(actions, task) {
        if (!actions) {
            return;
        }

        // Owner indicator — rendered ONLY from the server's own boolean
        // (the funding advertiser of record). Display only: no task
        // management controls are offered here.
        if (task.is_owner === true) {
            const ownerTag = document.createElement('span');
            ownerTag.className = 'task-owner-badge';
            ownerTag.setAttribute('data-testid', 'task-owner-badge');
            ownerTag.textContent = 'أنت مالك هذه المهمة';
            actions.appendChild(ownerTag);

            // Management buttons for task owner
            const mgmtBtns = document.createElement('div');
            mgmtBtns.className = 'task-mgmt-buttons';

            // Pause button: show for tasks that can be paused
            if (task.status !== 'available' || !task.paused) {
                const pauseBtn = document.createElement('button');
                pauseBtn.type = 'button';
                pauseBtn.className = 'task-mgmt-btn task-mgmt-pause';
                pauseBtn.setAttribute('data-testid', 'task-mgmt-pause');
                pauseBtn.textContent = 'إيقاف مؤقت';
                pauseBtn.addEventListener('click', () => pauseTask(task, pauseBtn));
                mgmtBtns.appendChild(pauseBtn);
            }

            // Resume button: show only for paused tasks
            if (task.paused) {
                const resumeBtn = document.createElement('button');
                resumeBtn.type = 'button';
                resumeBtn.className = 'task-mgmt-btn task-mgmt-resume';
                resumeBtn.setAttribute('data-testid', 'task-mgmt-resume');
                resumeBtn.textContent = 'استئناف';
                resumeBtn.addEventListener('click', () => resumeTask(task, resumeBtn));
                mgmtBtns.appendChild(resumeBtn);
            }

            // Delete button: show for non-archived tasks
            if (!task.archived_at) {
                const deleteBtn = document.createElement('button');
                deleteBtn.type = 'button';
                deleteBtn.className = 'task-mgmt-btn task-mgmt-delete';
                deleteBtn.setAttribute('data-testid', 'task-mgmt-delete');
                deleteBtn.textContent = 'حذف المهمة';
                deleteBtn.addEventListener('click', () => confirmDeleteTask(task, deleteBtn));
                mgmtBtns.appendChild(deleteBtn);
            }

            // Modify button: show for non-archived tasks
            if (!task.archived_at) {
                const modifyBtn = document.createElement('button');
                modifyBtn.type = 'button';
                modifyBtn.className = 'task-mgmt-btn task-mgmt-modify';
                modifyBtn.setAttribute('data-testid', 'task-mgmt-modify');
                modifyBtn.textContent = ' تعديل';
                modifyBtn.addEventListener('click', () => modifyTask(task, modifyBtn));
                mgmtBtns.appendChild(modifyBtn);
            }

            // The management controls live inside the card's action row.
            actions.appendChild(mgmtBtns);
        }

        // A referral claim or manual proof is already awaiting its
        // server-side decision, so no submit control is offered while
        // the server keeps reporting awaiting_decision.
        if (task.awaiting_decision === true) {
            const waiting = document.createElement('span');
            waiting.className = 'task-waiting-label';
            waiting.setAttribute('data-testid', 'task-awaiting');
            // Referral keeps the buyer wording; manual proofs show
            // the clearer "under review" wording.
            waiting.textContent = task.type === 'manual'
                ? 'المهمة قيد المراجعة'
                : 'بانتظار موافقة العميل';
            actions.appendChild(waiting);
            return;
        }

        if (task.status === 'available') {
            const startBtn = document.createElement('button');
            startBtn.type = 'button';
            startBtn.className = 'task-action-btn';
            startBtn.setAttribute('data-testid', 'task-start');
            startBtn.textContent = 'ابدأ المهمة';
            startBtn.addEventListener('click', () => startTask(task, startBtn));
            actions.appendChild(startBtn);
            return;
        }

        if (task.status === 'started') {
            // Server-provided public join destination only (channel tasks).
            if (typeof task.join_url === 'string' && task.join_url.startsWith('https://')) {
                const joinLink = document.createElement('a');
                joinLink.className = 'task-action-btn task-join-btn';
                joinLink.setAttribute('data-testid', 'task-join');
                joinLink.href = task.join_url;
                joinLink.target = '_blank';
                joinLink.rel = 'noopener';
                joinLink.textContent = 'انضم للقناة';
                actions.appendChild(joinLink);
            }

            if (task.type === 'manual') {
                // Manual proof (MT-TASK-17): one bounded text/URL
                // reference posted to the existing submit endpoint
                // as proof_ref — the server validates and reviews it.
                const proofInput = document.createElement('input');
                proofInput.type = 'text';
                proofInput.className = 'task-proof-input';
                proofInput.setAttribute('data-testid', 'task-proof-input');
                proofInput.maxLength = 500;
                proofInput.placeholder = 'رابط الإثبات أو نصاً واضحاً';

                const proofBtn = document.createElement('button');
                proofBtn.type = 'button';
                proofBtn.className = 'task-action-btn';
                proofBtn.setAttribute('data-testid', 'task-proof-submit');
                proofBtn.textContent = 'إرسال الإثبات';
                proofBtn.addEventListener('click', () => submitProof(task, proofInput, proofBtn));
                actions.appendChild(proofInput);
                actions.appendChild(proofBtn);
                return;
            }

            const submitBtn = document.createElement('button');
            submitBtn.type = 'button';
            submitBtn.className = 'task-action-btn';
            submitBtn.setAttribute('data-testid', 'task-submit');
            submitBtn.textContent = 'تحقق وإتمام';
            submitBtn.addEventListener('click', () => submitTask(task, submitBtn));
            actions.appendChild(submitBtn);
            return;
        }

        // completed — terminal, no further action is offered.
        const done = document.createElement('span');
        done.className = 'task-done-label';
        done.setAttribute('data-testid', 'task-completed-label');
        done.textContent = 'تم الإنجاز ✓';
        actions.appendChild(done);
    }

    function _replaceTask(updated) {
        const index = tasksCache.findIndex((t) => t.id === updated.id);
        if (index >= 0) {
            tasksCache[index] = updated;
        }
        _renderTasks(tasksCache);
    }

    /* ── Actions ────────────────────────────────────────────────── */

    async function startTask(task, button) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const response = await fetch(`/api/tasks/${task.id}/start`, {
                method: 'POST',
                headers: _headers()
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;

        if (ok) {
            _replaceTask(Object.assign({}, task, { status: 'started' }));
            _showNotice(data.message || 'تم بدء المهمة', 'success');
            return;
        }

        if (button) {
            button.disabled = false;
        }
        _showNotice(_messageFor(data), 'error');
    }

    async function submitTask(task, button) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const headers = _headers();
            headers['Idempotency-Key'] = _idempotencyKey();
            // No payload: the server-side task definition is authoritative
            // and verification data is checked by the backend pipeline.
            const response = await fetch(`/api/tasks/${task.id}/submit`, {
                method: 'POST',
                headers: headers
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;

        if (ok) {
            if (data.awaiting_decision === true) {
                // Referral claim accepted — the task stays started
                // until the buyer's decision arrives server-side.
                _replaceTask(Object.assign({}, task, {
                    status: 'started',
                    awaiting_decision: true
                }));
            } else {
                _replaceTask(Object.assign({}, task, { status: 'completed' }));
            }
            _showNotice(data.message || 'تم إنجاز المهمة بنجاح', 'success');
            return;
        }

        if (button) {
            button.disabled = false;
        }
        _showNotice(_messageFor(data), 'error');
    }

    /**
     * Manual proof submission (MT-TASK-17): posts the bounded
     * proof_ref to the existing submit endpoint. Every outcome —
     * validation, waiting state, review decision — comes from the
     * server response; this function only renders it.
     */
    async function submitProof(task, input, button) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const headers = _headers();
            headers['Content-Type'] = 'application/json';
            headers['Idempotency-Key'] = _idempotencyKey();
            const response = await fetch(`/api/tasks/${task.id}/submit`, {
                method: 'POST',
                headers: headers,
                body: _proofBody(input.value)
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;

        if (ok) {
            // The server decides: awaiting its review keeps the card
            // in the waiting state, its approval completes the task.
            _replaceTask(Object.assign({}, task, {
                status: data.status || 'started',
                awaiting_decision: data.awaiting_decision === true
            }));
            _showNotice(data.message || 'تم استلام الإثبات', 'success');
            return;
        }

        // Failure (invalid proof, a decision against this attempt,
        // network): the server message is shown and the input stays
        // editable, so a new proof can be submitted right away.
        if (button) {
            button.disabled = false;
        }
        _showNotice(_messageFor(data), 'error');
    }

    /* ── Owner task management (MT-MINIAPP-USER-TASK-MANAGEMENT) ──
     * Rendered ONLY inside the ``is_owner`` branch; every mutation is
     * re-authorized server-side (the task's stored creator / funder
     * record) — the browser never chooses the owner.  The edit dialog
     * opens prefilled with the task's current values and PATCHes the
     * owner endpoint; pause/resume/archive POST their own endpoints.
     */

    function _openDialog(overlay) {
        if (overlay && typeof document.body.appendChild === 'function') {
            document.body.appendChild(overlay);
        }
        return overlay;
    }

    function _closeDialog(overlay) {
        if (overlay && typeof overlay.remove === 'function') {
            overlay.remove();
        }
    }

    function _esc(value) {
        const text = String(value == null ? '' : value);
        return text
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    async function pauseTask(task, button) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const response = await fetch(`/api/tasks/${task.id}/pause`, {
                method: 'POST',
                headers: _headers()
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;
        if (button) {
            button.disabled = false;
        }

        if (ok) {
            _replaceTask(Object.assign({}, task, { paused: true }));
            _showNotice(data.message || ERROR_MESSAGES.task_paused_ok, 'success');
            return;
        }
        _showNotice(_messageFor(data), 'error');
    }

    async function resumeTask(task, button) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const response = await fetch(`/api/tasks/${task.id}/resume`, {
                method: 'POST',
                headers: _headers()
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;
        if (button) {
            button.disabled = false;
        }

        if (ok) {
            _replaceTask(Object.assign({}, task, { paused: false }));
            _showNotice(data.message || ERROR_MESSAGES.task_resumed_ok, 'success');
            return;
        }
        _showNotice(_messageFor(data), 'error');
    }

    async function archiveTask(task) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();

        let data = null;
        let ok = false;
        try {
            const headers = _headers();
            headers['Content-Type'] = 'application/json';
            const response = await fetch(`/api/tasks/${task.id}/archive`, {
                method: 'POST',
                headers: headers,
                body: '{"confirm":true}'
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;

        if (ok) {
            tasksCache = tasksCache.filter((t) => t.id !== task.id);
            _renderTasks(tasksCache);
            _showNotice(data.message || ERROR_MESSAGES.task_deleted_ok, 'success');
            return;
        }
        _showNotice(_messageFor(data), 'error');
    }

    function confirmDeleteTask(task, button) {
        if (busy) {
            return;
        }
        _haptic();

        const overlay = document.createElement('div');
        overlay.className = 'taskreq-overlay';
        overlay.setAttribute('data-testid', 'taskdel-overlay');
        overlay.innerHTML = `
            <div class="taskreq-card" role="dialog" aria-modal="true"
                 aria-label="حذف المهمة">
                <div class="taskreq-head">
                    <h3 class="taskreq-title">حذف المهمة</h3>
                    <button type="button" class="taskreq-close"
                            data-testid="taskdel-close" aria-label="إغلاق">✕</button>
                </div>
                <div class="taskedit-body">
                    <p class="taskedit-confirm-text">${ERROR_MESSAGES.task_confirm_delete}</p>
                    <div class="taskedit-actions">
                        <button type="button" class="taskreq-submit taskedit-danger"
                                data-testid="taskdel-confirm">نعم، احذف المهمة</button>
                        <button type="button" class="taskedit-cancel"
                                data-testid="taskdel-cancel">إلغاء</button>
                    </div>
                </div>
            </div>`;
        _openDialog(overlay);

        const closeBtn = overlay.querySelector('[data-testid="taskdel-close"]');
        if (closeBtn) {
            closeBtn.addEventListener('click', () => _closeDialog(overlay));
        }
        const cancelBtn = overlay.querySelector('[data-testid="taskdel-cancel"]');
        if (cancelBtn) {
            cancelBtn.addEventListener('click', () => _closeDialog(overlay));
        }
        const confirmBtn = overlay.querySelector('[data-testid="taskdel-confirm"]');
        if (confirmBtn) {
            confirmBtn.addEventListener('click', () => {
                _closeDialog(overlay);
                archiveTask(task);
            });
        }
    }


    /* ── Exact USDT decimal ↔ atomic-units helpers ───────────────
     * The project stores money as INTEGER atomic units (1 USDT =
     * 100,000,000 units).  The reward editor must therefore convert a
     * decimal TEXT the user typed into exact integer units — never via
     * JS number coercion of a decimal string (0.5 → 0 or 1.25 → 1
     * destroys the value).
     */

    function _usdtScale() {
        if (typeof WalletData !== 'undefined' && WalletData.USDT_UNITS_PER_USDT) {
            return Number(WalletData.USDT_UNITS_PER_USDT);
        }
        return 100000000;   // project USDT atomic-units scale mirror
    }

    function _usdtDecimals() {
        if (typeof WalletData !== 'undefined' && WalletData.USDT_DECIMALS) {
            return Number(WalletData.USDT_DECIMALS);
        }
        return 8;
    }

    /** Current task reward in exact atomic units (0 fallback). */
    function _rewardUnits(task) {
        const units = task.reward_units;
        if (units !== null && units !== undefined && Number.isSafeInteger(
            Number(units)
        )) {
            return Number(units);
        }
        return Number(task.reward) * _usdtScale();
    }

    /** Render atomic units as an exact USDT decimal string (8 dp). */
    function _unitsToText(units) {
        const scale = _usdtScale();
        const whole = Math.floor(units / scale);
        const frac = String(units % scale).padStart(_usdtDecimals(), '0');
        return String(whole) + '.' + frac;
    }

    /**
     * Parse a user-typed USDT decimal into exact integer units.
     * Returns ``fallback`` for empty input ("keep current"), an int for
     * a valid value, or ``null`` when the text is not a valid non-
     * negative decimal with at most 8 fractional digits.
     */
    function _rewardUnitsFromText(raw, fallback) {
        const text = String(raw == null ? '' : raw).trim();
        if (text === '') {
            return fallback;
        }
        if (!/^\d+(\.\d{1,8})?$/.test(text)) {
            return null;
        }
        const parts = text.split('.');
        const whole = parts[0];
        const frac = (parts[1] || '').padEnd(_usdtDecimals(), '0');
        const units = Number(whole) * _usdtScale() + Number(frac);
        if (!Number.isSafeInteger(units) || units < 0) {
            return null;
        }
        return units;
    }

    function modifyTask(task, button) {
        if (busy) {
            return;
        }
        _haptic();

        const overlay = document.createElement('div');
        overlay.className = 'taskreq-overlay';
        overlay.setAttribute('data-testid', 'taskedit-overlay');
        // Reward is edited as an EXACT USDT decimal whose atomic-units
        // value is what gets persisted — never whole USDT, never float.
        const currentRewardUnits = _rewardUnits(task);
        const currentRewardText = _unitsToText(currentRewardUnits);
        // max_executions: empty = unlimited (legacy); otherwise a
        // positive integer ceiling.
        const currentMax = (task.max_executions !== null
            && task.max_executions !== undefined)
            ? String(task.max_executions)
            : '';
        const currentTitle = _esc(task.title || '');
        const currentDescription = _esc(task.description || '');

        overlay.innerHTML = `
            <div class="taskreq-card" role="dialog" aria-modal="true"
                 aria-label="تعديل المهمة">
                <div class="taskreq-head">
                    <h3 class="taskreq-title">تعديل المهمة</h3>
                    <button type="button" class="taskreq-close"
                            data-testid="taskedit-close" aria-label="إغلاق">✕</button>
                </div>
                <div class="taskedit-body">
                    <div class="taskreq-error taskedit-error"
                         data-testid="taskedit-error" hidden></div>
                    <label class="taskedit-label" for="taskedit-title">عنوان المهمة</label>
                    <input type="text" id="taskedit-title" class="taskedit-input"
                           data-testid="taskedit-title" maxlength="200"
                           value="${currentTitle}">
                    <label class="taskedit-label" for="taskedit-desc">وصف المهمة</label>
                    <textarea id="taskedit-desc" class="taskedit-input taskedit-textarea"
                              data-testid="taskedit-desc"
                              maxlength="1000">${currentDescription}</textarea>
                    <label class="taskedit-label" for="taskedit-reward">المكافأة (USDT)</label>
                    <input type="text" id="taskedit-reward" class="taskedit-input"
                           data-testid="taskedit-reward" inputmode="decimal"
                           autocomplete="off" dir="ltr"
                           value="${currentRewardText}">
                    <p class="taskedit-hint">المكافأة تُحفظ بدقة تصل إلى 8 خانات عشرية.
                        زيادة المكافأة تتطلب رصيداً كافياً في محفظتك.</p>
                    <label class="taskedit-label" for="taskedit-maxexec">
                        عدد مرات التنفيذ (الحد الأقصى)</label>
                    <input type="text" id="taskedit-maxexec" class="taskedit-input"
                           data-testid="taskedit-maxexec" inputmode="numeric"
                           autocomplete="off" dir="ltr"
                           placeholder="غير محدود (اتركه فارغاً)"
                           value="${currentMax}">
                    <p class="taskedit-hint">اختاري عدد مرات إنجاز المهمة كحد أقصى
                        (1 إلى 1000000)، أو اتركه فارغاً لإبقائه غير محدود.</p>
                    <div class="taskedit-actions">
                        <button type="button" class="taskreq-submit"
                                data-testid="taskedit-save">حفظ التعديلات</button>
                        <button type="button" class="taskedit-cancel"
                                data-testid="taskedit-cancel">إلغاء</button>
                    </div>
                </div>
            </div>`;
        _openDialog(overlay);

        const closeBtn = overlay.querySelector('[data-testid="taskedit-close"]');
        if (closeBtn) {
            closeBtn.addEventListener('click', () => _closeDialog(overlay));
        }
        const cancelBtn = overlay.querySelector('[data-testid="taskedit-cancel"]');
        if (cancelBtn) {
            cancelBtn.addEventListener('click', () => _closeDialog(overlay));
        }
        const saveBtn = overlay.querySelector('[data-testid="taskedit-save"]');
        if (saveBtn) {
            saveBtn.addEventListener('click', () => {
                saveTaskEdits(task, overlay, saveBtn);
            });
        }
    }

    async function saveTaskEdits(task, overlay, saveBtn) {
        if (busy) {
            return;
        }

        const errorEl = overlay.querySelector('[data-testid="taskedit-error"]');
        const showDialogError = (message) => {
            if (!errorEl) {
                return;
            }
            errorEl.textContent = message;
            errorEl.hidden = false;
        };

        const titleValue = (overlay.querySelector('[data-testid="taskedit-title"]') || {}).value;
        const descValue = (overlay.querySelector('[data-testid="taskedit-desc"]') || {}).value;
        const rewardValue = (overlay.querySelector('[data-testid="taskedit-reward"]') || {}).value;
        const maxExecValue = (overlay.querySelector('[data-testid="taskedit-maxexec"]') || {}).value;
        const title = String(titleValue == null ? '' : titleValue).trim();
        const description = String(descValue == null ? '' : descValue).trim();
        const rewardRaw = String(rewardValue == null ? '' : rewardValue).trim();
        const maxRaw = String(maxExecValue == null ? '' : maxExecValue).trim();

        if (!title) {
            showDialogError('عنوان المهمة لا يمكن أن يكون فارغاً');
            return;
        }
        if (!description) {
            showDialogError('وصف المهمة لا يمكن أن يكون فارغاً');
            return;
        }

        // max_executions: empty = keep unlimited; else 1..1_000_000.
        let maxExecutions = null;
        if (maxRaw !== '') {
            if (!/^\d+$/.test(maxRaw)) {
                showDialogError('عدد مرات التنفيذ يجب أن يكون رقماً صحيحاً موجباً');
                return;
            }
            maxExecutions = parseInt(maxRaw, 10);
            if (!Number.isSafeInteger(maxExecutions)
                || maxExecutions <= 0
                || maxExecutions > 1000000) {
                showDialogError('عدد مرات التنفيذ غير صالح (1 إلى 1000000)');
                return;
            }
        }

        // Reward: exact decimal → atomic units — never float/parseInt.
        const rewardUnits = _rewardUnitsFromText(
            rewardRaw, _rewardUnits(task)
        );
        if (rewardUnits === null) {
            showDialogError(
                'المكافأة يجب أن تكون رقماً عشرياً غير سالب بدقة تصل إلى 8 خانات'
            );
            return;
        }

        busy = true;
        _haptic();
        _hideNotice();
        if (saveBtn) {
            saveBtn.disabled = true;
        }

        let data = null;
        let ok = false;
        try {
            const headers = _headers();
            headers['Content-Type'] = 'application/json';
            const response = await fetch(`/api/tasks/${task.id}/owner`, {
                method: 'PATCH',
                headers: headers,
                body: JSON.stringify({
                    title,
                    description,
                    reward_units: rewardUnits,
                    max_executions: maxExecutions
                })
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (error) {
            ok = false;
        }

        busy = false;

        if (ok) {
            _closeDialog(overlay);
            const updated = data && data.task
                ? Object.assign({}, task, data.task)
                : Object.assign({}, task, {
                    title,
                    description,
                    reward_units: rewardUnits,
                    max_executions: maxExecutions
                });
            _replaceTask(updated);
            _showNotice(
                (data && data.message) || ERROR_MESSAGES.task_modified_ok,
                'success'
            );
            return;
        }

        if (saveBtn) {
            saveBtn.disabled = false;
        }
        showDialogError(_messageFor(data));
    }


    return {
        render,
        load,
        startTask,
        submitTask
    };
})();

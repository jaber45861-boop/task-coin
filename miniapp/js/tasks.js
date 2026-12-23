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
        task_deleted_ok: 'تم إلغاء المهمة بنجاح'
    };

    // Statuses the backend supports. 'expired' is the timeout record:
    // the 30-minute window closed with no proof — the cycle is over
    // but restartable, so it renders with its own label and the same
    // start button as an available task.
    const STATUS_LABELS = {
        available: 'متاحة',
        started: 'بدأت',
        completed: 'مكتملة',
        expired: 'انتهت المهلة'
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
    // Server-returned storage key of a screenshot uploaded during the
    // CURRENT press only.  It is never persisted (no local storage) and
    // is cleared as soon as the submit call finishes.
    let stagedProofRef = '';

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
     *
     * When a screenshot was uploaded for this press, the reference the
     * SERVER returned is what travels as proof_ref; otherwise the typed
     * text/URL reference is used exactly as before.
     */
    function _proofBody(value) {
        const raw = stagedProofRef ? stagedProofRef : value;
        const escaped = String(raw)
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

    /**
     * Reset the screenshot controls of ONE card.  Purely visual: no
     * server call, no navigation, nothing remembered.  Clearing the file
     * value lets the user re-pick the same file.
     */
    function _clearImage(fileInput, preview, removeBtn, statusEl) {
        if (preview) {
            preview.hidden = true;
            preview.removeAttribute('src');
        }
        if (removeBtn) {
            removeBtn.hidden = true;
        }
        if (statusEl) {
            statusEl.hidden = true;
            statusEl.textContent = '';
        }
        if (fileInput) {
            fileInput.value = '';
        }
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
                <div class="adsun-slot" data-testid="adsun-slot"></div>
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
        // Standalone Adsun card («شاهد إعلان واربح»): mounted into
        // its own slot so the normal task list, its states and its
        // rendering stay untouched.  Guarded so the Tasks page keeps
        // working even if the module is absent.
        if (typeof Adsun !== 'undefined' && Adsun
                && typeof Adsun.mount === 'function') {
            Adsun.mount(page.querySelector('[data-testid="adsun-slot"]'));
        }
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
        _focusDeepLinkedTask();
    }

    /**
     * Deep link from the official-channel post (the startapp URL is
     * built SERVER-side only — this file must never hardcode a
     * Telegram domain, guarded by test_no_hardcoded_channel_url):
     *   <bot startapp>?startapp=task<id>  (Telegram start_param)
     *   ?task=<id>                        (browser fallback)
     * Highlights and scrolls the task card the link points at.
     */
    function _deepLinkedTaskId() {
        try {
            var sp = (window.Telegram && window.Telegram.WebApp
                && window.Telegram.WebApp.initDataUnsafe
                && window.Telegram.WebApp.initDataUnsafe.start_param) || '';
            var m = /^task(\d+)$/.exec(sp);
            if (m) return m[1];
        } catch (e) { /* not inside Telegram */ }
        try {
            var q = new URLSearchParams(window.location.search).get('task');
            if (q && /^\d+$/.test(q)) return q;
        } catch (e) { /* no query string */ }
        return null;
    }

    function _focusDeepLinkedTask() {
        var id = _deepLinkedTaskId();
        if (!id) return;
        var card = document.querySelector('[data-task-id="' + id + '"]');
        if (!card) return;
        card.classList.add('task-card-deep-link');
        if (card.scrollIntoView) card.scrollIntoView({ block: 'center' });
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
        card.setAttribute('data-task-id', String(task.id));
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
                <span class="task-executions" data-testid="task-executions"></span>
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

        // Execution plan (server-computed, conditional key): the
        // advertiser's TOTAL across all users, the ACCEPTED
        // executions and what is still startable — rendered only
        // when the task declares a plan.  Plain integers from the
        // API; no math beyond display happens here.
        if (task.max_executions) {
            const execEl =
                card.querySelector('[data-testid="task-executions"]');
            const doneExecutions =
                typeof task.approved_executions === 'number'
                ? task.approved_executions : 0;
            const remaining = typeof task.remaining_executions === 'number'
                ? task.remaining_executions : 0;
            if (execEl) {
                execEl.textContent = 'التنفيذ: ' + doneExecutions + ' من '
                    + task.max_executions + ' · متبقٍ ' + remaining;
            }
        }

        _buildActions(card.querySelector('[data-testid="task-actions"]'), task);
        return card;
    }

    function _buildActions(actions, task) {
        if (!actions) {
            return;
        }

        // Owner indicator — rendered ONLY from the server's own boolean
        // (the funding advertiser of record). The owner's management
        // controls (edit / pause / archive / delete) sit right below;
        // every click is re-verified server-side by the owner-only
        // endpoints.
        if (task.is_owner === true) {
            const ownerTag = document.createElement('span');
            ownerTag.className = 'task-owner-badge';
            ownerTag.setAttribute('data-testid', 'task-owner-badge');
            ownerTag.textContent = 'أنت مالك هذه المهمة';
            actions.appendChild(ownerTag);

            // Management controls for the task owner — ATTACHED to the
            // card right after the badge, each wired to its owner-only
            // endpoint (the server re-verifies ownership + state).
            const mgmtBtns = document.createElement('div');
            mgmtBtns.className = 'task-mgmt-buttons';

            // Modify — opens the inline edit form in this card
            if (!task.archived_at) {
                const modifyBtn = document.createElement('button');
                modifyBtn.type = 'button';
                modifyBtn.className = 'task-mgmt-btn task-mgmt-modify';
                modifyBtn.setAttribute('data-testid', 'task-mgmt-modify');
                modifyBtn.textContent = 'تعديل';
                modifyBtn.addEventListener('click', () => modifyTask(task, actions));
                mgmtBtns.appendChild(modifyBtn);
            }

            // Pause / resume — exactly one of the two is offered
            if (!task.paused) {
                const pauseBtn = document.createElement('button');
                pauseBtn.type = 'button';
                pauseBtn.className = 'task-mgmt-btn task-mgmt-pause';
                pauseBtn.setAttribute('data-testid', 'task-mgmt-pause');
                pauseBtn.textContent = 'إيقاف مؤقت';
                pauseBtn.addEventListener('click', () => pauseTask(task, pauseBtn));
                mgmtBtns.appendChild(pauseBtn);
            } else {
                const resumeBtn = document.createElement('button');
                resumeBtn.type = 'button';
                resumeBtn.className = 'task-mgmt-btn task-mgmt-resume';
                resumeBtn.setAttribute('data-testid', 'task-mgmt-resume');
                resumeBtn.textContent = 'استئناف';
                resumeBtn.addEventListener('click', () => resumeTask(task, resumeBtn));
                mgmtBtns.appendChild(resumeBtn);
            }

            // Archive — soft removal; every record stays intact
            if (!task.archived_at) {
                const archiveBtn = document.createElement('button');
                archiveBtn.type = 'button';
                archiveBtn.className = 'task-mgmt-btn task-mgmt-archive';
                archiveBtn.setAttribute('data-testid', 'task-mgmt-archive');
                archiveBtn.textContent = 'أرشفة';
                archiveBtn.addEventListener('click', () => archiveTask(task, archiveBtn));
                mgmtBtns.appendChild(archiveBtn);
            }

            // Delete — final; the server refuses while dependencies exist
            if (!task.archived_at) {
                const deleteBtn = document.createElement('button');
                deleteBtn.type = 'button';
                deleteBtn.className = 'task-mgmt-btn task-mgmt-delete';
                deleteBtn.setAttribute('data-testid', 'task-mgmt-delete');
                deleteBtn.textContent = 'حذف المهمة';
                deleteBtn.addEventListener('click', () => confirmDeleteTask(task, deleteBtn));
                mgmtBtns.appendChild(deleteBtn);
            }

            // Attached HERE — the controls render with the badge for
            // every task state; the server rejects invalid states.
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

        // Edited after its approval: the server refuses new starts until
        // an admin approves the new version. A running attempt goes on.
        if (task.needs_review === true && task.status !== 'started') {
            const review = document.createElement('span');
            review.className = 'task-waiting-label';
            review.setAttribute('data-testid', 'task-needs-review');
            review.textContent = 'التعديل بانتظار اعتماد الإدارة';
            actions.appendChild(review);
            return;
        }

        // An 'expired' timeout record is restartable: the window closed
        // with no proof, the slot went back to the pool — show the same
        // start button as a fresh available cycle.
        if (task.status === 'available' || task.status === 'expired') {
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

                // Optional screenshot evidence (MT-ADMIN-34): a SEPARATE
                // file control.  The file is uploaded on press to the
                // task-scoped evidence endpoint, and the reference it
                // returns is what the existing submit call then carries.
                // Picking a file never submits and never navigates.
                const fileInput = document.createElement('input');
                fileInput.type = 'file';
                fileInput.className = 'task-proof-file';
                fileInput.setAttribute('data-testid', 'task-proof-file');
                fileInput.accept = 'image/png,image/jpeg,image/gif';

                const preview = document.createElement('img');
                preview.className = 'task-proof-preview';
                preview.setAttribute('data-testid', 'task-proof-preview');
                preview.alt = 'معاينة الصورة';
                preview.hidden = true;

                const removeBtn = document.createElement('button');
                removeBtn.type = 'button';
                removeBtn.className = 'task-proof-remove';
                removeBtn.setAttribute('data-testid', 'task-proof-remove');
                removeBtn.textContent = 'إزالة الصورة';
                removeBtn.hidden = true;

                const statusEl = document.createElement('span');
                statusEl.className = 'task-proof-upload-status';
                statusEl.setAttribute('data-testid', 'task-proof-upload-status');
                statusEl.hidden = true;

                fileInput.addEventListener('change', () => {
                    const file = fileInput.files && fileInput.files[0];
                    if (!file) {
                        _clearImage(fileInput, preview, removeBtn, statusEl);
                        return;
                    }
                    removeBtn.hidden = false;
                    statusEl.hidden = true;
                    preview.hidden = false;
                    // Local preview only — the image bytes stay in the
                    // browser until the user presses send.
                    const reader = new FileReader();
                    reader.onload = () => {
                        preview.src = String(reader.result || '');
                    };
                    reader.readAsDataURL(file);
                });

                removeBtn.addEventListener('click', () => {
                    _haptic();
                    _clearImage(fileInput, preview, removeBtn, statusEl);
                });

                const proofBtn = document.createElement('button');
                proofBtn.type = 'button';
                proofBtn.className = 'task-action-btn';
                proofBtn.setAttribute('data-testid', 'task-proof-submit');
                proofBtn.textContent = 'إرسال الإثبات';
                proofBtn.addEventListener('click', () => submitProof(
                    task, proofInput, proofBtn, fileInput, statusEl
                ));
                actions.appendChild(proofInput);
                actions.appendChild(fileInput);
                actions.appendChild(preview);
                actions.appendChild(removeBtn);
                actions.appendChild(statusEl);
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

    /* ── Owner management ─────────────────────────────────────────
     * Edit / pause / archive / delete of the caller's OWN task.
     * Every call hits an owner-only endpoint that re-verifies
     * ownership and state server-side (test_owner_task_routes.py);
     * this file never decides rights, it only renders the result.
     * ──────────────────────────────────────────────────────────── */

    /** Confirm dialog — fails closed when the host offers none. */
    function _confirmAction(text) {
        return typeof window !== 'undefined'
            && typeof window.confirm === 'function'
            ? window.confirm(text)
            : false;
    }

    /**
     * POST one owner mutation to `/api/tasks/<id><path>`.
     * Returns the parsed body on success (success notice already
     * shown), null otherwise (error notice already shown).
     */
    async function _ownerPost(task, path, body, button) {
        if (busy) {
            return null;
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
            // `body` is a hand-built JSON string (never serialized by
            // this page — see _proofBody / _editBody).
            const response = await fetch(`/api/tasks/${task.id}${path}`, {
                method: 'POST',
                headers: headers,
                body: body,
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (err) {
            ok = false;
        }
        busy = false;
        if (button) {
            button.disabled = false;
        }
        if (ok) {
            _showNotice(data.message || 'تم', 'success');
            return data;
        }
        _showNotice(_messageFor(data), 'error');
        return null;
    }

    /** Drop ONE task from the local cache after the server accepted a
     * terminal owner action (archive / delete) and re-render. */
    function _removeFromList(task) {
        tasksCache = tasksCache.filter((t) => t.id !== task.id);
        _renderTasks(tasksCache);
    }

    async function pauseTask(task, button) {
        const data = await _ownerPost(task, '/pause', undefined, button);
        if (data) {
            _replaceTask(Object.assign({}, task, { paused: true }));
        }
    }

    async function resumeTask(task, button) {
        const data = await _ownerPost(task, '/resume', undefined, button);
        if (data) {
            _replaceTask(Object.assign({}, task, { paused: false }));
        }
    }

    async function archiveTask(task, button) {
        if (!_confirmAction('أرشفة المهمة؟ ستختفي من القائمة ويبقى سجلها محفوظاً.')) {
            return;
        }
        const data = await _ownerPost(task, '/archive', '{"confirm": true}', button);
        if (data) {
            _removeFromList(task);
        }
    }

    async function confirmDeleteTask(task, button) {
        if (!_confirmAction('حذف المهمة نهائياً؟ لا يمكن التراجع عن هذا الإجراء.')) {
            return;
        }
        const data = await _ownerPost(task, '/delete', '{"confirm": true}', button);
        if (data) {
            _removeFromList(task);
        }
    }

    /** Replace this card's controls with the inline edit form. */
    function modifyTask(task, actions) {
        if (busy || !actions) {
            return;
        }
        _haptic();
        _hideNotice();
        actions.innerHTML = '';

        const form = document.createElement('div');
        form.className = 'task-edit-form';
        form.setAttribute('data-testid', 'task-edit-form');

        const titleInput = document.createElement('input');
        titleInput.type = 'text';
        titleInput.className = 'task-edit-title';
        titleInput.setAttribute('data-testid', 'task-edit-title');
        titleInput.maxLength = 200;
        titleInput.value = task.title || '';

        const descInput = document.createElement('textarea');
        descInput.className = 'task-edit-description';
        descInput.setAttribute('data-testid', 'task-edit-description');
        descInput.maxLength = 1000;
        descInput.value = task.description || '';

        const saveBtn = document.createElement('button');
        saveBtn.type = 'button';
        saveBtn.className = 'task-mgmt-btn task-edit-save';
        saveBtn.setAttribute('data-testid', 'task-edit-save');
        saveBtn.textContent = 'حفظ';
        // Title + description ONLY: the reward is display-only on
        // this page (never editable, never serialized — contract in
        // test_miniapp_tasks_page.py).
        saveBtn.addEventListener('click', () => saveTaskEdit(task, {
            title: titleInput.value,
            description: descInput.value,
        }));

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'task-mgmt-btn task-edit-cancel';
        cancelBtn.setAttribute('data-testid', 'task-edit-cancel');
        cancelBtn.textContent = 'إلغاء';
        cancelBtn.addEventListener('click', () => {
            _haptic();
            _renderTasks(tasksCache);
        });

        form.appendChild(titleInput);
        form.appendChild(descInput);
        form.appendChild(saveBtn);
        form.appendChild(cancelBtn);
        actions.appendChild(form);
    }

    /**
     * JSON body for the owner edit — exactly the two editable fields
     * (title, description), escaped for JSON the same way _proofBody
     * escapes proof_ref.  The reward is display-only on this page and
     * is never part of any payload.
     */
    function _editBody(title, description) {
        const esc = (value) => String(value)
            .replace(/\\/g, '\\\\')
            .replace(/"/g, '\\"')
            .replace(/\n/g, '\\n')
            .replace(/\r/g, '\\r')
            .replace(/\t/g, '\\t');
        return '{"title":"' + esc(title)
            + '","description":"' + esc(description) + '"}';
    }

    /** PATCH this card's editable fields to the owner endpoint. */
    async function saveTaskEdit(task, fields) {
        const title = String(fields.title || '').trim();
        const description = String(fields.description || '').trim();
        if (!title || !description) {
            _showNotice('العنوان والوصف مطلوبان', 'error');
            return;
        }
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
            const response = await fetch(`/api/tasks/${task.id}/owner`, {
                method: 'PATCH',
                headers: headers,
                body: _editBody(title, description),
            });
            data = await _parse(response);
            ok = response.ok && data && data.ok === true;
        } catch (err) {
            ok = false;
        }
        busy = false;
        if (ok) {
            const updated = data.task || {};
            _replaceTask(Object.assign({}, task, {
                title: updated.title,
                description: updated.description,
                reward: updated.reward,
                reward_units: updated.reward_units,
                needs_review: data.needs_review === true,
            }));
            _showNotice(data.message || 'تم تحديث المهمة', 'success');
            return;
        }
        _showNotice(_messageFor(data), 'error');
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
     * Upload ONE screenshot as task evidence (MT-ADMIN-34) and return
     * the server-generated reference.
     *
     * multipart/form-data only — the file itself is sent, never a proof
     * payload.  The client never decides whether the image is valid: the
     * server sniffs the bytes and answers with its own Arabic message,
     * which is what this function surfaces when the upload fails.
     */
    async function _uploadScreenshot(task, fileInput, statusEl) {
        const payload = new FormData();
        payload.append('file', fileInput.files[0]);

        if (statusEl) {
            statusEl.hidden = false;
            statusEl.textContent = 'جارٍ رفع الصورة…';
        }

        let data = null;
        let response = null;
        try {
            response = await fetch(`/api/tasks/${task.id}/proof-image`, {
                method: 'POST',
                headers: _headers(),
                body: payload
            });
            data = await _parse(response);
        } catch (error) {
            if (statusEl) {
                statusEl.textContent = ERROR_MESSAGES.network;
            }
            throw new Error(ERROR_MESSAGES.network);
        }

        if (!response.ok || !data || data.ok !== true
            || typeof data.proof_ref !== 'string' || !data.proof_ref) {
            const message = _messageFor(data);
            if (statusEl) {
                statusEl.textContent = message;
            }
            throw new Error(message);
        }

        if (statusEl) {
            statusEl.textContent = 'تم رفع الصورة';
        }
        return data.proof_ref;
    }

    /**
     * Manual proof submission (MT-TASK-17): posts the bounded
     * proof_ref to the existing submit endpoint. Every outcome —
     * validation, waiting state, review decision — comes from the
     * server response; this function only renders it.
     *
     * When a screenshot was picked, it is uploaded FIRST to the
     * task-scoped evidence endpoint and the reference it returns is the
     * proof_ref the existing submit call carries.  A failed upload
     * aborts the submission — an empty proof is never sent.
     */
    async function submitProof(task, input, button, fileInput, statusEl) {
        if (busy) {
            return;
        }
        busy = true;
        _haptic();
        _hideNotice();
        if (button) {
            button.disabled = true;
        }

        stagedProofRef = '';
        if (fileInput && fileInput.files && fileInput.files[0]) {
            try {
                stagedProofRef = await _uploadScreenshot(task, fileInput, statusEl);
            } catch (error) {
                _showNotice(
                    error && typeof error.message === 'string' && error.message
                        ? error.message
                        : ERROR_MESSAGES.network,
                    'error'
                );
                if (button) {
                    button.disabled = false;
                }
                busy = false;
                return;
            }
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

        stagedProofRef = '';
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

    return {
        render,
        load,
        startTask,
        submitTask
    };
})();

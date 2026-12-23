"""
Mini App «إضافة مهمة ➕» — task-request UI escaping (XSS defense)
=================================================================

Security contract of ``miniapp/js/task-request.js``: server data may
never reach the DOM as markup.

Static audit
- every ``${...}`` interpolation in the file is either wrapped in
  ``_esc(...)`` or is on the explicit known-safe list (helpers that
  escape internally, literal blocks, selector/URL/textContent sinks)
- the status-chip ``label`` (whose fallback is the RAW server
  ``status``) is escaped at the injection point — defense-in-depth,
  independent of any backend constraint on the value
- dynamic text that has a dedicated node uses ``textContent``; no
  ``insertAdjacentHTML`` / ``document.write`` / ``eval`` exists

Runtime (node + stub DOM, same convention as
``test_miniapp_account_linking.py``; skipped cleanly when node is
missing — the static audit still runs everywhere)
- an XSS payload in ``status`` / ``title`` / ``reason`` renders as
  inert entity-encoded text: no executable tag, no broken markup
- normal values (Arabic labels, the four known status chips, plain
  titles/reasons) render exactly as before
- a server error message containing HTML is escaped too

Run:
    python3 -m pytest test_miniapp_task_request_ui.py -v
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TASK_REQUEST_JS = Path("miniapp/js/task-request.js")


def _src() -> str:
    return TASK_REQUEST_JS.read_text(encoding="utf-8")


def _fn_body(name: str) -> str:
    """Source of `function <name>(...) { ... }` (4-space-indented end)."""
    source = _src()
    start = source.index(f"function {name}(")
    end = source.index("\n    }", start)
    return source[start:end]


# Interpolations that are NOT wrapped in _esc() but are safe by
# construction. Anything else in the file must carry _esc(...) —
# new unescaped interpolations fail the audit until they are either
# escaped or consciously added here (a visible review decision).
_SAFE_INTERPOLATIONS = {
    "_cardStart('إضافة مهمة')",  # helper escapes its title argument
    "justSubmittedBlock",         # literal block — no server data, no ${}
    "chipClass",                  # built from _esc(r.status)
    "reason",                     # built only from _esc(…r.reason)
    "edit",                       # built only from _esc(r.request_id)
    "testid",                     # code-supplied selector, never server data
    "request.reason",             # assigned to textContent, never HTML
    "LIST_URL",                   # fetch URL, not an HTML sink
    "editRequestId",              # fetch URL, not an HTML sink
}


# ════════════════════════════════════════════════════════════════════
# Static audit
# ════════════════════════════════════════════════════════════════════


class TestStaticEscapingAudit:
    def test_every_interpolation_is_escaped_or_known_safe(self):
        bodies = re.findall(r"\$\{([^{}]*)\}", _src())
        assert bodies, (
            "no interpolations found — the audit pattern needs updating"
        )
        unescaped = [
            b for b in bodies
            if "_esc(" not in b and b not in _SAFE_INTERPOLATIONS
        ]
        assert unescaped == [], (
            f"interpolations reaching markup without _esc(): {unescaped}"
        )

    def test_status_label_fallback_is_escaped_at_injection(self):
        """`label` falls back to the RAW server status when the value
        is unknown — it must be escaped where it enters the markup."""
        source = _src()
        assert "${_esc(label)}" in source
        assert not re.search(r"\$\{\s*label\s*\}", source), \
            "raw ${label} interpolation found"
        # The lookup itself (and therefore the rendered text of the
        # four known statuses) is unchanged.
        assert "STATUS_LABELS[r.status] || r.status" in source

    def test_esc_helper_escapes_all_five_entities(self):
        body = _fn_body("_esc")
        for entity in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            assert entity in body, f"_esc() no longer emits {entity}"

    def test_card_start_escapes_its_title(self):
        assert "_esc(title)" in _fn_body("_cardStart")

    def test_message_renderer_escapes_its_argument(self):
        # _renderMessage receives server error messages.
        assert "_esc(message)" in _fn_body("_renderMessage")

    def test_just_submitted_block_contains_no_interpolation(self):
        match = re.search(
            r"const justSubmittedBlock = justSubmitted \? `(.*?)` :",
            _src(),
            re.DOTALL,
        )
        assert match, "justSubmittedBlock template not found"
        assert "${" not in match.group(1)

    def test_dynamic_text_uses_text_content_and_never_raw_sinks(self):
        source = _src()
        # The nodes that receive server/state text use textContent.
        assert "note.textContent" in source
        assert "box.textContent" in source
        # No alternative HTML-injection sinks anywhere in the file.
        assert "insertAdjacentHTML" not in source
        assert "document.write" not in source
        assert not re.search(r"\beval\s*\(", source)
        assert not re.search(r"new\s+Function\s*\(", source)


# ════════════════════════════════════════════════════════════════════
# Runtime — node harness with a stub DOM
# ════════════════════════════════════════════════════════════════════

# Evaluates the shipped task-request.js byte-for-byte, opens the
# dialog against a stubbed fetch, and prints the rendered HTML of the
# overlay and of the request list.
_HARNESS_JS = r"""
const fs = require('fs');
const vm = require('vm');

const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const nodes = new Map();
const state = { overlay: null, request: null };

function makeElement(tag) {
    return {
        tagName: tag,
        className: '',
        value: '',
        hidden: false,
        disabled: false,
        dataset: {},
        options: [],
        _on: Object.create(null),
        textContent: '',
        _attrs: Object.create(null),
        children: [],
        _html: '',
        setAttribute(name, value) { this._attrs[name] = String(value); },
        getAttribute(name) {
            return name in this._attrs ? this._attrs[name] : null;
        },
        appendChild(child) { this.children.push(child); return child; },
        set innerHTML(value) { this._html = String(value); },
        get innerHTML() { return this._html; },
        addEventListener(name, fn) { this._on[name] = fn; },
        remove() {},
        // Buttons the rendered list markup offers for published tasks.
        querySelectorAll() {
            const ids = [...this._html.matchAll(/data-request-id="([^"]*)"/g)];
            return ids.map((match) => {
                const button = makeElement('button');
                button.dataset.requestId = match[1];
                nodes.set('edit:' + match[1], button);
                return button;
            });
        },
        querySelector(sel) {
            if (!nodes.has(sel)) nodes.set(sel, makeElement('div'));
            return nodes.get(sel);
        }
    };
}

const ctx = {
    console,
    window: {},
    document: {
        createElement: makeElement,
        body: { appendChild(el) { state.overlay = el; } }
    },
    fetch: async (url, options) => {
        if (options && options.method) {
            state.request = {
                url, method: options.method, body: JSON.parse(options.body)
            };
        }
        return {
            ok: input.response.ok,
            json: async () => input.response.payload
        };
    }
};
const byId = (id) => nodes.get(`[data-testid="${id}"]`) || {};
vm.createContext(ctx);
vm.runInContext(
    input.src + '\n;globalThis.__taskreq = TaskRequestUI;',
    ctx
);

ctx.__taskreq.open().then(async () => {
    if (input.edit) {
        nodes.get('edit:' + input.edit)._on.click();
        byId('taskreq-title').value = 'عنوان جديد';
        state.disabled = [...nodes.keys()].filter((k) => nodes.get(k).disabled);
        state.editNote = byId('taskreq-editnote').textContent;
        await byId('taskreq-submit')._on.click();
    }
    const list = nodes.get('[data-testid="taskreq-list"]');
    process.stdout.write(JSON.stringify({
        overlayHtml: state.overlay ? state.overlay.innerHTML : '',
        listHtml: list ? list.innerHTML : '',
        request: state.request,
        disabled: state.disabled || [],
        shownNote: state.editNote || '',
        editNote: (nodes.get('[data-testid="taskreq-editnote"]') || {})
            .textContent || ''
    }));
}).catch((err) => {
    console.error(err && err.stack ? err.stack : String(err));
    process.exit(1);
});
"""


def _run(response: dict, edit: int | None = None) -> dict:
    """Execute the shipped task-request.js against a stubbed fetch."""
    if shutil.which("node") is None:
        pytest.skip("node is not available in this environment")
    payload = {"src": _src(), "response": response, "edit": edit}
    result = subprocess.run(
        ["node", "-e", _HARNESS_JS],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, (
        f"task-request.js failed to evaluate:\n{result.stderr}"
    )
    return json.loads(result.stdout)


def _ok_with(requests: list[dict]) -> dict:
    return {"ok": True, "payload": {"ok": True, "requests": requests}}


def _request(**overrides) -> dict:
    request = {
        "request_id": 1,
        "status": "pending",
        "title": "طلب عادي",
        "description": "وصف عادي للمهمة",
        "provider": "instagram",
        "action": "follow",
        "target_ref": "https://instagram.com/example",
        "reward": "0.5",
        "reward_units": 50_000_000,
        "reason": None,
        "task_id": None,
        "created_at": 0,
        "updated_at": 0,
    }
    request.update(overrides)
    return request


class TestRuntimeEscaping:
    def test_xss_payload_never_becomes_executable_markup(self):
        """Payloads in status (unknown → raw fallback), title and
        reason render entity-encoded; markup structure survives."""
        out = _run(_ok_with([
            _request(
                request_id=1,
                status='<img src=x onerror="alert(1)">',
                title="<script>alert(2)</script>",
                reason='"><svg onload=alert(3)>',
            ),
            _request(request_id=2, status="pending", title="طلب عادي"),
        ]))
        html = out["listHtml"]

        # No executable tag ever appears in the markup.
        assert "<img" not in html
        assert "<script" not in html
        assert "<svg" not in html

        # The payloads are present — as inert text.
        assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html
        assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html
        assert "&quot;&gt;&lt;svg onload=alert(3)&gt;" in html
        assert ">طلب عادي<" in html  # the clean item survived untouched

        # Markup is not broken: exactly two well-formed items.
        assert html.count('<div class="taskreq-item"') == 2
        assert html.count("</div>") == 2
        # The hostile status stayed inside its quoted attribute.
        assert 'data-status="&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"' \
            in html

        # The dialog itself still rendered (form + submit reachable).
        assert 'data-testid="taskreq-title"' in out["overlayHtml"]
        assert 'data-testid="taskreq-submit"' in out["overlayHtml"]

    def test_normal_values_render_exactly_as_before(self):
        """The four known status chips, plain titles and reasons are
        byte-identical after escaping (escaping is a no-op for them)."""
        out = _run(_ok_with([
            _request(request_id=1, status="pending"),
            _request(request_id=2, status="approved"),
            _request(request_id=3, status="rejected",
                     reason="عدم الالتزام بالوصف"),
            _request(request_id=4, status="changes_requested",
                     reason="عدّل الوصف ثم أعد الإرسال"),
        ]))
        html = out["listHtml"]

        assert ">⏳ قيد المراجعة<" in html
        assert ">✅ منشورة<" in html
        assert ">❌ مرفوضة<" in html
        assert ">✏️ تحتاج إلى تعديل<" in html
        assert ">طلب عادي<" in html
        assert "عدم الالتزام بالوصف" in html
        assert "عدّل الوصف ثم أعد الإرسال" in html
        # No entity-mangling of normal content.
        assert "&amp;" not in html
        assert html.count('<div class="taskreq-item"') == 4

        # edits-preflow: the changes_requested item prefills the note
        # through textContent (server reason appended as text).
        assert "عدّل الوصف ثم أعد الإرسال" in out["editNote"]

    def test_server_error_message_is_escaped(self):
        out = _run({
            "ok": False,
            "payload": {
                "ok": False,
                "error": "server_error",
                "message": "<b>انفجار</b> في الخادم",
            },
        })
        html = out["overlayHtml"]
        assert "&lt;b&gt;انفجار&lt;/b&gt; في الخادم" in html
        assert "<b>" not in html
        # The message card still rendered with its retry control.
        assert 'data-testid="taskreq-retry"' in html


# ════════════════════════════════════════════════════════════════════
# MT-TASK-28 (repeat_hours fix only): interval sent as strict integer
# ════════════════════════════════════════════════════════════════════


class TestRepeatIntervalsUI:
    def test_execution_plan_field_sits_next_to_reward_and_repeat(
        self,
    ):
        """The «إجمالي عدد التنفيذات» input lives between the reward
        field and the repeat policy, with its hash glyph and hint."""
        source = _src()
        reward_at = source.index('data-testid="taskreq-reward"')
        field_at = source.index(
            'data-testid="taskreq-max-executions-field"'
        )
        input_at = source.index('data-testid="taskreq-max-executions"')
        repeat_at = source.index('data-testid="taskreq-repeat-policy"')
        assert reward_at < field_at < input_at < repeat_at
        assert "إجمالي عدد التنفيذات" in source
        # hash glyph (lucide-style strokes), static markup only
        assert 'class="taskreq-label-icon"' in source
        assert 'x1="4" x2="20" y1="9" y2="9"' in source
        assert 'data-testid="taskreq-max-executions-hint"' in source
        assert 'inputmode="numeric"' in source

    def test_execution_plan_payload_is_validated_and_optional(self):
        """Empty = omitted (legacy unlimited); a filled value must be
        a positive integer within the server ceiling before send."""
        body = _fn_body("_submit")
        assert "_field('taskreq-max-executions')" in body
        assert "payload.max_executions = Number(maxExecRaw)" in body
        assert "/^[1-9][0-9]{0,6}$/" in body
        assert "Number(maxExecRaw) > 1000000" in body
        assert "_formError('إجمالي عدد التنفيذات يجب أن يكون" in body
        # the key is only added inside the non-empty branch
        assert "if (maxExecRaw !== '')" in body

    def test_execution_plan_field_is_cleared_and_prefilled(self):
        source = _src()
        clear_body = _fn_body("_clearForm")
        assert "_setField('taskreq-max-executions', '')" in clear_body
        edit_body = _fn_body("_applyEditMode")
        assert "request.max_executions" in edit_body
        assert "String(request.max_executions)" in edit_body

    def test_interval_is_sent_only_when_repeatable(self):
        """repeatable sends a strict integer after a client-side
        allow-list check; one_time never carries repeat_hours."""
        body = _fn_body("_submit")
        assert "repeat_policy === 'repeatable'" in body
        assert "Number(_field('taskreq-repeat-hours'))" in body
        assert "payload.repeat_hours = hours" in body
        assert "Number.isInteger(hours)" in body
        assert "![1, 3, 6, 12, 24].includes(hours)" in body
        assert "_formError('اختر فاصل تكرار صالحًا.')" in body


class TestEditingAPublishedTask:
    """An approved request with a live task offers an edit that goes
    back to review; only title, description and target are open."""

    PUBLISHED = dict(
        request_id=7, status="approved", task_id=31, repeat_policy="repeatable",
        repeat_hours=6, max_executions=10,
    )

    def test_edit_is_offered_only_on_published_requests(self):
        html = _run(_ok_with([
            _request(**self.PUBLISHED),
            _request(request_id=8, status="pending", task_id=32),
            _request(request_id=9, status="rejected"),
        ]))["listHtml"]
        assert html.count('data-testid="taskreq-edit-published"') == 1
        assert 'data-request-id="7"' in html
        assert ">⏳ التعديل قيد المراجعة<" in html

    def test_rejected_edit_is_explained_on_the_live_task(self):
        html = _run(_ok_with([
            _request(**self.PUBLISHED, reason="الرابط لا يعمل"),
        ]))["listHtml"]
        assert ">رُفض التعديل: الرابط لا يعمل<" in html
        assert ">✅ منشورة<" in html

    def test_edit_patches_the_same_request_with_funded_fields_locked(self):
        out = _run(_ok_with([_request(**self.PUBLISHED)]), edit=7)
        assert out["request"]["method"] == "PATCH"
        assert out["request"]["url"] == "/api/task-requests/7"
        body = out["request"]["body"]
        assert body["title"] == "عنوان جديد"
        # The stored plan is prefilled, never reset to the defaults.
        assert body["repeat_policy"] == "repeatable"
        assert body["repeat_hours"] == 6
        assert body["max_executions"] == 10
        assert {re.search(r'"(.*)"', k).group(1) for k in out["disabled"]} >= {
            "taskreq-provider", "taskreq-action", "taskreq-reward",
            "taskreq-max-executions", "taskreq-repeat-policy",
            "taskreq-repeat-hours",
        }
        assert "تتوقف المهمة" in out["shownNote"]

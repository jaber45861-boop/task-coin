"""
Owner management controls — behavioral UI test (real tasks.js in Node)
=======================================================================

EXECUTES the shipped ``miniapp/js/tasks.js`` inside Node with a
purpose-built DOM shim, a recording ``fetch`` and a scripted
``window.confirm``, then drives the actual buttons the owner sees:

  - owner card renders edit / pause / archive / delete controls
  - non-owner card renders none of them
  - paused owner card offers resume instead of pause
  - pause click  → POST /api/tasks/<id>/pause  → control flips
  - archive click (confirmed)   → POST .../archive {confirm:true} →
    the task leaves the list
  - delete click (declined)     → NO request, task stays
  - delete click (confirmed)    → POST .../delete {confirm:true} →
    the task leaves the list
  - modify opens the inline form; save PATCHes /owner and the card
    shows the server-confirmed title; cancel restores the card

No network, no Telegram, no database: every response is stubbed
in-process.  Requires ``node`` on PATH (skips with a clear reason).

Run:
    python3 -m pytest test_owner_mgmt_ui.py -v
"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

_TASKS_JS = Path(__file__).resolve().parent / "miniapp" / "js" / "tasks.js"

# ── The harness ─────────────────────────────────────────────────────
# Implements exactly the surface tasks.js touches for the owner flows:
# createElement / appendChild / addEventListener+click / setAttribute /
# textContent / value / className / hidden / disabled / classList /
# innerHTML (clears children, like a real element) / a data-testid
# querySelector over innerHTML.
_HARNESS = r"""
'use strict';
const fs = require('fs');

const TASKS_JS = fs.readFileSync(process.argv[2], 'utf8');

function makeEl(tag) {
    const el = {
        tagName: tag,
        className: '',
        textContent: '',
        hidden: false,
        disabled: false,
        value: '',
        type: '',
        min: '',
        step: '',
        maxLength: 0,
        _children: [],
        _attrs: {},
        _inner: '',
        _selectors: {},
        _listeners: {},
        setAttribute(k, v) { this._attrs[k] = String(v); },
        getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; },
        addEventListener(type, fn) {
            if (!this._listeners[type]) this._listeners[type] = [];
            this._listeners[type].push(fn);
        },
        click() {
            for (const fn of this._listeners['click'] || []) fn({ target: this });
        },
        appendChild(child) { this._children.push(child); return child; },
        querySelector(sel) {
            const m = /\[data-testid="([^"]+)"\]/.exec(sel);
            if (!m) return null;
            const id = m[1];
            if (!(id in this._selectors)) {
                this._selectors[id] = this._inner.includes(
                    'data-testid="' + id + '"'
                ) ? makeEl('stub') : null;
                if (this._selectors[id]) {
                    this._selectors[id].setAttribute('data-testid', id);
                }
            }
            return this._selectors[id];
        },
        classList: {
            add() {}, remove() {}, contains() { return false; },
        },
    };
    Object.defineProperty(el, 'innerHTML', {
        get() { return this._inner; },
        set(value) {
            this._inner = String(value);
            this._selectors = {};
            this._children = [];
        },
    });
    return el;
}

function collect(node, testid, out) {
    if (node.getAttribute && node.getAttribute('data-testid') === testid) {
        out.push(node);
    }
    for (const child of node._children || []) collect(child, testid, out);
    for (const key of Object.keys(node._selectors || {})) {
        const stub = node._selectors[key];
        if (stub) collect(stub, testid, out);
    }
}

async function settle(rounds) {
    for (let i = 0; i < (rounds || 12); i++) {
        await new Promise((resolve) => setImmediate(resolve));
    }
}

/**
 * Fresh module instance + page for ONE scenario.
 * Returns { page, calls, setConfirm, run } where run(fn) executes an
 * async step with settling afterwards.
 */
async function boot(tasksPayload) {
    const calls = [];
    let confirmResult = true;
    const state = { tasks: tasksPayload };

    globalThis.document = { createElement: (tag) => makeEl(tag) };
    globalThis.window = {
        confirm: () => confirmResult,
    };
    globalThis.TelegramApp = { getInitData: () => 'stub-init-data' };
    globalThis.fetch = async (url, opts) => {
        opts = opts || {};
        calls.push({
            url: url,
            method: opts.method || 'GET',
            body: opts.body || null,
        });
        if (url === '/api/tasks') {
            return {
                ok: true,
                json: async () => ({ ok: true, tasks: state.tasks }),
            };
        }
        let payload = { ok: true };
        if (url.endsWith('/pause')) {
            payload = { ok: true, paused: true, message: 'تم إيقاف المهمة مؤقتاً' };
        } else if (url.endsWith('/resume')) {
            payload = { ok: true, paused: false, message: 'تم استئناف المهمة' };
        } else if (url.endsWith('/archive')) {
            payload = { ok: true, archived: true, message: 'تم أرشفة المهمة' };
        } else if (url.endsWith('/delete')) {
            payload = { ok: true, deleted: true, message: 'تم حذف المهمة نهائياً' };
        } else if (opts.method === 'PATCH' && url.endsWith('/owner')) {
            const sent = JSON.parse(opts.body || '{}');
            payload = {
                ok: true,
                message: 'تم تحديث المهمة بنجاح',
                task: {
                    id: 1,
                    title: sent.title,
                    description: sent.description,
                    reward: sent.reward !== undefined ? sent.reward : 1,
                    reward_units: null,
                },
            };
        }
        return { ok: true, json: async () => payload };
    };

    const scoped = TASKS_JS + '\n;globalThis.__Tasks = Tasks;\n';
    eval(scoped);
    const page = globalThis.__Tasks.render();
    await settle();
    return {
        page,
        calls,
        setConfirm(value) { confirmResult = value; },
        async run(fn) {
            const result = fn();
            if (result && typeof result.then === 'function') await result;
            await settle();
        },
    };
}

function findPage(page, testid) {
    const out = [];
    collect(page, testid, out);
    return out[0] || null;
}

function cardFor(page) {
    const cards = [];
    collect(page, 'task-card', cards);
    return cards[0] || null;
}

function actionTestids(page) {
    const card = cardFor(page);
    if (!card) return [];
    const actions = card.querySelector('[data-testid="task-actions"]');
    const out = [];
    if (actions) collect(actions, 'x', out); // no-op walk
    // Walk the actions subtree collecting every testid present.
    const ids = [];
    const walk = (node) => {
        if (node.getAttribute && node.getAttribute('data-testid')) {
            ids.push(node.getAttribute('data-testid'));
        }
        for (const child of node._children || []) walk(child);
        for (const key of Object.keys(node._selectors || {})) {
            if (node._selectors[key]) walk(node._selectors[key]);
        }
    };
    if (actions) walk(actions);
    return ids;
}

const OWNER_TASK = {
    id: 1, title: 'مهمة الاختبار', description: 'وصف الاختبار',
    type: 'deterministic', reward: 1, reward_units: null,
    status: 'available', is_owner: true, paused: false,
};

async function main() {
    const results = {};

    // 1. owner sees every control; non-owner sees none
    {
        const b = await boot([OWNER_TASK]);
        results.ownerIds = actionTestids(b.page);
    }
    {
        const b = await boot([
            Object.assign({}, OWNER_TASK, { id: 2, is_owner: false }),
        ]);
        results.nonOwnerIds = actionTestids(b.page);
    }
    // 2. paused owner gets resume, not pause
    {
        const b = await boot([
            Object.assign({}, OWNER_TASK, { paused: true }),
        ]);
        results.pausedIds = actionTestids(b.page);
    }

    // 3. pause click → POST /pause → control flips to resume
    {
        const b = await boot([OWNER_TASK]);
        const pause = findPage(b.page, 'task-mgmt-pause');
        await b.run(() => pause.click());
        results.pause = {
            calls: b.calls.filter((c) => c.method === 'POST'),
            idsAfter: actionTestids(b.page),
        };
    }

    // 4. archive confirmed → POST /archive {confirm:true} → gone
    {
        const b = await boot([OWNER_TASK]);
        b.setConfirm(true);
        const archive = findPage(b.page, 'task-mgmt-archive');
        await b.run(() => archive.click());
        results.archiveConfirmed = {
            calls: b.calls.filter((c) => c.method === 'POST'),
            cards: (function () {
                const cards = [];
                collect(b.page, 'task-card', cards);
                return cards.length;
            })(),
        };
    }

    // 5. delete declined → no request, task stays
    {
        const b = await boot([OWNER_TASK]);
        b.setConfirm(false);
        const del = findPage(b.page, 'task-mgmt-delete');
        await b.run(() => del.click());
        results.deleteDeclined = {
            postCalls: b.calls.filter((c) => c.method === 'POST'),
            cards: (function () {
                const cards = [];
                collect(b.page, 'task-card', cards);
                return cards.length;
            })(),
        };
    }

    // 6. delete confirmed → POST /delete {confirm:true} → gone
    {
        const b = await boot([OWNER_TASK]);
        b.setConfirm(true);
        const del = findPage(b.page, 'task-mgmt-delete');
        await b.run(() => del.click());
        results.deleteConfirmed = {
            calls: b.calls.filter((c) => c.method === 'POST'),
            cards: (function () {
                const cards = [];
                collect(b.page, 'task-card', cards);
                return cards.length;
            })(),
        };
    }

    // 7. modify → form → save PATCHes /owner → card shows new title
    {
        const b = await boot([OWNER_TASK]);
        const modify = findPage(b.page, 'task-mgmt-modify');
        await b.run(() => modify.click());
        const form = findPage(b.page, 'task-edit-form');
        const titleInput = findPage(b.page, 'task-edit-title');
        const save = findPage(b.page, 'task-edit-save');
        const prefilled = titleInput ? titleInput.value : null;
        if (titleInput) titleInput.value = 'عنوان محدث';
        await b.run(() => save.click());
        const card = cardFor(b.page);
        const titleEl = card
            ? card.querySelector('[data-testid="task-title"]') : null;
        results.modifySave = {
            formOpened: !!form,
            prefilled: prefilled,
            patchCalls: b.calls.filter((c) => c.method === 'PATCH'),
            titleAfter: titleEl ? titleEl.textContent : null,
            formGone: !findPage(b.page, 'task-edit-form'),
        };
    }

    // 8. modify → cancel → original card restored
    {
        const b = await boot([OWNER_TASK]);
        const modify = findPage(b.page, 'task-mgmt-modify');
        await b.run(() => modify.click());
        const cancel = findPage(b.page, 'task-edit-cancel');
        await b.run(() => cancel.click());
        results.modifyCancel = {
            patchCalls: b.calls.filter((c) => c.method === 'PATCH'),
            formGone: !findPage(b.page, 'task-edit-form'),
            idsAfter: actionTestids(b.page),
        };
    }

    // 9. network failure on pause → notice shown, control unchanged
    {
        const b = await boot([OWNER_TASK]);
        globalThis.fetch = async (url, opts) => {
            b.calls.push({ url: url, method: (opts || {}).method || 'GET' });
            if (url === '/api/tasks') {
                return {
                    ok: true,
                    json: async () => ({ ok: true, tasks: [OWNER_TASK] }),
                };
            }
            throw new Error('network down');
        };
        const pause = findPage(b.page, 'task-mgmt-pause');
        await b.run(() => pause.click());
        const notice = findPage(b.page, 'tasks-notice');
        results.networkFailure = {
            noticeText: notice ? notice.textContent : null,
            idsAfter: actionTestids(b.page),
        };
    }

    process.stdout.write(JSON.stringify(results));
}

main().catch((error) => {
    process.stderr.write(String((error && error.stack) || error));
    process.exit(1);
});
"""


@pytest.fixture(scope="module")
def results():
    """Run the real tasks.js through the Node harness once."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the UI harness")
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        harness_path = Path(tmp) / "harness.js"
        harness_path.write_text(_HARNESS, encoding="utf-8")
        proc = subprocess.run(
            [node, str(harness_path), str(_TASKS_JS)],
            capture_output=True, text=True, timeout=60,
        )
    assert proc.returncode == 0, f"harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout)


class TestOwnerControlsRender:
    def test_owner_sees_all_four_controls(self, results):
        ids = results["ownerIds"]
        for expected in (
            "task-owner-badge",
            "task-mgmt-modify",
            "task-mgmt-pause",
            "task-mgmt-archive",
            "task-mgmt-delete",
        ):
            assert expected in ids, f"owner card missing {expected}: {ids}"

    def test_non_owner_sees_no_controls(self, results):
        ids = results["nonOwnerIds"]
        assert "task-owner-badge" not in ids
        for banned in (
            "task-mgmt-modify",
            "task-mgmt-pause",
            "task-mgmt-resume",
            "task-mgmt-archive",
            "task-mgmt-delete",
        ):
            assert banned not in ids, f"non-owner got {banned}: {ids}"
        assert "task-start" in ids

    def test_paused_task_offers_resume_instead_of_pause(self, results):
        ids = results["pausedIds"]
        assert "task-mgmt-resume" in ids
        assert "task-mgmt-pause" not in ids
        # the rest of the controls stay available
        assert "task-mgmt-modify" in ids
        assert "task-mgmt-delete" in ids


class TestOwnerControlFlows:
    def test_pause_posts_and_flips_control(self, results):
        pause = results["pause"]
        urls = [(c["url"], c["method"]) for c in pause["calls"]]
        assert ("/api/tasks/1/pause", "POST") in urls, urls
        ids = pause["idsAfter"]
        assert "task-mgmt-resume" in ids, ids
        assert "task-mgmt-pause" not in ids, ids

    def test_archive_confirmed_posts_and_removes_task(self, results):
        arc = results["archiveConfirmed"]
        urls = [(c["url"], c["method"]) for c in arc["calls"]]
        assert ("/api/tasks/1/archive", "POST") in urls, urls
        call = next(c for c in arc["calls"] if c["url"].endswith("/archive"))
        assert json.loads(call["body"]) == {"confirm": True}
        assert arc["cards"] == 0

    def test_delete_declined_sends_nothing(self, results):
        dec = results["deleteDeclined"]
        assert dec["postCalls"] == [], dec["postCalls"]
        assert dec["cards"] == 1

    def test_delete_confirmed_posts_and_removes_task(self, results):
        conf = results["deleteConfirmed"]
        urls = [(c["url"], c["method"]) for c in conf["calls"]]
        assert ("/api/tasks/1/delete", "POST") in urls, urls
        call = next(c for c in conf["calls"] if c["url"].endswith("/delete"))
        assert json.loads(call["body"]) == {"confirm": True}
        assert conf["cards"] == 0

    def test_modify_save_patches_and_updates_card(self, results):
        mod = results["modifySave"]
        assert mod["formOpened"] is True
        assert mod["prefilled"] == "مهمة الاختبار"
        assert len(mod["patchCalls"]) == 1
        patch = mod["patchCalls"][0]
        assert patch["url"] == "/api/tasks/1/owner"
        body = json.loads(patch["body"])
        assert body["title"] == "عنوان محدث"
        assert body["description"] == "وصف الاختبار"
        # the reward is display-only on this page — never serialized
        assert "reward" not in body, body
        assert mod["titleAfter"] == "عنوان محدث"
        assert mod["formGone"] is True

    def test_modify_cancel_restores_card_without_calls(self, results):
        cancel = results["modifyCancel"]
        assert cancel["patchCalls"] == []
        assert cancel["formGone"] is True
        assert "task-mgmt-modify" in cancel["idsAfter"]
        assert "task-start" in cancel["idsAfter"]

    def test_network_failure_keeps_control_and_shows_notice(self, results):
        net = results["networkFailure"]
        assert net["noticeText"], "an error notice must surface"
        # the control is still offered — the state did not flip
        assert "task-mgmt-pause" in net["idsAfter"], net["idsAfter"]
        assert "task-mgmt-resume" not in net["idsAfter"], net["idsAfter"]

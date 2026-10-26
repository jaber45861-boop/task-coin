"""
Owner task edit button — behavioral UI test (real tasks.js in Node)
====================================================================
EXECUTES the real ``miniapp/js/tasks.js`` inside Node with a minimal
DOM shim and a stubbed ``fetch``, then inspects the element tree the
page actually built AND simulates real user clicks:

  - an owner task (``is_owner: true``) renders the «تعديل» management
    button inside the card's ``task-actions`` (it must be IN the DOM)
  - a non-owner / legacy task renders NO management button
  - clicking «تعديل» opens the edit dialog prefilled with the task's
    current title / description / reward
  - saving PATCHes ``/api/tasks/<id>/owner`` and, on success, closes
    the dialog, re-renders the card with the new title and shows the
    success notice
  - a rejected PATCH (403 not_owner / balance / 500 / network) keeps
    the dialog open and shows the server's Arabic message inside it

No network, no Telegram, no database: the API response is stubbed
in-process.  Requires ``node`` on PATH (skips when absent).

Run:
    python3 -m pytest test_owner_task_edit_ui.py -v
"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

_TASKS_JS = Path(__file__).resolve().parent / "miniapp" / "js" / "tasks.js"

_HARNESS = r"""
'use strict';
const fs = require('fs');
const TASKS_JS = fs.readFileSync(process.argv[2], 'utf8');
const SCENARIO = JSON.parse(process.argv[3]);

function makeEl(tag) {
    const el = {
        tagName: tag, className: '', textContent: '', hidden: false,
        disabled: false, value: '',
        classList: { add() {}, remove() {}, contains() { return false; } },
        _children: [], _attrs: {}, _inner: '', _selectors: {}, _handlers: {},
        setAttribute(k, v) { this._attrs[k] = String(v); },
        getAttribute(k) { return this._attrs[k] ?? null; },
        addEventListener(type, fn) {
            (this._handlers[type] = this._handlers[type] || []).push(fn);
        },
        click() { for (const fn of this._handlers['click'] || []) fn({}); },
        appendChild(child) { this._children.push(child); return child; },
        remove() { this._removed = true; },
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
    };
    Object.defineProperty(el, 'innerHTML', {
        get() { return this._inner; },
        set(v) { this._inner = String(v); this._selectors = {}; },
    });
    return el;
}

function collect(node, testid, out) {
    if (node.getAttribute && node.getAttribute('data-testid') === testid) {
        out.push(node);
    }
    for (const child of node._children || []) collect(child, testid, out);
}

function allTestIds(node, out) {
    if (!node) return out;
    const tid = node.getAttribute ? node.getAttribute('data-testid') : null;
    if (tid) out.push(tid);
    for (const child of node._children || []) allTestIds(child, out);
    return out;
}

function findById(node, testid) {
    if (node.getAttribute && node.getAttribute('data-testid') === testid) {
        return node;
    }
    for (const child of node._children || []) {
        const hit = findById(child, testid);
        if (hit) return hit;
    }
    return null;
}

const bodyChildren = [];
const document = {
    createElement: (t) => makeEl(t),
    body: { appendChild(child) { bodyChildren.push(child); return child; } },
};
globalThis.document = document;
globalThis.window = {};
globalThis.TelegramApp = { getInitData: () => 'stub-init-data' };

const task = SCENARIO.task;
const saveResponse = SCENARIO.saveResponse;
const calls = [];
globalThis.fetch = async (url, options) => {
    calls.push({ url: String(url), method: (options && options.method) || 'GET' });
    if (String(url).endsWith('/api/tasks') && (!options || !options.method)) {
        return { ok: true, json: async () => ({ ok: true, tasks: [task] }) };
    }
    if (String(url).endsWith('/owner')) {
        const resp = saveResponse || { ok: true, status: 200 };
        return {
            ok: resp.ok !== false,
            status: resp.status || 200,
            json: async () => ({
                ok: resp.ok !== false,
                message: resp.message || 'تم تعديل المهمة بنجاح',
                task: resp.task,
            }),
        };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
};

eval(TASKS_JS + '\n;globalThis.__Tasks = Tasks;');
const page = globalThis.__Tasks.render();

setTimeout(() => {
    const cards = [];
    const list = page.querySelector('[data-testid="tasks-list"]');
    if (list) collect(list, 'task-card', cards);
    const out = { calls: [], dialogOpen: false };
    const actions = cards.length ? cards[0].querySelector(
        '[data-testid="task-actions"]'
    ) : null;
    out.cardTestIds = allTestIds(actions, []);
    out.cardTitles = cards.map((c) => {
        const t = c.querySelector('[data-testid="task-title"]');
        return t ? t.textContent : null;
    });

    if (SCENARIO.clickModify && actions) {
        const modifyBtn = findById(actions, 'task-mgmt-modify');
        if (!modifyBtn) {
            process.stdout.write(JSON.stringify(out));
            return;
        }
        modifyBtn.click();
        setTimeout(() => {
            const overlay = bodyChildren[bodyChildren.length - 1];
            out.dialogOpen = bodyChildren.length > 0;
            if (!overlay) {
                process.stdout.write(JSON.stringify(out));
                return;
            }
            out.dialogHasTitle = overlay._inner.includes(
                'value="' + SCENARIO.task.title + '"'
            );
            out.dialogHasDescription = overlay._inner.includes(
                SCENARIO.task.description
            );
            out.dialogHasReward = overlay._inner.includes(
                'value="' + (function () {
                    const u = SCENARIO.task.reward_units != null
                        ? SCENARIO.task.reward_units
                        : SCENARIO.task.reward * 100000000;
                    const s = 100000000;
                    return Math.floor(u / s) + '.' +
                        String(u % s).padStart(8, '0');
                })() + '"'
            );
            const title = overlay.querySelector('[data-testid="taskedit-title"]');
            const desc = overlay.querySelector('[data-testid="taskedit-desc"]');
            const reward = overlay.querySelector('[data-testid="taskedit-reward"]');
            if (SCENARIO.newTitle !== undefined) title.value = SCENARIO.newTitle;
            if (SCENARIO.newDesc !== undefined) desc.value = SCENARIO.newDesc;
            if (SCENARIO.newReward !== undefined) {
                reward.value = String(SCENARIO.newReward);
            }
            const save = overlay.querySelector('[data-testid="taskedit-save"]');
            save.click();
            setTimeout(() => {
                out.calls = calls;
                out.dialogClosed = overlay._removed === true;
                const notice = page.querySelector('[data-testid="tasks-notice"]');
                out.noticeText = notice ? notice.textContent : null;
                const err = overlay.querySelector('[data-testid="taskedit-error"]');
                out.dialogErrorShown = !!err && !err.hidden;
                out.dialogErrorText = out.dialogErrorShown ? err.textContent : null;
                const cards2 = [];
                if (list) collect(list, 'task-card', cards2);
                out.cardTitles = cards2.map((c) => {
                    const t = c.querySelector('[data-testid="task-title"]');
                    return t ? t.textContent : null;
                });
                process.stdout.write(JSON.stringify(out));
            }, 40);
        }, 40);
    } else {
        out.calls = calls;
        process.stdout.write(JSON.stringify(out));
    }
}, 60);
"""


@pytest.fixture(scope="module")
def node():
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node is required to execute the UI harness")
    return node_bin


def _run_harness(node, tmp_path, task, **scenario_kwargs):
    scenario = {"task": task, **scenario_kwargs}
    target = tmp_path / "harness.js"
    target.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(target), str(_TASKS_JS), json.dumps(scenario)],
        capture_output=True,
        text=True, timeout=60,
    )
    assert proc.returncode == 0, f"harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _owner_task(**overrides):
    task = {
        "id": 7,
        "title": "مهمة اختبار",
        "description": "وصف المهمة الحالي",
        "type": "deterministic",
        "reward": 2,
        "reward_units": 200000000,
        "status": "available",
        "is_owner": True,
    }
    task.update(overrides)
    return task


class TestModifyButtonRendering:
    def test_owner_task_shows_modify_button_in_dom(self, node, tmp_path):
        out = _run_harness(node, tmp_path, _owner_task())
        assert "task-mgmt-modify" in out["cardTestIds"]

    def test_non_owner_has_no_management_buttons(self, node, tmp_path):
        out = _run_harness(node, tmp_path, _owner_task(id=8, is_owner=False))
        assert "task-mgmt-modify" not in out["cardTestIds"]
        assert "task-mgmt-pause" not in out["cardTestIds"]

    def test_legacy_task_without_field_has_no_management_buttons(self, node, tmp_path):
        task = _owner_task(id=9)
        del task["is_owner"]
        out = _run_harness(node, tmp_path, task)
        assert "task-mgmt-modify" not in out["cardTestIds"]


class TestEditDialogFlow:
    def test_modify_opens_prefilled_dialog_and_save_updates_card(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path, _owner_task(),
            clickModify=True,
            newTitle="عنوان معدل",
            newDesc="وصف معدل",
            newReward=3,
            saveResponse={
                "ok": True,
                "message": "تم تعديل المهمة بنجاح",
                "task": {"id": 7, "title": "عنوان معدل", "description": "وصف معدل",
                         "reward": 3, "type": "deterministic", "paused": False,
                         "archived_at": None},
            },
        )
        assert out["dialogOpen"] is True
        assert out["dialogHasTitle"] is True
        assert out["dialogHasDescription"] is True
        assert out["dialogHasReward"] is True
        # PATCH to the owner endpoint was actually issued.
        patch = [c for c in out["calls"] if c["method"] == "PATCH"]
        assert patch and patch[0]["url"] == "/api/tasks/7/owner"
        assert out["dialogClosed"] is True
        assert "عنوان معدل" in (out["cardTitles"] or [])
        assert out["noticeText"] == "تم تعديل المهمة بنجاح"

    def test_rejected_patch_keeps_dialog_open_and_shows_error(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path, _owner_task(),
            clickModify=True,
            newTitle="محاولة غير مخولة",
            newDesc="وصف",
            newReward=2,
            saveResponse={
                "ok": False,
                "status": 403,
                "message": "أنت لست صاحب هذه المهمة",
            },
        )
        assert out["dialogOpen"] is True
        assert out["dialogClosed"] is not True
        assert out["dialogErrorShown"] is True
        assert out["dialogErrorText"] == "أنت لست صاحب هذه المهمة"


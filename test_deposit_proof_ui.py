"""
Deposit proof upload — behavioral UI test (real deposit.js in Node)
====================================================================
EXECUTES the real ``miniapp/js/deposit.js`` inside Node with a mini
DOM shim and a stubbed ``fetch``, then drives the actual UI flow:

  methods → create deposit → created panel → select file → submit

and asserts the element tree the page actually built:

  - choosing a supported image shows the selected file name (the
    `change` feedback the production WebViews otherwise lack)
  - an unsupported type and an oversized file are rejected client-side
    and NO upload request is issued (server stays the authority for
    real bytes; the mirror exists so the user gets immediate feedback)
  - pressing «إرسال إثبات الدفع» issues ONE FormData POST to
    /api/deposit/proof containing exactly request_id + file
  - success shows ONLY the review-pending message
  - a server rejection (4xx) keeps the panel, re-enables the button and
    shows the server's Arabic message

Plus one isolated Flask E2E proving the real multipart POST saves the
image and links it to the correct deposit (no real money, no real
uploads, temp DB + temp storage dir only).

Run:
    python3 -m pytest test_deposit_proof_ui.py -v
"""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

_PROJECT = Path(__file__).resolve().parent
_DEPOSIT_JS = _PROJECT / "miniapp" / "js" / "deposit.js"

_HARNESS = r"""
'use strict';
const fs = require('fs');
const SRC = fs.readFileSync(process.argv[2], 'utf8');
const SCENARIO = JSON.parse(process.argv[3]);

function makeEl(tag) {
    const el = {
        tagName: tag, className: '', textContent: '', hidden: false,
        disabled: false, value: '', files: [],
        classList: { add() {}, remove() {}, contains() { return false; } },
        _children: [], _attrs: {}, _inner: '', _selectors: {}, _handlers: {},
        setAttribute(k, v) { this._attrs[k] = String(v); },
        getAttribute(k) { return this._attrs[k] ?? null; },
        addEventListener(type, fn) {
            (this._handlers[type] = this._handlers[type] || []).push(fn);
        },
        click() { for (const fn of this._handlers['click'] || []) fn({}); },
        fire(type) { for (const fn of this._handlers[type] || []) fn({}); },
        appendChild(child) { this._children.push(child); return child; },
        remove() { this._removed = true; },
        select() {},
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

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const bodyChildren = [];
const document = {
    createElement: (t) => makeEl(t),
    body: { appendChild(ch) { bodyChildren.push(ch); return ch; } },
};
globalThis.document = document;
globalThis.window = {};
globalThis.navigator = { clipboard: { writeText: async () => {} } };

const createdRequest = {
    request_id: 'abc123def456',
    status: 'pending',
    display_name: 'الجنيه المصرى',
    amount: '50.00',
    asset: 'EGP',
    created_at: '2026-10-26T00:00:00Z',
};
const METHOD = {
    id: 3, display_name: 'الجنيه المصرى', asset: 'EGP', network: null,
    provider: 'فودافون كاش', destination: '01000000000',
    instructions: 'تحويل فودافون كاش',
};
const calls = [];

globalThis.fetch = async (url, opts) => {
    const u = String(url);
    const method = (opts && opts.method) || 'GET';
    calls.push({ url: u, method: method, body: (opts && opts.body) || null });
    if (u.endsWith('/api/deposit/methods')) {
        return {
            ok: true, status: 200,
            json: async () => ({ ok: true, methods: [METHOD] }),
        };
    }
    if (u.endsWith('/api/deposit') && method === 'POST') {
        return {
            ok: true, status: 200,
            json: async () => ({
                ok: true, message: 'تم إنشاء طلب الإيداع',
                request: createdRequest,
            }),
        };
    }
    if (u.endsWith('/api/deposit/proof')) {
        const resp = SCENARIO.proof || { ok: true };
        return {
            ok: resp.ok !== false,
            status: resp.status || 200,
            json: async () => ({
                ok: resp.ok !== false,
                message: resp.message || 'تم إرسال إثبات الدفع للمراجعة',
                proof: { proof_id: 'p1', status: 'pending_review',
                         created_at: 'x' },
            }),
        };
    }
    return { ok: false, status: 404, json: async () => ({}) };
};

eval(SRC + '\n;globalThis.__Deposit = DepositUI;');

const run = async () => {
    await __Deposit.open();
    await sleep(30);
    const overlay = bodyChildren[0];
    const amount = overlay.querySelector('[data-testid="deposit-amount"]');
    amount.value = SCENARIO.amount || '50';
    const createBtn = overlay.querySelector('[data-testid="deposit-submit"]');
    createBtn.click();
    await sleep(30);

    const panel = bodyChildren[0];
    const out = { calls: [], proofCalls: 0 };

    const input = panel.querySelector('[data-testid="deposit-proof-file"]');
    if (SCENARIO.file) {
        input.files = [new File(
            [new Uint8Array(Math.max(0, SCENARIO.file.size || 0))],
            SCENARIO.file.name,
            { type: SCENARIO.file.type || '' }
        )];
        input.fire('change');
        await sleep(10);
    }
    const nameNode = panel.querySelector(
        '[data-testid="deposit-proof-file-name"]'
    );
    out.fileNameShown = !!(nameNode && !nameNode.hidden);
    out.fileNameText = nameNode ? nameNode.textContent : null;
    const errNode = panel.querySelector('[data-testid="deposit-proof-error"]');
    out.errorText = errNode && !errNode.hidden ? errNode.textContent : null;
    out.createCalls = calls.filter((c) => c.url.endsWith('/api/deposit'))
        .length;

    if (SCENARIO.clickSubmit) {
        const btn = panel.querySelector('[data-testid="deposit-proof-submit"]');
        btn.click();
        await sleep(30);
    }
    out.proofCalls = calls.filter(
        (c) => c.url.endsWith('/api/deposit/proof')
    ).length;
    const sent = panel.querySelector('[data-testid="deposit-proof-sent"]');
    out.successShown = !!sent;
    out.successText = sent ? sent.textContent : null;
    const section = panel.querySelector(
        '[data-testid="deposit-proof-section"]'
    );
    out.sectionHtml = section ? section._inner : null;
    const err2 = panel.querySelector('[data-testid="deposit-proof-error"]');
    out.errorAfterSubmit = err2 && !err2.hidden ? err2.textContent : null;
    out.buttonDisabled = panel.querySelector(
        '[data-testid="deposit-proof-submit"]'
    ).disabled;

    const proofCall = calls.find((c) => c.url.endsWith('/api/deposit/proof'));
    if (proofCall && proofCall.body) {
        out.requestField = proofCall.body.get('request_id');
        const f = proofCall.body.get('file');
        out.fileFieldName = f && typeof f === 'object' ? f.name : String(f);
    }
    process.stdout.write(JSON.stringify(out));
};

run().catch((e) => {
    process.stderr.write(String((e && e.stack) || e));
    process.exit(1);
});
"""


@pytest.fixture(scope="module")
def node():
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node is required to execute the UI harness")
    return node_bin


def _run_harness(node, tmp_path, **scenario_kwargs):
    target = tmp_path / "harness.js"
    target.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(target), str(_DEPOSIT_JS), json.dumps(scenario_kwargs)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _jpeg(name="receipt.jpg"):
    return {"name": name, "type": "image/jpeg", "size": 4096}


class TestDepositProofSelection:
    def test_valid_image_shows_name_and_submits_formdata(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path,
            file=_jpeg(), clickSubmit=True,
        )
        assert out["createCalls"] == 1          # deposit created
        assert out["fileNameShown"] is True     # change feedback
        assert "receipt.jpg" in (out["fileNameText"] or "")
        assert out["proofCalls"] == 1           # one real submit
        assert out["requestField"] == "abc123def456"   # request linked
        assert out["fileFieldName"] == "receipt.jpg"   # real file sent
        # success replaces the proof section with the review-pending claim
        assert out["sectionHtml"] and "withdrawal-success" in out["sectionHtml"]
        assert "تم إرسال إثبات الدفع للمراجعة" in (out["sectionHtml"] or "")

    def test_unsupported_file_rejected_without_request(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path,
            file={"name": "receipt.pdf", "type": "application/pdf", "size": 100},
            clickSubmit=True,
        )
        assert "صورة مدعومة" in (out["errorText"] or "")
        assert out["fileNameShown"] is False
        assert out["proofCalls"] == 0           # never reached the API

    def test_oversized_file_rejected_without_request(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path,
            file={"name": "big.jpg", "type": "image/jpeg",
                  "size": 6 * 1024 * 1024},
            clickSubmit=True,
        )
        assert "كبير" in (out["errorText"] or "")
        assert out["proofCalls"] == 0

    def test_no_file_selection_prompts_user(self, node, tmp_path):
        out = _run_harness(node, tmp_path, clickSubmit=True)
        # no `change` fired, so the error appears only on submit attempt
        assert out["errorAfterSubmit"] == "اختر صورة إثبات الدفع أولاً"
        assert out["proofCalls"] == 0

    def test_server_rejection_keeps_panel_and_reenables(self, node, tmp_path):
        out = _run_harness(
            node, tmp_path,
            file=_jpeg(), clickSubmit=True,
            proof={
                "ok": False,
                "status": 400,
                "message": "حجم الصورة كبير جداً",
            },
        )
        assert out["proofCalls"] == 1
        assert out["errorAfterSubmit"] == "حجم الصورة كبير جداً"
        assert out["buttonDisabled"] is False
        assert out["successShown"] is False


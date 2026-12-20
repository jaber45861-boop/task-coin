"""Behavioral UI tests for the «دعوة الأصدقاء» section (profile.js).

profile.js runs inside a minimal DOM harness under node — the same
approach as test_owner_mgmt_ui.py — and every scenario drives the
REAL render() + listeners:

- the section renders with its title, link and invited count filled
  ONLY from GET /api/referral (the client never builds the link),
- نسخ الرابط writes the exact link to the clipboard (with the
  select/execCommand fallback for older webviews),
- مصة عبر تيليجرام opens the official t.me/share/url sheet through
  the Telegram WebApp bridge (window.open fallback in browsers),
- a failing referral endpoint keeps the neutral placeholders.

Skipped when node is unavailable (CI's full suite still covers the
source-contract assertions in test_miniapp_reviewer_ui.py).
"""

import json
import os
import shutil
import subprocess
import textwrap

import pytest

PROFILE_JS = os.path.join(os.path.dirname(__file__), "miniapp/js/profile.js")

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required")

LINK = "https://t.me/taskcoin_invite_bot?start=1001"

RUNNER = r"""
const fs = require('fs');
const vm = require('vm');

const profilePath = process.argv[2];
const scenario = process.argv[3];
const src = fs.readFileSync(profilePath, 'utf8');

/* ── minimal DOM ─────────────────────────────────────────── */
const VOID = new Set(['input', 'img', 'br', 'hr', 'meta', 'link']);

function makeEl(tag) {
    const el = {
        tagName: String(tag).toUpperCase(),
        _tag: String(tag).toLowerCase(),
        attrs: {},
        children: [],
        _text: '',
        _html: '',
        listeners: {},
        hidden: false,
        value: '',
        className: '',
        _selected: false,
    };
    el.getAttribute = (n) => (n in el.attrs ? el.attrs[n] : null);
    el.setAttribute = (n, v) => {
        el.attrs[n] = String(v);
        if (n === 'hidden') el.hidden = true;
        if (n === 'value') el.value = String(v);
        if (n === 'class') el.className = String(v);
    };
    Object.defineProperty(el, 'textContent', {
        get() {
            let t = el._text;
            for (const c of el.children) t += c.textContent;
            return t;
        },
        set(v) {
            el._text = String(v);
            el.children = [];
        },
    });
    Object.defineProperty(el, 'innerHTML', {
        get() { return el._html; },
        set(v) {
            el._html = String(v);
            el.children = [];
            el._text = '';
            parseInto(el, el._html);
        },
    });
    el.appendChild = (c) => { c.parent = el; el.children.push(c); return c; };
    el.addEventListener = (type, fn) => {
        (el.listeners[type] = el.listeners[type] || []).push(fn);
    };
    el.click = async () => {
        for (const fn of el.listeners.click || []) await fn();
    };
    el.focus = () => {};
    el.select = () => { el._selected = true; };
    el.querySelector = (sel) => queryOne(el, sel);
    el.querySelectorAll = (sel) => queryAll(el, sel);
    return el;
}

function match(el, sel) {
    let m = /^\[data-testid="([^"]+)"\]$/.exec(sel);
    if (m) return el.getAttribute('data-testid') === m[1];
    m = /^\.([A-Za-z0-9_-]+)$/.exec(sel);
    if (m) return (el.className || '').split(/\s+/).includes(m[1]);
    m = /^([a-zA-Z0-9]+)$/.exec(sel);
    if (m) return el._tag === m[1];
    return false;
}

function queryAll(root, sel) {
    const out = [];
    const walk = (el) => {
        for (const c of el.children) {
            if (match(c, sel)) out.push(c);
            walk(c);
        }
    };
    walk(root);
    return out;
}

function queryOne(root, sel) { return queryAll(root, sel)[0] || null; }

function parseInto(parent, html) {
    const stack = [parent];
    const re = /<(\/?)([a-zA-Z0-9]+)((?:[^>"']|"[^"]*"|'[^']*')*)>|([^<]+)/g;
    let m;
    while ((m = re.exec(html)) !== null) {
        if (m[4] !== undefined) {
            if (m[4]) stack[stack.length - 1]._text += m[4];
            continue;
        }
        const closing = m[1] === '/';
        const tag = m[2].toLowerCase();
        const attrStr = m[3] || '';
        if (closing) {
            if (stack.length > 1) stack.pop();
            continue;
        }
        const el = makeEl(tag);
        const are = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*"([^"]*)"|\s*=\s*'([^']*)')?/g;
        let a;
        while ((a = are.exec(attrStr)) !== null) {
            const name = a[1];
            const value = a[2] !== undefined ? a[2]
                : (a[3] !== undefined ? a[3] : '');
            el.setAttribute(name, value);
        }
        stack[stack.length - 1].appendChild(el);
        if (!VOID.has(tag)) stack.push(el);
    }
}

/* ── boot ────────────────────────────────────────────────── */
const LINK = 'https://t.me/taskcoin_invite_bot?start=1001';

function boot(opts) {
    opts = opts || {};
    const clipboardWrites = [];
    const openLinks = [];
    const fetchCalls = [];
    const execCommands = [];

    const document = makeEl('document-root');
    document.createElement = (tag) => makeEl(tag);
    document.querySelector = (sel) => queryOne(document, sel);
    document.execCommand = (cmd) => { execCommands.push(cmd); return true; };

    const fetchImpl = async (url) => {
        fetchCalls.push(String(url));
        if (url === '/api/me') {
            return {
                ok: true,
                json: async () => ({
                    ok: true,
                    wallet: { availableUnits: 1000000000 },
                    stats: {
                        completedTasks: 2,
                        inProgressTasks: 1,
                        earnedUnits: 500000000,
                    },
                }),
            };
        }
        if (url === '/api/referral') {
            if (opts.referralFail) {
                return {
                    ok: false,
                    json: async () => ({ ok: false, error: 'server_error' }),
                };
            }
            return {
                ok: true,
                json: async () => ({ ok: true, link: LINK, invitedCount: 3 }),
            };
        }
        return { ok: false, json: async () => null };
    };

    const sandbox = {
        document,
        console,
        setTimeout,
        clearTimeout,
        fetch: fetchImpl,
        navigator: opts.noClipboard
            ? {}
            : { clipboard: { writeText: async (t) => { clipboardWrites.push(t); } } },
        TelegramApp: {
            getUser: () => ({ id: 1001, first_name: 'Owner', username: 'owner_user' }),
            getInitData: () => 'init-data-string',
        },
        WalletData: { formatUsdt: (u) => (u / 1e8).toFixed(8) },
        window: {
            Telegram: {
                WebApp: {
                    HapticFeedback: { impactOccurred() {} },
                    openTelegramLink: (u) => openLinks.push(u),
                },
            },
            open: (u) => openLinks.push('window.open:' + u),
        },
    };
    sandbox.globalThis = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(src + '\n;globalThis.__Profile = Profile;', sandbox, {
        filename: 'profile.js',
    });
    const page = sandbox.__Profile.render();
    document.appendChild(page);
    return { page, clipboardWrites, openLinks, fetchCalls, execCommands, document };
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (page, tid) => page.querySelector('[data-testid="' + tid + '"]');

async function main() {
    if (scenario === 'source-contract') {
        return {
            hasReferralUrl: src.includes("'/api/referral'"),
            buildsInviteLink: src.includes('?start='),
            hasTestids: ['profile-referral', 'referral-link',
                'referral-copy', 'referral-share', 'referral-count']
                .every((t) => src.includes('data-testid="' + t + '"')),
            hasShareSheet: src.includes('https://t.me/share/url?url='),
        };
    }

    if (scenario === 'render' || scenario === 'copy'
        || scenario === 'copy-fallback' || scenario === 'share') {
        const b = boot({});
        await sleep(40);
        const section = q(b.page, 'profile-referral');
        const title = q(b.page, 'referral-title');
        const linkInput = q(b.page, 'referral-link');
        const count = q(b.page, 'referral-count');
        const copyBtn = q(b.page, 'referral-copy');
        const shareBtn = q(b.page, 'referral-share');

        const base = {
            sectionPresent: !!section,
            titleText: title ? title.textContent.trim() : null,
            linkValue: linkInput ? linkInput.value : null,
            countText: count ? count.textContent.trim() : null,
            referralFetched: b.fetchCalls.includes('/api/referral'),
            copyIsButton: !!copyBtn && copyBtn._tag === 'button',
            shareIsButton: !!shareBtn && shareBtn._tag === 'button',
        };

        if (scenario === 'render') return base;

        if (scenario === 'copy') {
            await copyBtn.click();
            await sleep(20);
            return Object.assign(base, {
                clipboardWrites: b.clipboardWrites,
                copyFeedback: copyBtn.textContent.trim(),
            });
        }
        if (scenario === 'copy-fallback') {
            const b2 = boot({ noClipboard: true });
            await sleep(40);
            const btn2 = q(b2.page, 'referral-copy');
            await btn2.click();
            await sleep(20);
            return {
                execCommands: b2.execCommands,
                inputSelected: q(b2.page, 'referral-link')._selected,
                copyFeedback: btn2.textContent.trim(),
            };
        }
        if (scenario === 'share') {
            await shareBtn.click();
            await sleep(20);
            return Object.assign(base, {
                openLinks: b.openLinks,
                expectedShare: 'https://t.me/share/url?url='
                    + encodeURIComponent(LINK),
            });
        }
    }

    if (scenario === 'referral-fail') {
        const b = boot({ referralFail: true });
        await sleep(40);
        return {
            linkValue: q(b.page, 'referral-link').value,
            countText: q(b.page, 'referral-count').textContent.trim(),
            sectionPresent: !!q(b.page, 'profile-referral'),
            referralFetched: b.fetchCalls.includes('/api/referral'),
        };
    }

    return { error: 'unknown scenario: ' + scenario };
}

main().then((result) => {
    process.stdout.write(JSON.stringify(result) + '\n');
}).catch((err) => {
    process.stdout.write(JSON.stringify({ fatal: String(err && err.stack || err) }) + '\n');
    process.exitCode = 1;
});
"""


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    path = tmp_path_factory.mktemp("referral_ui") / "runner.js"
    path.write_text(textwrap.dedent(RUNNER), encoding="utf-8")
    return str(path)


def run(runner, scenario):
    proc = subprocess.run(
        [NODE, runner, PROFILE_JS, scenario],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, f"no output from node ({proc.stderr[-500:]})"
    data = json.loads(lines[-1])
    assert "fatal" not in data, data["fatal"]
    return data


class TestReferralSection:
    def test_section_renders_with_api_values(self, runner):
        data = run(runner, "render")
        assert data["sectionPresent"] is True
        assert data["titleText"] == "دعوة الأصدقاء"
        # link + count come ONLY from GET /api/referral
        assert data["linkValue"] == LINK
        assert data["countText"] == "3"
        assert data["referralFetched"] is True
        assert data["copyIsButton"] is True
        assert data["shareIsButton"] is True

    def test_copy_writes_exact_link_and_confirms(self, runner):
        data = run(runner, "copy")
        assert data["clipboardWrites"] == [LINK]
        assert "تم النسخ" in data["copyFeedback"]

    def test_copy_fallback_for_old_webviews(self, runner):
        data = run(runner, "copy-fallback")
        assert "copy" in data["execCommands"]
        assert data["inputSelected"] is True
        assert "تم النسخ" in data["copyFeedback"]

    def test_share_opens_telegram_share_sheet(self, runner):
        data = run(runner, "share")
        assert data["openLinks"], data
        assert data["openLinks"][0] == data["expectedShare"]
        assert data["openLinks"][0].startswith("https://t.me/share/url?url=")

    def test_failed_endpoint_keeps_placeholders(self, runner):
        data = run(runner, "referral-fail")
        assert data["sectionPresent"] is True
        assert data["linkValue"] == ""
        assert data["countText"] == "—"
        assert data["referralFetched"] is True

    def test_client_never_builds_the_invite_link(self, runner):
        """The page fetches the link; it must never compose
        ``?start=`` (bot name + user id stay server-side)."""
        data = run(runner, "source-contract")
        assert data["hasReferralUrl"] is True
        assert data["buildsInviteLink"] is False
        assert data["hasTestids"] is True
        assert data["hasShareSheet"] is True

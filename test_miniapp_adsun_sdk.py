"""
Adsun Mini App SDK — browser behaviour (the shipped JavaScript)
===============================================================

Runs ``miniapp/js/adsun.js`` (app page) and ``adsun_frame.js`` (the
sandboxed SDK host) in Node's ``vm`` with a tiny fake DOM, fetch, fake
timers and a fake Adsun SDK whose event names match the real one (the
entry interstitial's tests, ``test_miniapp_entry_ad``, share it):

- the SDK is loaded from Adsun's official URL and initialised with the
  block id only (never ``debug``), and every outcome is reported once
- the app page opens ONE sandboxed frame, passes launch data without
  ``hash``, and nothing from the frame credits money: success is shown
  only after the server reports the new reward

The interstitial placements' tests (``test_miniapp_withdrawal_ad``)
share this fake browser too.

Run:
    python -m pytest test_miniapp_adsun_sdk.py -q
"""

from __future__ import annotations

import json
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from test_miniapp_auth import _make_init_data

ADSUN_JS = Path("miniapp/js/adsun.js")
PLACEMENTS_JS = Path("miniapp/js/ad-placements.js")
ENTRY_JS = Path("miniapp/js/entry-ad.js")
APP_JS = Path("miniapp/js/app.js")
FRAME_JS = Path("adsun_frame.js")
INIT_DATA = _make_init_data(user_id=5501)

_HARNESS = r"""
const vm = require('vm');
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));

// ── fake timers ──
let clock = 0, nextTimer = 0;
const timers = new Map();
const fakeSetTimeout = (fn, ms) => {
    timers.set(++nextTimer, { fn, at: clock + (ms || 0) });
    return nextTimer;
};
const fakeClearTimeout = (id) => timers.delete(id);
const flush = async () => {
    for (let i = 0; i < 25; i++) await new Promise((r) => setImmediate(r));
};
// A server answer that arrives later, on the fake clock.
globalThis.later = (ms, value) =>
    new Promise((resolve) => fakeSetTimeout(() => resolve(value), ms));
async function advance(ms) {
    const end = clock + ms;
    await flush();
    for (;;) {
        let next = null;
        for (const [id, t] of timers) {
            if (t.at <= end && (!next || t.at < next[1].at)) next = [id, t];
        }
        if (!next) break;
        timers.delete(next[0]);
        clock = next[1].at;
        next[1].fn();
        await flush();
    }
    clock = end;
    await flush();
}

// ── app page: fake DOM ──
class El {
    constructor(tag) {
        this.tagName = tag.toUpperCase();
        this.attributes = {};
        this.children = [];
        this.parentNode = null;
        this.dataset = {};
        this.listeners = {};
        this.hidden = false;
        this.disabled = false;
        this.inert = false;
        this.textContent = '';
        this.className = '';
        if (tag === 'iframe') {
            const sent = [];
            this.contentWindow = {
                sent,
                postMessage: (data, origin) =>
                    sent.push({ data: structuredClone(data), origin })
            };
        }
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) {
        return name in this.attributes ? this.attributes[name] : null;
    }
    appendChild(child) {
        child.parentNode = this;
        this.children.push(child);
        return child;
    }
    remove() {
        if (this.parentNode) {
            this.parentNode.children =
                this.parentNode.children.filter((c) => c !== this);
        }
        this.parentNode = null;
    }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
    click() {
        for (let node = this; node; node = node.parentNode) {
            if (node.inert) return;   // the browser drops it too
        }
        if (!this.disabled) (this.listeners.click || []).forEach((fn) => fn());
    }
    set innerHTML(html) {
        this.children = [];
        for (const m of html.matchAll(/<(\w+)\b[^>]*data-testid="([^"]+)"[^>]*>([^<]*)/g)) {
            const el = new El(m[1]);
            el.setAttribute('data-testid', m[2]);
            el.textContent = m[3].trim();
            el.hidden = /\shidden[\s>]/.test(m[0]);
            for (const [, name, value] of
                    m[0].matchAll(/\s(class|data-[\w-]+)="([^"]*)"/g)) {
                if (name === 'class') el.className = value;
                else el.dataset[name.slice(5)] = value;
            }
            this.appendChild(el);
        }
    }
    all(testid) {
        const found = [];
        const walk = (node) => node.children.forEach((child) => {
            if (child.attributes['data-testid'] === testid) found.push(child);
            walk(child);
        });
        walk(this);
        return found;
    }
    querySelector(selector) {
        const testid = selector.match(/^\[data-testid="([^"]+)"\]$/)[1];
        return this.all(testid)[0] || null;
    }
    querySelectorAll(selector) {           // `.class` only
        const name = selector.match(/^\.([\w-]+)$/)[1];
        const found = [];
        const walk = (node) => node.children.forEach((child) => {
            if (child.className.split(/\s+/).includes(name)) found.push(child);
            walk(child);
        });
        walk(this);
        return found;
    }
}

function appPage(routes) {
    const body = new El('body');
    const calls = [];
    const opened = [];
    const listeners = {};
    const navigator = { userActivation: { isActive: true } };
    const ctx = vm.createContext({
        document: {
            body,
            createElement: (tag) => new El(tag),
            querySelector: (s) => body.querySelector(s)
        },
        navigator,
        URL,
        setTimeout: fakeSetTimeout,
        clearTimeout: fakeClearTimeout,
        TelegramApp: { getInitData: () => input.initData },
        fetch: async (url, options = {}) => {
            calls.push({
                url,
                method: options.method || 'GET',
                headers: { ...(options.headers || {}) }
            });
            const handler = routes[url];
            const [status, data] = handler ? await handler() : [404, null];
            return {
                status,
                ok: status < 300,
                json: async () => {
                    if (data === null) throw new Error('not json');
                    return JSON.parse(JSON.stringify(data));
                }
            };
        }
    });
    ctx.window = {
        Telegram: { WebApp: {
            platform: 'android', version: '8.0', colorScheme: 'dark',
            themeParams: { bg_color: '#000000' },
            safeAreaInset: { top: 24, bottom: 0, left: 0, right: 0 },
            openLink: (u) => opened.push(['openLink', u]),
            openTelegramLink: (u) => opened.push(['openTelegramLink', u]),
            HapticFeedback: { impactOccurred() {} }
        } },
        addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
        open: (u) => opened.push(['window.open', u])
    };
    vm.runInContext(input.adsunJs + '\n;globalThis.__Adsun = Adsun;', ctx);
    vm.runInContext(input.placementsJs
        + '\n;globalThis.__AdPlacements = AdPlacements;', ctx);
    vm.runInContext(input.entryJs + '\n;globalThis.__EntryAd = EntryAd;', ctx);
    const slot = body.appendChild(new El('div'));
    ctx.__Adsun.mount(slot);
    // Mounting reads the switches once; `calls` holds the clicks' requests.
    const mountCalls = calls.splice(0).map((c) => c.method + ' ' + c.url);
    const node = (testid) => body.querySelector(`[data-testid="${testid}"]`);
    const page = {
        calls, opened, navigator, body, mountCalls, node, ctx, slot,
        button: () => node('adsun-watch'),
        status: () => {
            const s = node('adsun-status');
            return s.hidden ? '' : s.textContent;
        },
        frames: () => body.all('adsun-frame'),
        frame: () => node('adsun-frame'),
        start: () => page.frame().contentWindow.sent[0],
        session: () => page.start().data.session,
        fromFrame(data, options = {}) {
            const event = {
                origin: options.origin ?? 'null',
                source: options.source ?? page.frame().contentWindow,
                data
            };
            (listeners.message || []).forEach((fn) => fn(event));
        },
        async send(type, extra = {}) {
            page.fromFrame({ channel: 'tc-adsun', session: page.session(),
                             type, ...extra });
            await flush();
        },
        // Run the real app.js: App.init() on DOMContentLoaded.
        async openMiniApp() {
            const main = body.appendChild(new El('main'));
            const onReady = [];
            ctx.document.getElementById =
                (id) => (id === 'app-content' ? main : null);
            ctx.document.addEventListener = (type, fn) => {
                if (type === 'DOMContentLoaded') onReady.push(fn);
            };
            ctx.TelegramApp.init = () => true;
            ctx.Header = { init() {} };
            ctx.Navigation = { init() {} };
            ctx.Home = { render: () => Object.assign(new El('div'), {
                classList: { add() {} }, querySelectorAll: () => [] }) };
            vm.runInContext(input.appJs, ctx);
            onReady.forEach((fn) => fn());
            await flush();
        },
        async openAd() {
            page.button().click();
            await flush();
            page.fromFrame({ channel: 'tc-adsun', session: null,
                             type: 'frame_ready' });
            await flush();
        }
    };
    return page;
}

// ── sandboxed frame: fake window + fake SDK ──
const SDK_EVENTS = ['onReward', 'onComplete', 'onStart', 'onSkip',
    'onBannerNotFound', 'onNonStopShow', 'onTooLongSession', 'onError',
    'onNotSuitable', 'onShowNextBanner', 'onProgress', 'onBannerClick',
    'onBannerCLick', 'onSkippable'];

function sdkFrame() {
    const sent = [];
    const scripts = [];
    const listeners = {};
    const parentWindow = {
        postMessage: (data, origin) =>
            sent.push({ data: structuredClone(data), origin })
    };
    const ctx = vm.createContext({
        document: {
            createElement: (tag) => ({ tagName: tag.toUpperCase() }),
            head: { appendChild: (el) => scripts.push(el) }
        },
        URLSearchParams,
        setTimeout: fakeSetTimeout,
        clearTimeout: fakeClearTimeout
    });
    vm.runInContext('var window = globalThis;', ctx);
    ctx.parent = parentWindow;
    ctx.innerHeight = 640;
    ctx.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };
    vm.runInContext(input.frameJs, ctx);

    const sdk = { inits: [], handlers: {}, shows: 0 };
    const fake = {
        init: (options) => {
            sdk.inits.push(JSON.parse(JSON.stringify(options)));
            return {
                addEventListener: (name, fn) => {
                    if (!SDK_EVENTS.includes(name)) throw new Error(name);
                    (sdk.handlers[name] ||= []).push(fn);
                },
                show: () => new Promise((resolve, reject) => {
                    sdk.shows += 1;
                    sdk.resolve = resolve;
                    sdk.reject = reject;
                })
            };
        }
    };
    const frame = {
        sent, scripts, sdk, ctx, parentWindow,
        types: () => sent.map((m) => m.data.type),
        results: () => sent.filter((m) => m.data.type === 'result')
            .map((m) => m.data.outcome),
        message(data, source = parentWindow) {
            (listeners.message || []).forEach((fn) => fn({ source, data }));
        },
        async start(extra = {}) {
            frame.message({ channel: 'tc-adsun', type: 'start', session: 's1',
                            blockId: '50563', initData: input.frameInitData,
                            platform: 'android', version: '8.0', ...extra });
            await flush();
        },
        async loadSdk() {
            ctx.Adsun = fake;
            scripts[0].onload();
            await flush();
        },
        async emit(name) {
            (sdk.handlers[name] || []).forEach((fn) => fn({}));
            await flush();
        }
    };
    return frame;
}

const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const scenario = new AsyncFunction(
    'appPage', 'sdkFrame', 'advance', 'flush', 'input', 'vm', input.scenario);
scenario(appPage, sdkFrame, advance, flush, input, vm).then(
    (out) => process.stdout.write(JSON.stringify(out)),
    (error) => {
        process.stderr.write(String((error && error.stack) || error));
        process.exit(1);
    }
);
"""


def _run(scenario: str, **sources: Path) -> dict:
    """Run *scenario*; extra *sources* files arrive as ``input.<name>``."""
    if shutil.which("node") is None:
        pytest.skip("node is not available")
    without_hash = "&".join(
        pair for pair in INIT_DATA.split("&") if not pair.startswith("hash=")
    )
    result = subprocess.run(
        ["node", "-e", _HARNESS],
        input=json.dumps({
            "adsunJs": ADSUN_JS.read_text(encoding="utf-8"),
            "placementsJs": PLACEMENTS_JS.read_text(encoding="utf-8"),
            "entryJs": ENTRY_JS.read_text(encoding="utf-8"),
            "appJs": APP_JS.read_text(encoding="utf-8"),
            "frameJs": FRAME_JS.read_text(encoding="utf-8"),
            "initData": INIT_DATA,
            "frameInitData": without_hash,
            "scenario": scenario,
            **{name: path.read_text(encoding="utf-8")
               for name, path in sources.items()},
        }),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _page(body: str, state: str = "{}") -> dict:
    """The in-app path; *state* is a JS object merged into each answer."""
    return _run(f"""
        const server = {{ count: 0, balance: '0.00000000' }};
        const page = appPage({{
            '/api/adsun/miniapp': () => [200, {{ok: true, enabled: true,
                blockId: '50563', rewardCount: server.count,
                balance: server.balance, ...({state})}}]
        }});
        {body}
    """)


# ════════════════════════════════════════════════════════════════════
# The SDK host inside the sandboxed frame
# ════════════════════════════════════════════════════════════════════


class TestSdkHost:

    def test_loads_the_official_sdk_only_after_the_app_asks(self):
        out = _run("""
            const frame = sdkFrame();
            const before = frame.scripts.length;
            frame.message({channel: 'tc-adsun', type: 'start', session: 'x',
                           blockId: '1'}, {});  // not the parent window
            const foreign = frame.scripts.length;
            await frame.start();
            await frame.start();  // only the first start counts
            return {sent: frame.types(), before, foreign,
                    scripts: frame.scripts.map((s) => s.src)};
        """)
        assert out == {
            "sent": ["frame_ready"],
            "before": 0,
            "foreign": 0,
            "scripts": ["https://api.adsun.io/sdk.js"],
        }

    def test_init_show_and_success(self):
        out = _run("""
            const frame = sdkFrame();
            await frame.start();
            await frame.loadSdk();
            const webApp = frame.ctx.Telegram.WebApp;
            await frame.emit('onStart');
            await frame.emit('onReward');
            frame.sdk.resolve({done: true});
            await flush();
            return {inits: frame.sdk.inits, shows: frame.sdk.shows,
                    types: frame.types(), results: frame.results(),
                    initData: webApp.initData,
                    userId: webApp.initDataUnsafe.user.id};
        """)
        assert out["inits"] == [{"blockId": "50563"}]  # no debug
        assert out["shows"] == 1
        assert out["types"] == [
            "frame_ready", "showing", "started", "reward", "result"
        ]
        assert out["results"] == ["done"]
        assert "hash=" not in out["initData"]
        assert out["userId"] == 5501

    @pytest.mark.parametrize("failure", [
        "frame.scripts[0].onerror();",
        "await advance(15000);",
        "frame.scripts[0].onload();",  # loaded, but no window.Adsun
    ])
    def test_sdk_load_failure(self, failure):
        out = _run(f"""
            const frame = sdkFrame();
            await frame.start();
            {failure}
            await flush();
            return frame.results();
        """)
        assert out == ["load_failed"]

    @pytest.mark.parametrize("event, outcome", [
        ("onBannerNotFound", "no_ad"),
        ("onNonStopShow", "too_soon"),
        ("onTooLongSession", "session_expired"),
        ("onSkip", "skipped"),
        ("onError", "error"),
    ])
    def test_rejected_show_is_reported_once(self, event, outcome):
        out = _run(f"""
            const frame = sdkFrame();
            await frame.start();
            await frame.loadSdk();
            await frame.emit('{event}');
            frame.sdk.reject({{done: false}});
            await flush();
            return frame.results();
        """)
        assert out == [outcome]

    def test_anti_fraud_resolution_is_not_a_completed_view(self):
        # The real SDK resolves done:true for rejected views too.
        out = _run("""
            const frame = sdkFrame();
            await frame.start();
            await frame.loadSdk();
            await frame.emit('onNotSuitable');
            frame.sdk.resolve({done: true});
            await flush();
            return frame.results();
        """)
        assert out == ["not_suitable"]

    def test_ad_clicks_are_handed_to_the_app_page(self):
        out = _run("""
            const frame = sdkFrame();
            await frame.start();
            frame.ctx.Telegram.WebApp.openLink('https://ads.example/x');
            return frame.sent.at(-1).data;
        """)
        assert out["type"] == "open_link"
        assert out["url"] == "https://ads.example/x"


# ════════════════════════════════════════════════════════════════════
# The app page
# ════════════════════════════════════════════════════════════════════


class TestAppPage:

    def test_one_click_opens_one_sandboxed_frame(self):
        out = _page("""
            page.button().click();
            page.button().click();
            await flush();
            const frame = page.frame();
            return {frames: page.frames().length,
                    sandbox: frame.getAttribute('sandbox'),
                    src: frame.getAttribute('src'),
                    calls: page.calls, disabled: page.button().disabled,
                    status: page.status()};
        """)
        assert out["frames"] == 1
        assert out["sandbox"] == "allow-scripts"
        assert out["src"] == "/api/adsun/frame"
        assert out["disabled"] is True
        assert out["status"] == "جارٍ تحميل الإعلان…"
        [state] = out["calls"]
        assert (state["method"], state["url"]) == ("GET", "/api/adsun/miniapp")
        assert state["headers"]["X-Telegram-Init-Data"] == INIT_DATA

    def test_frame_receives_launch_data_without_hash(self):
        out = _page("""
            await page.openAd();
            page.fromFrame({channel: 'tc-adsun', type: 'frame_ready'});
            return page.frame().contentWindow.sent;
        """)
        assert len(out) == 1  # started once
        data = out[0]["data"]
        sent = urllib.parse.parse_qs(data["initData"])
        original = urllib.parse.parse_qs(INIT_DATA)
        assert "hash" not in sent
        assert original["hash"][0] not in json.dumps(data)
        assert sent["user"] == original["user"]
        assert data["type"] == "start"
        assert data["blockId"] == "50563"
        assert data["platform"] == "android"

    def test_reward_event_alone_never_credits(self):
        out = _page("""
            await page.openAd();
            await page.send('reward');
            const verifying = page.status();
            await page.send('result', {outcome: 'done'});
            await advance(60000);  // the server never records a reward
            return {verifying, final: page.status(),
                    methods: page.calls.map((c) => c.method + ' ' + c.url),
                    disabled: page.button().disabled};
        """)
        assert "جارٍ التحقق من المكافأة" in out["verifying"]
        assert "لم يصل تأكيد المكافأة بعد" in out["final"]
        assert "تم تأكيد" not in out["final"]
        assert set(out["methods"]) == {"GET /api/adsun/miniapp"}
        assert len(out["methods"]) == 16  # baseline + 15 checks
        assert out["disabled"] is False

    def test_success_is_shown_only_after_the_server_records_it(self):
        out = _page("""
            await page.openAd();
            await page.send('started');
            await page.send('result', {outcome: 'done'});
            const overlays = page.frames().length;
            await advance(4000);
            const early = page.status();
            server.count = 1;
            server.balance = '0.05000000';
            await advance(2000);
            return {overlays, early, final: page.status(),
                    disabled: page.button().disabled};
        """)
        assert out["overlays"] == 0
        assert "تم تأكيد" not in out["early"]
        assert out["final"] == (
            "تم تأكيد المكافأة وتحديث رصيدك — رصيدك الآن 0.05000000 USDT"
        )
        assert out["disabled"] is False

    @pytest.mark.parametrize("outcome, message", [
        ("load_failed", "تعذر تشغيل الإعلان"),
        ("error", "تعذر تشغيل الإعلان"),
        ("no_ad", "الإعلان غير متاح حالياً"),
        ("skipped", "لم تكتمل مشاهدة الإعلان"),
        ("not_suitable", "لم تُحتسب هذه المشاهدة"),
        ("too_soon", "انتظر قليلاً"),
        ("session_expired", "انتهت صلاحية الجلسة"),
    ])
    def test_unsuccessful_outcomes(self, outcome, message):
        out = _page(f"""
            await page.openAd();
            await page.send('result', {{outcome: '{outcome}'}});
            await advance(60000);
            return {{status: page.status(), frames: page.frames().length,
                    calls: page.calls.length,
                    disabled: page.button().disabled}};
        """)
        assert out["status"].startswith(message)
        assert out["frames"] == 0
        assert out["calls"] == 1  # nothing to verify
        assert out["disabled"] is False

    def test_navigated_away_frame_can_still_be_closed(self):
        # "إلغاء" is hidden while the SDK controls the ad; a frame that
        # leaves its document would otherwise be a dead black screen.
        out = _page("""
            const node = () => page.body.querySelector(
                '[data-testid="adsun-cancel"]');
            const load = () => (page.frame().listeners.load || [])
                .forEach((fn) => fn());
            await page.openAd();
            load();                       // the frame document itself
            await page.send('started');
            const playing = node().hidden;
            load();                       // navigated away
            const after = node().hidden;
            node().click();
            await flush();
            return {playing, after, frames: page.frames().length,
                    status: page.status(), disabled: page.button().disabled};
        """)
        assert out == {"playing": True, "after": False, "frames": 0,
                       "status": "", "disabled": False}

    def test_silent_frame_times_out(self):
        out = _page("""
            page.button().click();
            await advance(20000);
            return {status: page.status(), frames: page.frames().length,
                    disabled: page.button().disabled};
        """)
        assert out["status"].startswith("تعذر تشغيل الإعلان")
        assert out["frames"] == 0
        assert out["disabled"] is False

    def test_only_the_ad_frame_is_heard(self):
        out = _page("""
            await page.openAd();
            const reward = {channel: 'tc-adsun', type: 'reward',
                            session: page.session()};
            page.fromFrame(reward, {source: {}});
            page.fromFrame(reward, {origin: 'https://evil.example'});
            page.fromFrame({...reward, session: 'other'});
            await advance(1000);
            return {status: page.status(), frames: page.frames().length};
        """)
        assert out == {"status": "جارٍ تحميل الإعلان…", "frames": 1}

    def test_ad_links_need_https_and_a_user_gesture(self):
        out = _page("""
            await page.openAd();
            for (const url of ['javascript:alert(1)', 'http://ads.example/']) {
                await page.send('open_link', {url});
            }
            page.navigator.userActivation.isActive = false;
            await page.send('open_link', {url: 'https://ads.example/auto'});
            page.navigator.userActivation.isActive = true;
            await page.send('open_link', {url: 'https://ads.example/click'});
            await page.send('open_link', {url: 'https://ads.example/twice'});
            return page.opened;
        """)
        assert out == [["openLink", "https://ads.example/click"]]

    def test_disabled_in_app_ad_keeps_bot_delivery(self):
        out = _run("""
            const page = appPage({
                '/api/adsun/miniapp': () => [200, {ok: true, enabled: false}],
                '/api/adsun/request': () => [200, {ok: true}]
            });
            page.button().click();
            await flush();
            return {calls: page.calls.map((c) => c.method + ' ' + c.url),
                    status: page.status(), frames: page.frames().length,
                    disabled: page.button().disabled};
        """)
        assert out["calls"] == [
            "GET /api/adsun/miniapp", "POST /api/adsun/request"
        ]
        assert out["status"].startswith("تم إرسال الإعلان")
        assert out["frames"] == 0 and out["disabled"] is False

    def test_daily_cap_is_announced_before_any_ad(self):
        out = _run("""
            const page = appPage({
                '/api/adsun/miniapp': () => [200, {ok: true, enabled: true,
                    blockId: '50563', rewardCount: 5, balance: '0.25000000',
                    capReached: true}]
            });
            page.button().click();
            await flush();
            return {calls: page.calls.length, frames: page.frames().length,
                    status: page.status(), disabled: page.button().disabled};
        """)
        assert out == {
            "calls": 1,
            "frames": 0,
            "status": "بلغت الحد اليومي لمكافآت الإعلانات، حاول لاحقاً",
            "disabled": False,
        }

    def test_state_failure_is_a_service_error(self):
        out = _run("""
            const page = appPage({
                '/api/adsun/miniapp': () => [500, {ok: false}]
            });
            page.button().click();
            await flush();
            return {calls: page.calls.length, status: page.status(),
                    disabled: page.button().disabled};
        """)
        assert out == {
            "calls": 1,
            "status": "خطأ في الخدمة، حاول لاحقاً",
            "disabled": False,
        }


class TestAdminSwitches:
    """«إدارة إعلانات Adsun»: what the card shows when ads or rewards
    are off (the server enforces both)."""

    def test_ads_off_hides_the_card_also_on_later_visits(self):
        out = _run("""
            const server = {ads: false};
            const state = () => server.ads
                ? [200, {ok: true, enabled: true, blockId: '50563'}]
                : [200, {ok: true, enabled: false, adsEnabled: false}];
            const page = appPage({'/api/adsun/miniapp': state});
            await flush();
            const hidden = page.node('adsun-card').hidden;
            server.ads = true;
            const later = appPage({'/api/adsun/miniapp': state});
            await flush();
            return {hidden, mountCalls: page.mountCalls,
                    shownWhenOn: !later.node('adsun-card').hidden};
        """)
        assert out == {
            "hidden": True,
            "mountCalls": ["GET /api/adsun/miniapp"],
            "shownWhenOn": True,
        }

    def test_ads_switched_off_after_mount_means_no_ad_at_all(self):
        out = _run("""
            const server = {ads: true};
            const page = appPage({
                '/api/adsun/miniapp': () => server.ads
                    ? [200, {ok: true, enabled: true, blockId: '50563'}]
                    : [200, {ok: true, enabled: false, adsEnabled: false}],
                '/api/adsun/request': () => [200, {ok: true}]
            });
            await flush();
            server.ads = false;
            page.button().click();
            await flush();
            return {calls: page.calls.map((c) => c.method + ' ' + c.url),
                    status: page.status(), frames: page.frames().length,
                    disabled: page.button().disabled};
        """)
        assert out == {
            "calls": ["GET /api/adsun/miniapp"],  # no bot fallback
            "status": "الإعلانات متوقفة حالياً",
            "frames": 0,
            "disabled": False,
        }

    @pytest.mark.parametrize("answer", [
        "() => new Promise(() => {})",              # still waiting
        "() => { throw new Error('offline'); }",    # failed
        "() => [500, {ok: false}]",
    ])
    def test_no_reward_is_promised_before_the_server_answers(self, answer):
        out = _run(f"""
            const page = appPage({{'/api/adsun/miniapp': {answer}}});
            await flush();
            return [page.node('adsun-title').textContent,
                    page.node('adsun-description').textContent];
        """)
        assert out == ["شاهد إعلان", "شاهد الإعلان حتى النهاية."]

    def test_the_reward_is_promised_once_the_server_confirms_it(self):
        out = _run("""
            const page = appPage({'/api/adsun/miniapp':
                () => [200, {ok: true, enabled: false}]});   // bot path
            await flush();
            return page.node('adsun-title').textContent;
        """)
        assert out == "شاهد إعلان واربح"

    def test_rewards_off_shows_the_ad_without_promising_or_waiting(self):
        out = _run("""
            const page = appPage({
                '/api/adsun/miniapp': () => [200, {ok: true, enabled: true,
                    blockId: '50563', rewardCount: 0,
                    rewardsEnabled: false}]
            });
            await flush();
            const card = [page.node('adsun-title').textContent,
                          page.node('adsun-description').textContent];
            await page.openAd();
            await page.send('reward');
            const during = page.status();
            await page.send('result', {outcome: 'done'});
            await advance(60000);
            return {card, during, final: page.status(),
                    calls: page.calls.length,
                    disabled: page.button().disabled};
        """)
        title, description = out["card"]
        assert title == "شاهد إعلان"  # no «واربح»
        assert "المكافآت متوقفة حالياً" in description
        assert out["during"] == "جارٍ تحميل الإعلان…"
        assert out["final"] == "انتهى الإعلان — المكافآت متوقفة حالياً"
        assert out["calls"] == 1  # nothing to verify
        assert out["disabled"] is False

    def test_rewards_switched_off_during_the_check_stop_it(self):
        out = _page("""
            await page.openAd();
            await page.send('result', {outcome: 'done'});
            await advance(2000);
            server.off = true;
            await advance(60000);
            return {final: page.status(), calls: page.calls.length};
        """, state="server.off ? {rewardsEnabled: false} : {}")
        assert out == {
            "final": "انتهى الإعلان — المكافآت متوقفة حالياً",
            "calls": 3,  # click, one check before and one after
        }

    def test_a_reward_recorded_just_before_the_switch_is_still_shown(self):
        out = _page("""
            await page.openAd();
            await page.send('result', {outcome: 'done'});
            server.count = 1;
            server.balance = '0.05000000';
            server.off = true;
            await advance(2000);
            return page.status();
        """, state="server.off ? {rewardsEnabled: false} : {}")
        assert out == (
            "تم تأكيد المكافأة وتحديث رصيدك — رصيدك الآن 0.05000000 USDT"
        )


def test_frame_and_sdk_url_stay_out_of_the_app_bundle():
    """The SDK must never be part of the page that holds initData."""
    for path in [*Path("miniapp/js").glob("*.js"), Path("miniapp/index.html")]:
        text = path.read_text(encoding="utf-8")
        assert "adsun_frame" not in text
        assert "api.adsun.io" not in text

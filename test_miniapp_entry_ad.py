"""
Entry interstitial — browser behaviour (the shipped JavaScript)
===============================================================

Runs the real ``miniapp/js/app.js``, ``entry-ad.js`` and ``adsun.js``
in the fake browser of ``test_miniapp_adsun_sdk``:

- opening the Mini App blocks it (inert) until the SDK's ad cycle ends,
  as the sandboxed frame reports it
- every failure or silence gives the app back: the user is never stuck
- an interstitial never pays, and the rewarded button keeps its own,
  independent path

Run:
    python -m pytest test_miniapp_entry_ad.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_miniapp_adsun_sdk import _run

INTERSTITIAL_BLOCK = "int-50577"

# Helpers for the entry frame (the card helpers in the shared harness
# drive the rewarded ad's frame).
_HELPERS = r"""
    const gate = () => page.node('entry-ad');
    const entryFrame = () => page.node('entry-ad-frame');
    const blocked = () => {
        const behind = page.body.children.filter((el) => el !== gate());
        return !!gate() && behind.length > 0 && behind.every((el) => el.inert);
    };
    const usable = () => !gate() && page.body.children.every((el) => !el.inert);
    const fromEntry = async (data, options = {}) => {
        page.fromFrame(data, { source: entryFrame().contentWindow, ...options });
        await flush();
    };
    const ready = () => fromEntry(
        { channel: 'tc-adsun', session: null, type: 'frame_ready' });
    const startMessage = () => entryFrame().contentWindow.sent[0].data;
    const report = (type, extra = {}) => fromEntry(
        { channel: 'tc-adsun', session: startMessage().session, type, ...extra });
    const requests = () => page.calls.map((c) => c.method + ' ' + c.url);
"""


def _entry(body: str, routes: str = ""):
    """A Mini App with the production shape: entry ad on, bot rewards."""
    return _run(f"""
        const page = appPage({{
            '/api/adsun/interstitial': () => [200, {{ok: true, enabled: true,
                blockId: '{INTERSTITIAL_BLOCK}'}}],
            '/api/adsun/miniapp': () => [200, {{ok: true, enabled: false}}],
            '/api/adsun/request': () => [200, {{ok: true, message: 'sent'}}],
            {routes}
        }});
        {_HELPERS}
        {body}
    """)


# ════════════════════════════════════════════════════════════════════
# Entering the Mini App
# ════════════════════════════════════════════════════════════════════


class TestEntry:

    def test_loading_covers_the_app_before_the_server_answers(self):
        out = _entry("""
            await page.openMiniApp();
            const before = {blocked: blocked(), frame: !!entryFrame(),
                            text: page.node('entry-ad-text').textContent};
            await advance(1000);
            return {before, text: page.node('entry-ad-text').textContent,
                    blocked: blocked(), requests: requests(),
                    initData: page.calls[0].headers['X-Telegram-Init-Data']
                        === input.initData};
        """, routes="""
            '/api/adsun/interstitial': () => later(1000, [200, {ok: true,
                enabled: true, blockId: 'int-50577'}]),
        """)
        assert out == {
            "before": {"blocked": True, "frame": False, "text": "جارٍ التحميل…"},
            "text": "جارٍ تحميل الإعلان…",
            "blocked": True,
            "requests": ["GET /api/adsun/interstitial"],
            "initData": True,
        }

    def test_the_app_stays_blocked_until_the_ad_cycle_ends(self):
        out = _entry("""
            await page.openMiniApp();
            page.button().click();      // the tasks card behind the ad
            await flush();
            const ignored = requests();
            const frame = entryFrame();
            await ready();
            const start = startMessage();
            const loading = () => page.node('entry-ad-loading');
            await report('showing');
            const showing = {blocked: blocked(), cls: loading().className};
            await report('started');
            const onScreen = {blocked: blocked(), loadingHidden: loading().hidden};
            await advance(30000);       // the SDK still shows it
            const later30 = blocked();
            await report('result', {outcome: 'done'});
            return {ignored, sandbox: frame.getAttribute('sandbox'),
                    src: frame.getAttribute('src'),
                    start: {block: start.blockId, type: start.type,
                            hash: start.initData.includes('hash=')},
                    showing, onScreen, later30, usable: usable(),
                    requests: requests()};
        """)
        assert out == {
            "ignored": ["GET /api/adsun/interstitial"],
            "sandbox": "allow-scripts",
            "src": "/api/adsun/frame",
            "start": {"block": INTERSTITIAL_BLOCK, "type": "start", "hash": False},
            "showing": {"blocked": True, "cls": "entry-ad-loading is-clear"},
            "onScreen": {"blocked": True, "loadingHidden": True},
            "later30": True,
            "usable": True,
            "requests": ["GET /api/adsun/interstitial"],
        }

    @pytest.mark.parametrize("outcome", ["done", "skipped", "not_suitable"])
    def test_closing_the_ad_gives_the_app_back_without_any_reward(
        self, outcome
    ):
        """The SDK settles `show()` when the user closes the ad."""
        out = _entry(f"""
            await page.openMiniApp();
            await ready();
            await report('showing');
            await report('started');
            await report('reward');     // never acted on for an interstitial
            await report('result', {{outcome: '{outcome}'}});
            await advance(60000);       // no verification polling afterwards
            return {{usable: usable(), status: page.status(),
                     requests: requests()}};
        """)
        assert out == {
            "usable": True,
            "status": "",
            "requests": ["GET /api/adsun/interstitial"],
        }

    def test_one_entry_ad_per_app_entry(self):
        out = _entry("""
            await page.openMiniApp();
            await ready();
            await report('result', {outcome: 'done'});
            vm.runInContext('EntryAd.start()', page.ctx);
            await flush();
            return {usable: usable(), requests: requests()};
        """)
        assert out == {"usable": True,
                       "requests": ["GET /api/adsun/interstitial"]}

    def test_only_the_live_entry_frame_is_heard(self):
        out = _entry("""
            await page.openMiniApp();
            await ready();
            const session = startMessage().session;
            const done = {channel: 'tc-adsun', session, type: 'result',
                          outcome: 'done'};
            await fromEntry(done, {origin: 'https://evil.example'});
            await fromEntry(done, {source: {}});
            await fromEntry({...done, session: 'other'});
            await fromEntry({...done, channel: 'other'});
            const stillBlocked = blocked();
            await fromEntry(done);
            return {stillBlocked, usable: usable()};
        """)
        assert out == {"stillBlocked": True, "usable": True}


# ════════════════════════════════════════════════════════════════════
# Failure never leaves the user stuck
# ════════════════════════════════════════════════════════════════════


class TestFailureSafety:

    @pytest.mark.parametrize("answer", [
        "() => [200, {ok: true, enabled: false}]",
        "() => [401, {ok: false, error: 'unauthenticated'}]",
        "() => [404, null]",
        "() => [500, {ok: false}]",
        "() => [200, {ok: true, enabled: true, blockId: '50563'}]",
        "() => [200, {ok: true, enabled: true}]",
        "() => { throw new Error('offline'); }",
    ])
    def test_no_entry_ad_means_no_wait(self, answer):
        out = _entry("""
            await page.openMiniApp();
            return {usable: usable(), frame: !!entryFrame(),
                    requests: requests()};
        """, routes=f"'/api/adsun/interstitial': {answer},")
        assert out == {"usable": True, "frame": False,
                       "requests": ["GET /api/adsun/interstitial"]}

    @pytest.mark.parametrize("outcome", [
        "no_ad", "load_failed", "error", "too_soon", "session_expired",
    ])
    def test_an_ad_that_cannot_be_shown_ends_the_wait(self, outcome):
        out = _entry(f"""
            await page.openMiniApp();
            await ready();
            await report('showing');
            await report('result', {{outcome: '{outcome}'}});
            return {{usable: usable(), requests: requests()}};
        """)
        assert out == {"usable": True,
                       "requests": ["GET /api/adsun/interstitial"]}

    def test_an_unanswered_server_is_given_up_after_5_seconds(self):
        out = _entry("""
            await page.openMiniApp();
            await advance(4999);
            const before = blocked();
            await advance(1);
            return {before, usable: usable(), frame: !!entryFrame()};
        """, routes="'/api/adsun/interstitial': () => new Promise(() => {}),")
        assert out == {"before": True, "usable": True, "frame": False}

    def test_a_late_server_answer_opens_nothing(self):
        out = _entry("""
            await page.openMiniApp();
            await advance(6000);
            return {usable: usable(), frame: !!entryFrame()};
        """, routes="""
            '/api/adsun/interstitial': () => later(5500, [200, {ok: true,
                enabled: true, blockId: 'int-50577'}]),
        """)
        assert out == {"usable": True, "frame": False}

    @pytest.mark.parametrize("steps", [
        "",                                                  # frame silent
        "await ready();",                                    # SDK silent
        "await ready(); await report('showing');",           # no ad appears
    ])
    def test_no_ad_on_screen_after_15_seconds_gives_the_app_back(self, steps):
        out = _entry(f"""
            await page.openMiniApp();
            {steps}
            await advance(14999);
            const before = blocked();
            await advance(1);
            return {{before, usable: usable(), frames: page.body.all(
                'entry-ad-frame').length}};
        """)
        assert out == {"before": True, "usable": True, "frames": 0}

    def test_an_ad_that_never_ends_is_removed_after_2_minutes(self):
        out = _entry("""
            await page.openMiniApp();
            await ready();
            await advance(10000);
            await report('showing');
            await report('started');
            await advance(119999);
            const before = blocked();
            await advance(1);
            return {before, usable: usable()};
        """)
        assert out == {"before": True, "usable": True}

    def test_a_frame_navigated_away_gives_the_app_back(self):
        out = _entry("""
            await page.openMiniApp();
            const load = () => entryFrame().listeners.load.forEach((fn) => fn());
            load();                 // the frame document itself
            const first = blocked();
            load();                 // navigated elsewhere
            return {first, usable: usable()};
        """)
        assert out == {"first": True, "usable": True}


# ════════════════════════════════════════════════════════════════════
# The rewarded button is independent of the entry ad
# ════════════════════════════════════════════════════════════════════


class TestRewardedPathStaysIndependent:

    def test_after_a_failed_entry_ad_the_bot_reward_path_works(self):
        out = _entry("""
            await page.openMiniApp();
            await ready();
            await report('result', {outcome: 'no_ad'});
            page.calls.splice(0);
            page.button().click();
            await flush();
            return {requests: requests(), frames: page.frames().length,
                    status: page.status()};
        """)
        assert out == {
            "requests": ["GET /api/adsun/miniapp", "POST /api/adsun/request"],
            "frames": 0,
            "status": "sent",
        }

    def test_an_in_app_reward_ad_uses_its_own_block(self):
        out = _entry("""
            await page.openMiniApp();
            await ready();
            await report('result', {outcome: 'done'});
            await page.openAd();
            return {block: page.start().data.blockId,
                    entryFrames: page.body.all('entry-ad-frame').length};
        """, routes="""
            '/api/adsun/miniapp': () => [200, {ok: true, enabled: true,
                blockId: '50001', rewardCount: 0, balance: '0.00000000'}],
        """)
        assert out == {"block": "50001", "entryFrames": 0}


def test_index_loads_the_entry_ad_between_the_card_and_the_app():
    html = Path("miniapp/index.html").read_text(encoding="utf-8")
    assert (html.index('src="js/adsun.js"')
            < html.index('src="js/entry-ad.js"')
            < html.index('src="js/app.js"'))

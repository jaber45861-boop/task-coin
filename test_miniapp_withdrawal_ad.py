"""
«السحب» interstitial — browser behaviour (the shipped JavaScript)
=================================================================

Runs the real ``wallet.js``, ``withdrawal.js``, ``profile.js`` and
``ad-placements.js`` in the fake browser of ``test_miniapp_adsun_sdk``:

- every press of «السحب» runs a new ad (placement ``withdrawal_click``)
  and the form opens only after that attempt, whatever its outcome
- repeated taps and repeated callbacks add no ad, form or request
- the ad neither pays nor charges, and the entry ad and the rewarded
  card do not depend on it

Run:
    python -m pytest test_miniapp_withdrawal_ad.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_miniapp_adsun_sdk import _run

SOURCES = {
    "walletDataJs": Path("miniapp/js/wallet-data.js"),
    "walletJs": Path("miniapp/js/wallet.js"),
    "withdrawalJs": Path("miniapp/js/withdrawal.js"),
    "profileJs": Path("miniapp/js/profile.js"),
}

AD = "GET /api/adsun/interstitial/withdrawal_click"
METHODS = "GET /api/withdrawal/methods"
CREATE = "POST /api/withdrawal"

_HELPERS = r"""
    const navigations = [];
    page.ctx.TelegramApp.getUser = () => null;
    page.ctx.Navigation = { init() {}, navigateTo: (p) => navigations.push(p) };
    for (const source of [input.walletDataJs, input.walletJs,
                          input.withdrawalJs, input.profileJs]) {
        vm.runInContext(source, page.ctx);
    }
    page.body.appendChild(vm.runInContext('Wallet.render()', page.ctx));
    await flush();
    page.calls.splice(0);          // the page's own balance read

    const gate = () => page.node('withdrawal-ad');
    const form = () => page.node('withdrawal-overlay');
    // The ad still runs: no form, and everything behind it is inert.
    const waiting = () => !!gate() && !form() && page.body.children
        .filter((el) => el !== gate()).every((el) => el.inert);
    const usable = () => !gate() && page.body.children.every((el) => !el.inert);
    const press = async () => {
        page.node('wallet-withdraw').click();
        await flush();
    };
    const adFrame = (ad = 'withdrawal-ad') => page.node(ad + '-frame');
    const fromAd = async (data, ad) => {
        page.fromFrame(data, { source: adFrame(ad).contentWindow });
        await flush();
    };
    const ready = (ad) => fromAd(
        { channel: 'tc-adsun', session: null, type: 'frame_ready' }, ad);
    const startMessage = (ad) => adFrame(ad).contentWindow.sent[0].data;
    const report = (type, extra = {}, ad) => fromAd(
        { channel: 'tc-adsun', session: startMessage(ad).session, type, ...extra },
        ad);
    const play = async (outcome, ad) => {
        await ready(ad);
        await report('showing', {}, ad);
        await report('started', {}, ad);
        await report('result', { outcome }, ad);
    };
    const requests = () => page.calls.map((c) => c.method + ' ' + c.url);
    const count = (request) => requests().filter((r) => r === request).length;
    const closeForm = () => page.node('withdrawal-close').click();
"""


def _withdraw(body: str, routes: str = "") -> dict:
    """The Wallet page with the «السحب» ad on and the entry ad off."""
    return _run(f"""
        const page = appPage({{
            '/api/adsun/interstitial/withdrawal_click': () => [200, {{ok: true,
                enabled: true, blockId: 'int-50577'}}],
            '/api/adsun/interstitial': () => [200, {{ok: true, enabled: false}}],
            '/api/adsun/miniapp': () => [200, {{ok: true, enabled: false}}],
            '/api/me': () => [200, {{ok: true,
                wallet: {{availableUnits: 500000000}}}}],
            '/api/withdrawal/methods': () => [200, {{ok: true, methods: [
                {{id: 7, category: 'cash', asset: 'EGP', display_name: 'VF'}}]}}],
            '/api/withdrawal': () => later(500, [200, {{ok: true, message: 'ok',
                request: {{request_id: 'r1', amount: '10', fee: '1',
                    native_unit: 'EGP', status: 'pending',
                    display_name: 'VF'}}}}]),
            {routes}
        }});
        {_HELPERS}
        {body}
    """, **SOURCES)


# ════════════════════════════════════════════════════════════════════
# Every press runs the ad, and the form waits for it
# ════════════════════════════════════════════════════════════════════


class TestEveryPress:

    def test_the_form_opens_only_after_the_ad_is_closed(self):
        out = _withdraw("""
            await press();
            const pressed = {waiting: waiting(), requests: requests()};
            await ready();
            const start = startMessage();
            const loading = () => page.node('withdrawal-ad-loading');
            await report('showing');
            const showing = {waiting: waiting(), cls: loading().className};
            await report('started');
            const onScreen = {waiting: waiting(), hidden: loading().hidden};
            await advance(60000);          // the SDK still shows it
            const minuteLater = waiting();
            await report('result', {outcome: 'done'});
            return {pressed,
                    frame: adFrame() ? 'still there' : 'removed',
                    start: {block: start.blockId, type: start.type,
                            hash: start.initData.includes('hash=')},
                    showing, onScreen, minuteLater, usable: usable(),
                    form: !!form(), requests: requests()};
        """)
        assert out == {
            "pressed": {"waiting": True, "requests": [AD]},
            "frame": "removed",
            "start": {"block": "int-50577", "type": "start", "hash": False},
            "showing": {"waiting": True, "cls": "entry-ad-loading is-clear"},
            "onScreen": {"waiting": True, "hidden": True},
            "minuteLater": True,
            "usable": True,
            "form": True,
            "requests": [AD, METHODS],
        }

    def test_each_new_press_runs_a_new_ad(self):
        """Three presses in one app open: nothing is remembered or skipped,
        even when the SDK refuses a back-to-back ad."""
        out = _withdraw("""
            const frames = new Set(), sessions = new Set(), opened = [];
            for (const outcome of ['done', 'done', 'too_soon']) {
                await press();
                await ready();
                frames.add(adFrame());
                sessions.add(startMessage().session);
                const before = waiting();
                await report('result', {outcome});
                opened.push(before && !!form() && usable());
                closeForm();
            }
            return {opened, frames: frames.size, sessions: sessions.size,
                    requests: requests()};
        """)
        assert out == {
            "opened": [True, True, True],
            "frames": 3,
            "sessions": 3,
            "requests": [AD, METHODS] * 3,
        }

    def test_the_entry_ad_does_not_use_up_the_withdrawal_ad(self):
        out = _withdraw("""
            await page.openMiniApp();
            page.ctx.Navigation = {init() {}, navigateTo: () => {}};
            await play('done', 'entry-ad');
            await press();
            const first = waiting();
            await play('done');
            closeForm();
            await press();
            const second = waiting();
            await play('done');
            return {first, second, form: !!form(), requests: requests()};
        """, routes="""
            '/api/adsun/interstitial': () => [200, {ok: true, enabled: true,
                blockId: 'int-50577'}],
        """)
        assert out == {
            "first": True,
            "second": True,
            "form": True,
            "requests": ["GET /api/adsun/interstitial",
                         AD, METHODS, AD, METHODS],
        }

    def test_the_account_shortcut_runs_the_same_ad(self):
        out = _withdraw("""
            page.body.appendChild(
                vm.runInContext('Profile.render()', page.ctx));
            await flush();
            page.calls.splice(0);
            page.node('profile-withdraw-button').click();
            await flush();
            const before = {waiting: waiting(), navigations: [...navigations]};
            await play('done');
            return {before, form: !!form(), requests: requests()};
        """)
        assert out == {
            "before": {"waiting": True, "navigations": ["wallet"]},
            "form": True,
            "requests": [AD, METHODS],
        }


# ════════════════════════════════════════════════════════════════════
# Whatever happens to the ad, the withdrawal continues
# ════════════════════════════════════════════════════════════════════


class TestTheWithdrawalAlwaysContinues:

    @pytest.mark.parametrize("outcome", [
        "done", "skipped", "not_suitable",                  # watched / closed
        "no_ad", "load_failed", "error", "too_soon", "session_expired",
    ])
    def test_however_the_ad_ends_the_form_opens(self, outcome):
        out = _withdraw(f"""
            await press();
            await ready();
            await report('showing');
            const before = waiting();
            await report('result', {{outcome: '{outcome}'}});
            return {{before, usable: usable(), form: !!form(),
                     requests: requests()}};
        """)
        assert out == {"before": True, "usable": True, "form": True,
                       "requests": [AD, METHODS]}

    @pytest.mark.parametrize("answer", [
        "() => [200, {ok: true, enabled: false}]",   # off or ads switched off
        "() => [401, {ok: false, error: 'unauthenticated'}]",
        "() => [404, null]",                         # an older server
        "() => [500, {ok: false}]",
        "() => [200, {ok: true, enabled: true, blockId: '50563'}]",
        "() => [200, {ok: true, enabled: true}]",
        "() => { throw new Error('offline'); }",
    ])
    def test_without_an_ad_the_form_opens_at_once(self, answer):
        out = _withdraw("""
            await press();
            return {usable: usable(), form: !!form(), frame: !!adFrame(),
                    requests: requests()};
        """, routes=f"'/api/adsun/interstitial/withdrawal_click': {answer},")
        assert out == {"usable": True, "form": True, "frame": False,
                       "requests": [AD, METHODS]}

    def test_an_unanswered_server_is_given_up_after_5_seconds(self):
        out = _withdraw("""
            await press();
            await advance(4999);
            const before = waiting();
            await advance(1);
            return {before, usable: usable(), form: !!form()};
        """, routes="""
            '/api/adsun/interstitial/withdrawal_click':
                () => new Promise(() => {}),
        """)
        assert out == {"before": True, "usable": True, "form": True}

    def test_a_late_server_answer_shows_no_ad(self):
        out = _withdraw("""
            await press();
            await advance(6000);
            return {form: !!form(), frame: !!adFrame(), gate: !!gate(),
                    requests: requests()};
        """, routes="""
            '/api/adsun/interstitial/withdrawal_click': () => later(5500,
                [200, {ok: true, enabled: true, blockId: 'int-50577'}]),
        """)
        assert out == {"form": True, "frame": False, "gate": False,
                       "requests": [AD, METHODS]}

    @pytest.mark.parametrize("steps", [
        "",                                                   # frame silent
        "await ready();",                                     # SDK silent
        "await ready(); await report('showing');",            # no ad appears
    ])
    def test_no_ad_on_screen_after_10_seconds_opens_the_form(self, steps):
        out = _withdraw(f"""
            await press();
            {steps}
            await advance(9999);
            const before = waiting();
            await advance(1);
            return {{before, usable: usable(), form: !!form(),
                     frame: !!adFrame()}};
        """)
        assert out == {"before": True, "usable": True, "form": True,
                       "frame": False}

    def test_an_ad_that_never_ends_is_removed_after_2_minutes(self):
        out = _withdraw("""
            await press();
            await ready();
            await advance(3000);
            await report('showing');
            await report('started');
            await advance(119999);
            const before = waiting();
            await advance(1);
            return {before, usable: usable(), form: !!form()};
        """)
        assert out == {"before": True, "usable": True, "form": True}

    def test_a_frame_navigated_away_opens_the_form(self):
        out = _withdraw("""
            await press();
            const load = () => adFrame().listeners.load.forEach((fn) => fn());
            load();                 // the frame document itself
            const before = waiting();
            load();                 // navigated elsewhere
            await flush();
            return {before, usable: usable(), form: !!form()};
        """)
        assert out == {"before": True, "usable": True, "form": True}

    def test_a_frame_that_cannot_be_created_opens_the_form(self):
        out = _withdraw("""
            vm.runInContext(
                "Adsun.host.createFrame = () => { throw new Error('x'); }",
                page.ctx);
            await press();
            return {usable: usable(), form: !!form(), requests: requests()};
        """)
        assert out == {"usable": True, "form": True,
                       "requests": [AD, METHODS]}

    def test_without_the_manager_the_form_opens_directly(self):
        """A missing ad-placements.js must never block a withdrawal."""
        out = _withdraw("""
            let opened = 0;
            const bare = vm.createContext({
                window: {}, WithdrawalUI: { open: () => { opened += 1; } } });
            vm.runInContext(input.walletJs, bare);
            const dispatched = vm.runInContext(
                "Wallet.openAction('withdraw')", bare);
            return {opened, dispatched};
        """)
        assert out == {"opened": 1, "dispatched": True}


# ════════════════════════════════════════════════════════════════════
# Nothing is duplicated, and the ad moves no money
# ════════════════════════════════════════════════════════════════════


class TestNoDuplicates:

    def test_repeated_taps_while_the_ad_runs_add_nothing(self):
        out = _withdraw("""
            await press();
            await ready();
            await press();                      // the page is inert
            await press();
            vm.runInContext("Wallet.openAction('withdraw');"
                + "Wallet.openAction('withdraw')", page.ctx);   // bypass it
            await flush();
            const during = {requests: requests(),
                            screens: page.body.all('withdrawal-ad').length,
                            frames: page.body.all('withdrawal-ad-frame').length};
            await report('result', {outcome: 'done'});
            return {during, forms: page.body.all('withdrawal-overlay').length,
                    requests: requests()};
        """)
        assert out == {
            "during": {"requests": [AD], "screens": 1, "frames": 1},
            "forms": 1,
            "requests": [AD, METHODS],
        }

    def test_repeated_callbacks_open_the_form_once(self):
        out = _withdraw("""
            await press();
            await ready();
            const source = adFrame().contentWindow;
            const load = adFrame().listeners.load;
            const result = {channel: 'tc-adsun', type: 'result',
                            session: startMessage().session, outcome: 'done'};
            for (let i = 0; i < 3; i++) page.fromFrame(result, {source});
            await flush();
            const opened = page.body.all('withdrawal-overlay').length;
            closeForm();                  // the user closes the form, then
            load.forEach((fn) => fn());   // late callbacks of the old ad
            load.forEach((fn) => fn());
            page.fromFrame(result, {source});
            await advance(200000);        // and every timer has passed
            return {opened, reopened: !!form(), requests: requests()};
        """)
        assert out == {"opened": 1, "reopened": False,
                       "requests": [AD, METHODS]}

    def test_one_request_per_confirmation_and_none_before_it(self):
        out = _withdraw("""
            await press();
            await play('done');
            const before = count('POST /api/withdrawal');
            page.node('withdrawal-amount').value = '10';
            page.node('withdrawal-destination').value = '+20100000000';
            page.node('withdrawal-submit').click();
            page.node('withdrawal-submit').click();   // double tap
            await advance(500);
            return {before, creates: count('POST /api/withdrawal'),
                    success: !!page.node('withdrawal-success'),
                    requests: requests()};
        """)
        assert out == {"before": 0, "creates": 1, "success": True,
                       "requests": [AD, METHODS, CREATE]}

    def test_the_server_still_decides_the_request(self):
        out = _withdraw("""
            await press();
            await play('done');
            page.node('withdrawal-amount').value = '10';
            page.node('withdrawal-destination').value = '+20100000000';
            page.node('withdrawal-submit').click();
            await flush();
            return {error: page.node('withdrawal-form-error').textContent,
                    success: !!page.node('withdrawal-success')};
        """, routes="""
            '/api/withdrawal': () => [409, {ok: false,
                error: 'insufficient_balance'}],
        """)
        assert out == {"error": "رصيدك لا يكفي لإتمام هذا السحب",
                       "success": False}

    def test_the_ad_neither_pays_nor_charges(self):
        out = _withdraw("""
            await press();
            await ready();
            await report('showing');
            await report('started');
            await report('reward');     // never acted on for an interstitial
            await report('result', {outcome: 'done'});
            await advance(60000);       // no reward verification polling
            return {status: page.status(), requests: requests()};
        """)
        assert out == {"status": "", "requests": [AD, METHODS]}


# ════════════════════════════════════════════════════════════════════
# Each placement stands alone, and Rewarded is untouched
# ════════════════════════════════════════════════════════════════════


class TestPlacementsStandAlone:

    def test_withdrawal_off_leaves_the_entry_ad_on(self):
        out = _withdraw("""
            await page.openMiniApp();
            page.ctx.Navigation = {init() {}, navigateTo: () => {}};
            const entry = !!adFrame('entry-ad');
            await play('done', 'entry-ad');
            await press();
            return {entry, form: !!form(), ad: !!gate()};
        """, routes="""
            '/api/adsun/interstitial': () => [200, {ok: true, enabled: true,
                blockId: 'int-50577'}],
            '/api/adsun/interstitial/withdrawal_click':
                () => [200, {ok: true, enabled: false}],
        """)
        assert out == {"entry": True, "form": True, "ad": False}

    def test_entry_off_leaves_the_withdrawal_ad_on(self):
        out = _withdraw("""
            await page.openMiniApp();
            page.ctx.Navigation = {init() {}, navigateTo: () => {}};
            const entry = !!page.node('entry-ad');
            await press();
            return {entry, waiting: waiting()};
        """)
        assert out == {"entry": False, "waiting": True}

    def test_the_rewarded_card_keeps_its_own_block(self):
        out = _withdraw("""
            await press();
            await play('done');
            closeForm();
            page.calls.splice(0);
            await page.openAd();
            return {block: page.start().data.blockId,
                    withdrawalFrames:
                        page.body.all('withdrawal-ad-frame').length,
                    requests: requests()};
        """, routes="""
            '/api/adsun/miniapp': () => [200, {ok: true, enabled: true,
                blockId: '50001', rewardCount: 0, balance: '0.00000000'}],
        """)
        assert out == {"block": "50001", "withdrawalFrames": 0,
                       "requests": ["GET /api/adsun/miniapp"]}


def test_index_loads_the_manager_before_the_entry_ad():
    html = Path("miniapp/index.html").read_text(encoding="utf-8")
    assert (html.index('src="js/adsun.js"')
            < html.index('src="js/ad-placements.js"')
            < html.index('src="js/entry-ad.js"')
            < html.index('src="js/app.js"'))

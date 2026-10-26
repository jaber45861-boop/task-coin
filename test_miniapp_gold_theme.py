"""
Gold-theme redesign guards (MT-UI-GOLD)
=======================================

Locks the approved «Premium Black & Gold» Home redesign to the
reference: the LARGE gold-ringed wallet button moved into the hero
card, black/gold frames, neon-green figures, gold primary buttons and
the gold-ringed active navigation tab — plus the guarantees that
nothing beyond presentation changed (no new request, no secret, no
backend/contract change, original palette + guards untouched).

Run:
    python3 -m pytest test_miniapp_gold_theme.py -q
"""

from __future__ import annotations

import os
import re


HOME_JS = "miniapp/js/home.js"
APP_CSS = "miniapp/css/app.css"
INDEX_HTML = "miniapp/index.html"


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _css() -> str:
    return _read(APP_CSS)


def _home() -> str:
    return _read(HOME_JS)


def _gold_layer() -> str:
    """The appended Black & Gold presentation layer."""
    css = _css()
    idx = css.find("MT-UI-GOLD")
    assert idx >= 0, "the MT-UI-GOLD layer must exist"
    return css[idx:]


def _rule(selector: str, token: str = "") -> str:
    """Last rule whose selector is exactly *selector* and that contains
    *token* — so responsive overrides that only resize never win over
    the identity rule under test. Pass the selector WITHOUT the brace."""
    css = _css()
    pattern = re.escape(selector) + r"(?![-\w:.\[(])\s*\{[^}]*\}"
    found = ""
    for match in re.finditer(pattern, css):
        if token in match.group(0):
            found = match.group(0)
    return found


# ── 1. Wallet: large, gold-ringed, top-left of the hero card ──────────

class TestWalletPlacementAndSize:

    def test_wallet_button_is_large(self):
        block = _rule(".wallet-button", "grid-area: wallet")
        assert block, "the gold .wallet-button rule is missing"
        width = re.search(r"width:\s*(\d+)px", block)
        height = re.search(r"height:\s*(\d+)px", block)
        assert width and int(width.group(1)) >= 96, \
            "the Home wallet button must be a large, prominent control"
        assert height and int(height.group(1)) >= 96

    def test_wallet_button_has_gold_ring_and_glow(self):
        block = _rule(".wallet-button", "grid-area: wallet")
        assert "2px solid var(--ui-gold)" in block, \
            "the wallet button must carry the glowing gold ring"
        assert "box-shadow" in block and "ui-gold-glow" in block

    def test_wallet_icon_is_large(self):
        block = _rule(".wallet-button-icon", "width:")
        size = re.search(r"width:\s*(\d+)px", block)
        assert size and int(size.group(1)) >= 56, \
            "the wallet glyph must be enlarged (>= 56px)"

    def test_wallet_label_is_gold(self):
        block = _rule(".wallet-button-label", "var(--ui-gold)")
        assert block, "the wallet label must be gold on black"

    def test_wallet_is_pinned_to_the_left_of_the_hero_card(self):
        layer = _gold_layer()
        idx = layer.find(".page-home .welcome-card {")
        assert idx >= 0, "the gold hero rule is missing"
        hero = layer[idx:layer.find("}", idx) + 1]
        assert "grid-template-areas" in hero, \
            "the hero card must use explicit grid areas"
        assert '"profile wallet"' in hero and '"balance wallet"' in hero, \
            "wallet spans the card's left column (RTL: last column)"
        assert "grid-area: wallet" in _rule(".wallet-button", "grid-area")

    def test_wallet_still_opens_the_wallet_page(self):
        content = _home()
        assert content.count('class="wallet-button"') == 1
        assert "Navigation.navigateTo('wallet')" in content

    def test_hero_card_is_not_overlapped_by_fixed_widths(self):
        """No gold-layer rule may force a width above the 320px floor."""
        for rule in re.findall(r"(?:\.wallet-|\.welcome-)[^{]*\{[^}]*\}", _css()):
            for match in re.finditer(
                r"(?<!max-)(?<!min-)width:\s*(\d+)px", rule
            ):
                assert int(match.group(1)) <= 320, rule


# ── 2. Balance box + metrics: green figures on black/gold ─────────────

class TestBalanceIdentity:

    def test_usdt_value_is_neon_green(self):
        block = _rule(".page-home .welcome-balance-usdt", "var(--ui-green)")
        assert block, "the USDT figure must be neon green"
        assert "ui-green-glow" in block

    def test_egp_value_is_gold(self):
        block = _rule(".page-home .welcome-balance-egp", "var(--ui-gold)")
        assert block, "the EGP figure must be gold"

    def test_balance_box_has_gold_frame_on_black(self):
        block = _rule(".page-home .welcome-balance", "var(--ui-gold-line)")
        assert block, "the balance box must carry the gold frame"
        assert "linear-gradient" in block

    def test_eye_toggle_is_accessible_and_presentation_only(self):
        content = _home()
        assert 'data-testid="home-wallet-eye"' in content
        assert "aria-pressed" in content
        assert "balance-hidden" in content
        # still fetch-free: the values come from the shared source
        assert "fetch(" not in content
        assert "initData" not in content

    def test_metric_cards_are_gold_framed_with_neon_numbers(self):
        item = _rule(".page-home .balance-item", "var(--ui-gold-line-soft)")
        assert item, "the metric cards must carry the gold frame"
        assert _rule(".page-home .balance-value", "var(--ui-green)"), \
            "metric numbers must be neon green"
        assert ">المهام المتاحة<" in _home()
        assert ">المكافآت<" in _home()
        # backend-confirmed values only — the placeholders stay
        assert _home().count("balance-value balance-empty") == 2


# ── 3. Gold primary buttons (guide / add task) ────────────────────────

class TestGoldButtons:

    def test_buttons_are_gold_with_ink_text(self):
        layer = _gold_layer()
        idx = layer.find("linear-gradient(180deg, #FFE27A")
        assert idx >= 0, "the gold button gradient is missing"
        start = layer.rfind("\n\n", 0, idx)
        block = layer[start:layer.find("}", idx) + 1]
        assert ".page-home .guide-open" in block
        assert ".page-home .add-task-cta" in block
        assert "var(--ui-ink-text)" in block, "gold buttons need ink text"
        assert "#FFE9A6" in block, "gold buttons need the light gold edge"

    def test_buttons_keep_their_existing_wiring(self):
        content = _home()
        assert "Guide.open()" in content
        assert "TaskRequestUI.open()" in content
        assert 'data-testid="guide-open"' in content
        assert 'data-testid="add-task-cta"' in content

    def test_focus_visibility_is_kept(self):
        css = _css()
        assert ".wallet-button:focus-visible" in css
        assert ".balance-eye:focus-visible" in css
        assert ".page-home .guide-open:focus-visible" in css


# ── 4. Bottom navigation: black bar + gold active ring ────────────────

class TestGoldNavigation:

    def test_nav_has_gold_hairline_and_round_top(self):
        block = _rule(".app-nav", "var(--ui-gold-line)")
        assert block, "the bottom bar must carry the gold hairline"
        assert "border-radius" in block

    def test_active_tab_gets_a_gold_circle(self):
        block = _rule(".nav-item.active .nav-icon", "var(--ui-gold)")
        assert block, "the active tab must get a gold ring"
        assert "border-radius: 50%" in block
        assert "box-shadow" in block

    def test_three_existing_tabs_are_untouched(self):
        html = _read(INDEX_HTML)
        assert html.count('class="nav-item') == 3
        assert 'class="nav-item active" data-page="home"' in html
        for label in ("الرئيسية", "المهام", "حسابي"):
            assert label in html


# ── 5. Responsive + additive-theme guarantees ─────────────────────────

class TestResponsiveAndAdditive:

    def test_responsive_breakpoints_present(self):
        css = _css()
        assert "@media (max-width: 430px)" in css
        assert "@media (max-width: 340px)" in css
        assert "@media (min-width: 720px)" in css
        assert "@media (min-width: 1024px)" in css

    def test_narrow_screens_stack_the_metric_cards(self):
        css = _css()
        block = css[css.find("@media (max-width: 340px)"):]
        assert "flex-direction: column" in block, \
            "metrics must stack when the screen cannot hold two cards"

    def test_theme_layer_is_additive(self):
        """The original palette/guards keep their declarations."""
        css = _css()
        for token in (
            "--accent-color: #38BDF8",
            "--nav-active-color: #38BDF8",
            "--home-bg: #0B1118",
            "--border-color: #243447",
        ):
            assert token in css, token
        # the first :root block still carries the sky-blue nav colour
        root = css[css.find(":root"):]
        root = root[:root.find("}")]
        assert "--nav-active-color: #38BDF8" in root

    def test_no_secrets_or_backend_tokens_in_the_ui(self):
        for path in (HOME_JS, INDEX_HTML, APP_CSS):
            content = _read(path).lower()
            for token in ("api_key", "api-key", "secret", "bot_token",
                          "bot-token", "authorization: bearer"):
                assert token not in content, f"{token} leaked into {path}"
        assert "fetch(" not in _home()

    def test_ui_files_exist_and_are_non_empty(self):
        for path in (HOME_JS, APP_CSS, INDEX_HTML):
            assert os.path.exists(path)
            assert _read(path).strip(), path

"""
Social Providers registry (Social Accounts — Phase 2/3)
=======================================================

The ONE place that defines the five linkable social platforms and
their adapter contract.  Everything else (routes, Mini App UI, the
task-side linked-account rule) reads this registry instead of
re-declaring provider lists.

Design rules:
- pure metadata + lazy adapter loading: importing this module pulls
  in NO database, NO flask, NO oauth implementation — it can never
  form an import cycle (``social_accounts`` imports it safely)
- the five stable provider ids match ``task_taxonomy``'s provider
  identifiers exactly (``test_social_provider_ids_match_taxonomy``
  pins the cross-module equality) so a task's ``provider`` and a
  link's ``provider`` are the same string
- OAuth behaviour lives in the per-provider modules
  (``youtube_oauth`` / ``x_oauth`` / ``tiktok_oauth`` /
  ``meta_oauth``); this module only names them

Adapter contract (duck-typed; every adapter returned by
:func:`adapter_for` exposes exactly these):

    get_config()                          → config object (fail closed)
    build_authorization_url(config, state, provider) → str
    exchange_code(config, code)           → grant (.access_token,
                                            .refresh_token, .expires_in,
                                            .scopes)
    fetch_identity(access_token, provider)→ (provider_user_id, username,
                                            display_name)
    revoke_token(token)                   → bool (best effort)
    refresh_access_token(config, refresh) → (access, refresh|None,
                                            expires_in) | None

``refresh_access_token`` is optional — a provider without a refresh
flow simply omits it (returns None) and the token layer treats an
expired token as needing a fresh link.
"""

from __future__ import annotations

from dataclasses import dataclass

# ── The five platforms (display order = the reference design) ─────────
PROVIDER_TWITTER = "twitter"   # X
PROVIDER_TIKTOK = "tiktok"
PROVIDER_INSTAGRAM = "instagram"
PROVIDER_YOUTUBE = "youtube"
PROVIDER_FACEBOOK = "facebook"

SOCIAL_PROVIDERS: tuple[str, ...] = (
    PROVIDER_TWITTER,
    PROVIDER_TIKTOK,
    PROVIDER_INSTAGRAM,
    PROVIDER_YOUTUBE,
    PROVIDER_FACEBOOK,
)
SOCIAL_PROVIDER_SET: frozenset[str] = frozenset(SOCIAL_PROVIDERS)


@dataclass(frozen=True)
class ProviderMeta:
    """Display + capability metadata for one platform card."""

    id: str
    label: str            # Latin brand label (card title)
    label_ar: str         # Arabic name
    description: str      # short card description (Arabic)
    badge: str            # card badge text (the reference design uses «ضروري»)
    env_client_id: str    # env var holding the OAuth client id/key
    env_client_secret: str
    env_redirect_uri: str
    scopes: str           # documented OAuth scopes (space separated)
    supports_refresh: bool
    # Instagram's Graph API only exposes PROFESSIONAL (Business/
    # Creator) accounts linked to a Facebook Page — personal profiles
    # are not representable; the card and the docs must say so.
    requires_professional_account: bool = False


PROVIDER_META: dict[str, ProviderMeta] = {
    PROVIDER_TWITTER: ProviderMeta(
        id=PROVIDER_TWITTER,
        label="X",
        label_ar="إكس (تويتر)",
        description="ربط حسابك في X للمهام الاجتماعية",
        badge="ضروري",
        env_client_id="X_CLIENT_ID",
        env_client_secret="X_CLIENT_SECRET",
        env_redirect_uri="X_REDIRECT_URI",
        scopes="users.read offline.access",
        supports_refresh=True,
    ),
    PROVIDER_TIKTOK: ProviderMeta(
        id=PROVIDER_TIKTOK,
        label="TikTok",
        label_ar="تيك توك",
        description="ربط حسابك في TikTok للمهام الاجتماعية",
        badge="ضروري",
        env_client_id="TIKTOK_CLIENT_KEY",
        env_client_secret="TIKTOK_CLIENT_SECRET",
        env_redirect_uri="TIKTOK_REDIRECT_URI",
        scopes="user.info.basic",
        supports_refresh=True,
    ),
    PROVIDER_INSTAGRAM: ProviderMeta(
        id=PROVIDER_INSTAGRAM,
        label="Instagram",
        label_ar="إنستغرام",
        description="يتطلب حساب Instagram Professional "
                    "(Business/Creator) مرتبطًا بصفحة Facebook",
        badge="ضروري",
        env_client_id="META_APP_ID",
        env_client_secret="META_APP_SECRET",
        env_redirect_uri="META_REDIRECT_URI",
        scopes="public_profile pages_show_list instagram_basic",
        supports_refresh=False,
        requires_professional_account=True,
    ),
    PROVIDER_YOUTUBE: ProviderMeta(
        id=PROVIDER_YOUTUBE,
        label="YouTube",
        label_ar="يوتيوب",
        description="ربط قناتك في YouTube للمهام الاجتماعية",
        badge="ضروري",
        env_client_id="YOUTUBE_CLIENT_ID",
        env_client_secret="YOUTUBE_CLIENT_SECRET",
        env_redirect_uri="YOUTUBE_REDIRECT_URI",
        scopes="https://www.googleapis.com/auth/youtube.readonly",
        supports_refresh=True,
    ),
    PROVIDER_FACEBOOK: ProviderMeta(
        id=PROVIDER_FACEBOOK,
        label="Facebook",
        label_ar="فيسبوك",
        description="ربط حسابك في Facebook (عبر تطبيق Meta المشترك)",
        badge="ضروري",
        env_client_id="META_APP_ID",
        env_client_secret="META_APP_SECRET",
        env_redirect_uri="META_REDIRECT_URI",
        scopes="public_profile",
        supports_refresh=False,
    ),
}


def is_social_provider(provider: object) -> bool:
    """True for exactly the five linkable platforms."""
    return isinstance(provider, str) and provider in SOCIAL_PROVIDER_SET


def meta_for(provider: str) -> ProviderMeta:
    """Display metadata for a provider (raises KeyError if unknown)."""
    return PROVIDER_META[provider]


class _YouTubeAdapter:
    """Uniform adapter over the existing ``youtube_oauth`` module.

    YouTube's integration is reused AS-IS (SA-YT-01) — this wrapper
    only maps its channel-oriented names onto the shared contract
    (``fetch_channel`` → ``fetch_identity``, a fixed 2-arg authorize
    URL builder → the 3-arg contract).  No Google logic is duplicated.
    """

    @staticmethod
    def get_config():
        import youtube_oauth
        return youtube_oauth.get_config()

    @staticmethod
    def build_authorization_url(config, state, provider=None):
        import youtube_oauth
        return youtube_oauth.build_authorization_url(config, state)

    @staticmethod
    def exchange_code(config, code):
        import youtube_oauth
        return youtube_oauth.exchange_code(config, code)

    @staticmethod
    def fetch_identity(access_token, provider=None):
        import youtube_oauth
        channel = youtube_oauth.fetch_channel(access_token)
        return (channel.channel_id, channel.handle, channel.title)

    @staticmethod
    def revoke_token(token):
        import youtube_oauth
        return youtube_oauth.revoke_token(token)

    @staticmethod
    def refresh_access_token(config, refresh_token):
        # Google issues a new access token from the refresh token via
        # the SAME token endpoint; youtube_oauth historically never
        # needed it (link-time identity only), so the generic refresh
        # path lives here without touching the legacy module.
        import youtube_oauth
        if not refresh_token:
            return None
        status, body = youtube_oauth._http_post_form(
            youtube_oauth.TOKEN_ENDPOINT,
            {
                "refresh_token": refresh_token,
                "client_id": config.client_id,
                "client_secret": config.client_secret,
                "grant_type": "refresh_token",
            },
        )
        access_token = body.get("access_token")
        if status != 200 or not access_token:
            return None
        raw_expires = body.get("expires_in")
        try:
            expires_in = int(raw_expires) if raw_expires is not None else None
        except (TypeError, ValueError):
            expires_in = None
        return (
            access_token,
            body.get("refresh_token") or refresh_token,
            expires_in,
        )


def adapter_for(provider: str):
    """Return the OAuth adapter for ``provider`` (lazy import).

    Raises:
        ValueError: unknown provider.
        ImportError: the adapter module is missing (fails closed).
    """
    if provider not in SOCIAL_PROVIDER_SET:
        raise ValueError(f"unsupported social provider: {provider!r}")
    if provider == PROVIDER_YOUTUBE:
        return _YouTubeAdapter()
    if provider == PROVIDER_TWITTER:
        import x_oauth
        return x_oauth
    if provider == PROVIDER_TIKTOK:
        import tiktok_oauth
        return tiktok_oauth
    # instagram + facebook share ONE Meta app / one module
    import meta_oauth
    return meta_oauth

"""Django settings for the manager-tool migration target.

Loaded values come from a .env file at the project root (see .env.template
in the parent repo). Production sets MANAGER_TOOL_ENV=prod which gates
DEBUG off and enforces the security headers documented in
.streamlit/config.toml's AUDIT L12 comment block.
"""

import os
from pathlib import Path

import environ
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration


BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    MANAGER_TOOL_ENV=(str, "dev"),
    SENTRY_DSN=(str, ""),
)
# scripts/validate_render_blueprint.py boots this module with ONLY the env
# keys a render.yaml service declares; a local .env would silently fill
# the gaps and pass a service that crashes on Render.
if not os.environ.get("MT_IGNORE_DOTENV"):
    environ.Env.read_env(BASE_DIR / ".env")

IS_PROD = env("MANAGER_TOOL_ENV") == "prod"
DEBUG = not IS_PROD

# Fail-closed: in prod, refuse to start if the per-tenant config encryption
# key is missing. The Config table stores SMTP creds and Anthropic API
# keys Fernet-encrypted by core/services/encryption.py — a missing key
# would either silently store new values plaintext or 500 on first read
# of an encrypted row. Either is unacceptable on a multi-tenant deploy.
# Mirrors Streamlit's L12 / M9 audit guarantee that the cutover migrated
# us off Streamlit was supposed to preserve. Dev is exempt — encryption
# auto-generates a per-checkout keyfile in non-prod (see encryption.py).
if IS_PROD and not os.environ.get("CONFIG_ENCRYPTION_KEY"):
    raise RuntimeError(
        "CONFIG_ENCRYPTION_KEY is required when MANAGER_TOOL_ENV=prod"
    )

SECRET_KEY = env("DJANGO_SECRET_KEY")
ALLOWED_HOSTS = env("DJANGO_ALLOWED_HOSTS")

# Render injects RENDER_EXTERNAL_HOSTNAME at runtime. Add it to
# ALLOWED_HOSTS and CSRF_TRUSTED_ORIGINS automatically so the deploy
# works without the user having to know the hostname up front.
_render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if _render_host and _render_host not in ALLOWED_HOSTS:
    ALLOWED_HOSTS = list(ALLOWED_HOSTS) + [_render_host]

CSRF_TRUSTED_ORIGINS = []
if _render_host:
    CSRF_TRUSTED_ORIGINS.append(f"https://{_render_host}")


# --- Apps + middleware --------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "django_htmx",
    "core",
    "coaching",
]

SITE_ID = 1

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
    "core.middleware.ManagerBridgeMiddleware",
]

ROOT_URLCONF = "mt.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "mt.wsgi.application"


# --- Database -----------------------------------------------------------

DATABASES = {"default": env.db("DATABASE_URL")}
# Persistent connections: gunicorn runs gthread (2 workers x 4 threads,
# see render.yaml) and each thread holds its own connection. Reuse them
# for 60s instead of reconnecting per request; health-check before reuse
# because Neon can drop idle connections server-side.
DATABASES["default"]["CONN_MAX_AGE"] = 60
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True


# --- Auth ---------------------------------------------------------------

AUTHENTICATION_BACKENDS = [
    # allauth's backend handles email + password AND its social providers.
    # Django's plain ModelBackend is intentionally absent so every login
    # (password included) goes through allauth's account checks.
    "allauth.account.auth_backends.AuthenticationBackend",
]

# allauth >= 0.61 settings
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*"]
ACCOUNT_EMAIL_VERIFICATION = "none"
# Login is email + password (allauth's own LoginView at /accounts/login/).
# Signup stays locked at the framework level: the email-iexact bridge
# middleware makes any open signup an account-takeover surface — register
# with a known manager's email and inherit their tenant data. See
# core/auth_adapter.py. Passwords for existing accounts are provisioned
# with `manage.py set_manager_password`.
ACCOUNT_ADAPTER = "core.auth_adapter.ClosedSignupAdapter"
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APP": {
            "client_id": env("GOOGLE_OAUTH_CLIENT_ID", default=""),
            "secret": env("GOOGLE_OAUTH_CLIENT_SECRET", default=""),
            "key": "",
        },
        "SCOPE": ["profile", "email"],
        "AUTH_PARAMS": {"access_type": "online"},
    },
}
LOGIN_REDIRECT_URL = "/dashboard/"
LOGOUT_REDIRECT_URL = "/"
# Email + password is the primary sign-in. @login_required sends anonymous
# users to allauth's login form at /accounts/login/. Google stays mounted
# as a secondary option (landing + login page link) until Phase 3 removes
# the provider; SOCIALACCOUNT_LOGIN_ON_GET starts that flow on GET.
LOGIN_URL = "/accounts/login/"
SOCIALACCOUNT_LOGIN_ON_GET = True

# Complexity policy for every password-setting path: allauth's change form
# and the set_manager_password command (which calls validate_password
# explicitly). 12 chars minimum plus Django's stock common-password /
# numeric / user-similarity checks.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# --- Outbound email + self-serve password reset --------------------------

# Account mail (allauth's password reset) goes through Resend's HTTP API, not
# SMTP: it has to work for a manager who has never configured an app password,
# and it should come from a domain we control. Calendar invites and the weekly
# digest keep using each manager's own SMTP account (they are supposed to come
# from that manager's mailbox) — see core/services/email.py.
EMAIL_BACKEND = "core.email_backend.ResendEmailBackend"
# Resend API key (re_...). Without it account mail is dropped with an ERROR log
# rather than a 500 — see core/email_backend.py. Deliberately optional so a
# missing key cannot stop the app from booting.
# Absolute origin for links in emails (the weekly digest). Defaulted, so
# it is deliberately not declared in render.yaml.
SITE_URL = env("SITE_URL", default="https://manager-tool-django.onrender.com").rstrip("/")

EMAIL_API_KEY = env("EMAIL_API_KEY", default="")
# Must be an address on a domain verified in Resend (SPF/DKIM); an unverified
# domain is rejected with HTTP 403. Replies go to the manager's own mailbox
# via the Reply-To the backend sets.
DEFAULT_FROM_EMAIL = env(
    "DEFAULT_FROM_EMAIL", default="Manager Tool <no-reply@localhost>",
)
# Operator smoke tests can mail an address that has no Manager row by listing
# it here (comma-separated). Empty = known managers only.
EMAIL_API_ALLOWED_RECIPIENTS = env("EMAIL_API_ALLOWED_RECIPIENTS", default="")
EMAIL_TIMEOUT = 10  # HTTP request timeout for account mail (reset links)
# A reset link is a bearer credential for a session on HR-sensitive data;
# one hour instead of Django's 3-day default.
PASSWORD_RESET_TIMEOUT = 3600
# Sign the manager in after a successful reset, landing on /dashboard/.
ACCOUNT_LOGIN_ON_PASSWORD_RESET = True
# Never promise mail we cannot send: allauth's unknown-account notice goes to
# an address with no Manager row, hence no SMTP account to send from (the
# backend drops it) — and unsolicited mail to strangers is a spam vector.
ACCOUNT_EMAIL_UNKNOWN_ACCOUNTS = False
ACCOUNT_EMAIL_SUBJECT_PREFIX = "[Manager Tool] "
# Reset requests are already throttled by allauth; tighten the default
# (20/m/ip,5/m/key). NOTE: there is no shared cache configured, so limits are
# enforced per gunicorn worker (LocMemCache), i.e. effectively x2 in prod.
ACCOUNT_RATE_LIMITS = {"reset_password": "10/m/ip,3/m/key"}


# --- Sessions ------------------------------------------------------------

# 24h sliding idle window: the app holds HR-sensitive notes, so an
# abandoned browser session should expire within a day of last use
# rather than living for Django's default two weeks.
SESSION_COOKIE_AGE = 86400
SESSION_SAVE_EVERY_REQUEST = True


# --- Logging --------------------------------------------------------------

# Explicit console logging so app loggers (core.*, coaching.*) reach
# Render's log stream at INFO+ with a consistent timestamped format.
# Without this, app-level logger.info calls are swallowed entirely and
# WARNING+ only surfaces via Python's bare last-resort handler.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "console": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "console",
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}


# --- Internationalization ----------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/New_York"
USE_I18N = True
USE_TZ = True


# --- Static files (WhiteNoise) -----------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Source assets: compiled Tailwind (static/css/tw.css — committed for
# dev, rebuilt on every Render deploy) and vendored htmx.
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
# stdlib mimetypes doesn't know .webmanifest; without this the PWA
# manifest (roadmap PR 7) is served application/octet-stream and some
# browsers refuse to install.
WHITENOISE_MIMETYPES = {".webmanifest": "application/manifest+json"}
# The manifest's icon srcs are UNhashed /static/icons/... paths (a
# static JSON file can't run {% static %}). They only resolve because
# WHITENOISE_KEEP_ONLY_HASHED_FILES defaults to False, keeping the
# original-name files in collectstatic output. Do not flip that setting
# on — it would silently 404 every PWA icon.


# --- Security headers (AUDIT L12 parity from .streamlit/config.toml) ---

# Always-on, harmless in dev:
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
X_FRAME_OPTIONS = "DENY"

# Production-only — break local dev if forced on:
SECURE_HSTS_SECONDS = 63072000 if IS_PROD else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = IS_PROD
SECURE_HSTS_PRELOAD = IS_PROD
SECURE_SSL_REDIRECT = IS_PROD
SESSION_COOKIE_SECURE = IS_PROD
CSRF_COOKIE_SECURE = IS_PROD
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https") if IS_PROD else None


# --- Observability (Sentry — wired in Phase 1 per gate) -----------------

SENTRY_DSN = env("SENTRY_DSN")
if SENTRY_DSN:
    # Local import: importing core.* at module top forces the app to
    # load before Django finishes settings parsing.
    from core.utils import sentry_before_send

    # A malformed DSN (typo, partial paste, placeholder like
    # "PASTE_VALUE_HERE") raises BadDsn from sentry_sdk. Without this
    # guard the exception bubbles out of settings.py, Django can't
    # import, and every gunicorn worker / cron run exits 1. Caught the
    # purge-deleted-members cron with this on 2026-05-25 23:48 UTC
    # during the post-PR-#107 env-var paste pass. We'd rather ship
    # without observability than have the whole service refuse to
    # start — log a warning instead.
    import logging

    try:
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration()],
            traces_sample_rate=0.1,
            send_default_pii=False,
            # Both default ON in sentry-sdk 2.x. Frame locals and request
            # bodies here are journal text, 1:1 notes and the prompt sent
            # to Claude, with real names. before_send strips them too.
            include_local_variables=False,
            max_request_body_size="never",
            environment=env("MANAGER_TOOL_ENV"),
            before_send=sentry_before_send,
            # Performance transactions skip before_send entirely and carry
            # request.query_string + headers (/search/?q=<name>).
            before_send_transaction=sentry_before_send,
        )
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Sentry init failed (%s); continuing without Sentry", e,
        )


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

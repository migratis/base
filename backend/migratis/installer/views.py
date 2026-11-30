"""
installer/views.py
------------------
Endpoints that proxy auth to a remote Migratis generator instance,
list the user's generated applications, download them and install
the backend portion directly into this base project.

Endpoints (all under /backend/api/installer/):
    POST   /connect              — authenticate against Migratis, store session
    DELETE /connect              — clear stored session
    GET    /session              — check whether a session is stored
    GET    /apps                 — list generated apps from Migratis
    POST   /install/{id}         — download ZIP + apply backend files + migrate
    GET    /agent-guide          — self-describing install procedure for agents
                                   (machine JSON; also in OpenAPI info.description)
    POST   /install-package      — apply a caller-held ZIP directly (agent lane,
                                   no Migratis round-trip — Model B)
    POST   /upgrade-package      — in-place upgrade from a caller-held ZIP
    GET    /frontend-zip/{id}    — stream frontend-only ZIP for manual extraction
    GET    /installed            — list modules currently installed in this project
    POST   /uninstall/{module}   — remove a previously installed module
    POST   /upgrade/{id}/preview — dry-run: the changes an upgrade would apply
    POST   /upgrade/{id}         — upgrade an installed module keeping its data

Design: the installer never patches settings.py, api/views.py, App.js, or
MenuLeft.js. Instead it:
  - Writes  settings_patches/<module>.py        → auto-exec'd by settings.py
  - Writes  settings_patches/<module>_additions.json  → source for registry
  - Rewrites frontend/src/module_registry.js   → consumed by App.js + MenuLeft.js
"""

import base64
import hmac
import io
import json
import keyword
import os
import re
import unicodedata
import shutil
import subprocess
import zipfile
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path

import requests as http_requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from ninja import Router

from .agent_guide import build_installer_guide

router = Router()


@router.get('/agent-guide', auth=None)
def installer_agent_guide(request):
    """Self-describing install procedure for an autonomous agent that already
    holds a generated package. Public (no auth, like /status) so the agent can
    discover HOW to install before it does anything. The same content rides in
    the base OpenAPI info.description; both render from installer/agent_guide.py
    so they never drift. /install-package and /upgrade-package implement it."""
    return JsonResponse(build_installer_guide())

# settings.py defines this (default `https://migratis.ai`); the fallback here
# matches it rather than naming a Migratis on the developer's own machine.
MIGRATIS_BACKEND_URL = getattr(settings, 'MIGRATIS_BACKEND_URL', 'https://migratis.ai')

# Migratis' trusted-device cookie: once a 2FA code is verified with
# remember_device, Migratis sets this cookie and subsequent logins skip 2FA for
# TRUST_DAYS. The installer talks to Migratis over a fresh server-side
# requests.Session per connect, so it must persist this cookie itself and replay
# it on login — otherwise every connect re-prompts for a code. Mirrors
# migratis.user.views.TFA_COOKIE_NAME / TFA_COOKIE_DURATION.
MIGRATIS_TFA_COOKIE     = 'tfa_verified'
MIGRATIS_TFA_TRUST_DAYS = 7

_FRAMEWORK_MODULES = frozenset([
    'user', 'i18n', 'cookie', 'support', 'subscription', 'stripe_payment', 'credits',
    'routing', 'generator', 'installer',
])

# Framework routers that modules may activate in api/views.py. Each tuple is
# (app key, router var name, views module path, mount path). i18n and cookie are
# always-on in the base project; the rest are toggled by install/uninstall.
_FRAMEWORK_ROUTERS = [
    ('user',         'user_router',         'migratis.user.views',         '/user/'),
    ('i18n',         'i18n_router',         'migratis.i18n.views',         '/i18n/'),
    ('cookie',       'cookie_router',       'migratis.cookie.views',       '/cookie/'),
    ('support',      'support_router',      'migratis.support.views',      '/support/'),
    ('subscription', 'subscription_router', 'migratis.subscription.views', '/subscription/'),
    ('stripe_payment', 'stripe_payment_router', 'migratis.stripe_payment.views', '/billing/'),
    ('credits',      'credits_router',      'migratis.credits.views',      '/credits/'),
    ('routing',      'routing_router',      'migratis.routing.views',      '/routing/'),
    # `datasource` reached every OTHER place on the activation rail — api/views.py
    # carries its commented import and add_router, settings.js carries the flag,
    # _FRONTEND_FLAGS names it — and not this one. Both syncs iterate THIS list,
    # so the router was never mounted and _installed_framework_apps could never
    # report the app active, which pinned DATASOURCE to false on every install:
    # an application that declared a source got a form with no lookup button and
    # a backend with no endpoint behind it.
    ('datasource',   'datasource_router',   'migratis.datasource.views',   '/datasource/'),
    # Calculated tables: Recalculate and the strip's status (SCOPE_calculated_tables.md@753d52c §9).
    ('derive',       'derive_router',       'migratis.derive.views',       '/derive/'),
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _session(request):
    cookies  = request.session.get('migratis_cookies')
    base_url = request.session.get('migratis_url', MIGRATIS_BACKEND_URL)
    if not cookies:
        return None, base_url
    s = http_requests.Session()
    s.cookies.update(cookies)
    return s, base_url


def _err(key, msg):
    return JsonResponse({'detail': [{key: [msg]}]}, status=400)


def _clear_migratis_session(request):
    """Drop the stored Migratis session cookies after the upstream rejects them.
    Keeps `migratis_url` so the login form can prefill the instance. This makes
    /session report disconnected, so the UI shows login instead of failures."""
    request.session.pop('migratis_cookies', None)
    request.session.modified = True


def _session_expired_response():
    return JsonResponse({'detail': [{'session': ['not-connected']}]}, status=401)


def _backend_autoreloads() -> bool:
    """True when the Django dev server's autoreloader is active, so rewriting
    api/views.py (done last in _apply_package) restarts the worker automatically
    and the deferred migrate runs on its own — no manual restart needed. The
    autoreloader runs the request-handling worker with RUN_MAIN=true; production
    WSGI servers (gunicorn/uwsgi behind nginx) do not set it, so a restart is
    required there."""
    return os.environ.get('RUN_MAIN') == 'true'


def _patches_dir(backend_root: Path) -> Path:
    return backend_root / 'settings_patches'


def _volume_owner(backend_root: Path):
    """Return (uid, gid) of the backend volume root — i.e. the host user."""
    st = backend_root.stat()
    return st.st_uid, st.st_gid


def _chown_tree(path: Path, uid: int, gid: int):
    """Recursively chown path to uid:gid."""
    try:
        os.chown(path, uid, gid)
        if path.is_dir():
            for child in path.rglob('*'):
                try:
                    os.chown(child, uid, gid)
                except OSError:
                    pass
    except OSError:
        pass


def _fix_backend_py(content: bytes, module: str, name: str = '') -> bytes:
    """
    Normalise known AI slip-ups in generated backend Python before it lands
    on disk:
      - `backend.<module>` dotted paths (`backend/` is the working directory,
        not a package) — in apps.py this crashes the whole app registry at
        the next reload. Targeted to the module name so legitimate strings
        are never touched; migration files keep the broader historical fix.
      - `from ninja.files import File` → `from ninja import File`.
    """
    if '/migrations/' in name:
        content = content.replace(b'backend.', b'')
    else:
        content = content.replace(
            f'backend.{module}'.encode(), module.encode(),
        )
    return content.replace(
        b'from ninja.files import File',
        b'from ninja import File',
    )


def _validate_package_python(zf, module: str) -> list:
    """
    Pre-flight: compile-check every backend .py in the package (after the
    same _fix_backend_py transforms that would land on disk). Returns a list
    of '<path>: line N: <msg>' strings — non-empty means the package must NOT
    be applied: writing a syntactically broken views.py/models.py crashes the
    running app at the next autoreload (app-8 v6 shipped an annotated lambda).
    """
    errors = []
    for name in zf.namelist():
        if not (name.startswith('backend/') and name.endswith('.py')):
            continue
        content = _fix_backend_py(zf.read(name), module, name)
        try:
            compile(content.decode('utf-8', errors='replace'), name, 'exec')
        except SyntaxError as exc:
            errors.append(f'{name}: line {exc.lineno}: {exc.msg}')
    return errors


def _get_installed_modules(backend_root: Path) -> list:
    """Return modules that correspond to an actually-installed app — i.e. a
    settings_patches/<module>.py paired with a <module>_manifest.json. Managed
    internal patches (e.g. zzz_language.py, written by _write_language_patch) have
    no manifest, so they are not mistaken for installed apps."""
    d = _patches_dir(backend_root)
    if not d.exists():
        return []
    return sorted(
        p.stem for p in d.glob('*.py')
        if p.stem != '__init__'
        and p.stem not in _FRAMEWORK_MODULES
        and (d / f'{p.stem}_manifest.json').exists()
    )


def _module_name(name: str) -> str:
    """Mirror Migratis' generator module-name derivation so installed apps can be
    matched against the remote app list (which doesn't expose the module name).

    A copy of `migratis.generator.module_naming.module_name` — two repos share no
    code, so this is a copy on purpose, and it has to move whenever that one
    does. What it produces must be a **Python identifier**: the value is a
    directory, an `INSTALLED_APPS` entry, an import path and a Django
    `app_label`. It only swapped spaces and hyphens, so an application called
    "My Films & Series Vault" generated `my_films_&_series_vault` and the
    package pre-flight below rejected its own `apps.py` (ticket #7).

    Accented letters are kept deliberately: PEP 3131 makes them valid, so they
    were never broken, and renaming them would rename an installed module.
    """
    text = unicodedata.normalize('NFKC', (name or '').strip().lower())
    # "May this character appear in an identifier" — the right question at every
    # position. A digit may; it just may not start one, handled once below.
    slug = re.sub(r'_+', '_',
                  ''.join(c if ('_' + c).isidentifier() else '_' for c in text)).strip('_')
    if not slug:
        return 'generated_app'
    if not slug[0].isidentifier():
        slug = f'app_{slug}'
    if keyword.iskeyword(slug) or keyword.issoftkeyword(slug):
        slug = f'{slug}_app'
    return slug


def _rebuild_registry(backend_root: Path, frontend_root: Path):
    """
    Regenerate module_registry.js from all *_additions.json files
    in settings_patches/. Called after every install and uninstall.

    Menu items keep their `min_list_role` and the per-module role ladder
    (from the manifest) is exported as `moduleRoles`, so MenuLeft can hide
    entries the viewer's role may not list — the same navigation rule the
    sandbox applies. Dropping these here was why anonymous visitors saw
    every entity tab.

    Returns what the landing route resolved to — `{path, module, label,
    displaced}` — or None when there is no frontend volume to write. A page
    that declared `is_home` and did not win is in `displaced`, so the caller
    can say so; nothing here decides how loudly.
    """
    registry_path = frontend_root / 'module_registry.js'
    if not registry_path.exists():
        return None  # frontend volume not mounted

    # Match the leading `const X = lazyWithRetry(() => import('path')` prefix
    # only — newer generator output appends a `.then(m => ({ default: ... }))`
    # named→default coercion (AI containers use named exports), so anchoring the
    # whole line with `$` silently dropped every import. We capture name + path
    # for the module separator / routes and keep the original statement verbatim
    # so the coercion survives.
    import_re = re.compile(
        r"^const (\w+) = lazyWithRetry\(\(\) => import\('([^']+)'\)"
    )
    route_re = re.compile(r'path="([^"]+)"[^>]*element=\{<(\w+)\s*/?>}')

    all_imports = []   # [(component_name, import_path, statement), ...]
    all_routes  = []   # [(url_path, component_name), ...]
    all_menu    = []   # [{"label", "path", "min_list_role", "module"}, ...]
    all_roles   = {}   # {module: {ranks, anonymous, default_auth, privileged}}
    # Composed pages, D1 — a page may be its module's landing route. The menu
    # item carries `is_home`; every claim is collected here so the conflict is
    # RESOLVED (last installed wins) rather than silently dropped, which is the
    # same failure as a declaration accepted and ignored.
    home_claims = []   # [{"module", "path", "label", "at"}, ...]
    # An application's theme (SCOPE_artifact_reference.md@b8b5681 §4.5, D8): one shell,
    # one theme — the most recently installed module that declares one wins,
    # and the others are named so the install response can say so.
    theme_claims = []  # [{"module", "theme", "at"}, ...]

    patches_dir = _patches_dir(backend_root)
    for additions_file in sorted(patches_dir.glob('*_additions.json')):
        additions = json.loads(additions_file.read_text())
        module    = additions.get('module', additions_file.stem.replace('_additions', ''))

        # Namespace every component identifier with its module. Two installed
        # apps that share an entity name (e.g. both define "Category") would
        # otherwise emit two top-level `const Category` declarations into the
        # same module — a hard JS SyntaxError that breaks the whole bundle.
        # `rename` maps the bundle's local name → module-qualified name so the
        # routes below reference the same renamed binding.
        rename = {}
        for imp in additions.get('imports', []):
            stmt = imp.strip()
            m = import_re.match(stmt)
            if m:
                orig, imp_path = m.group(1), m.group(2)
                qual = f"{module}_{orig}"
                rename[orig] = qual
                stmt = stmt.replace(f"const {orig} ", f"const {qual} ", 1)
                all_imports.append((qual, imp_path, stmt))

        for route in additions.get('routes', []):
            m = route_re.search(route)
            if m:
                all_routes.append((m.group(1), rename.get(m.group(2), m.group(2))))

        if isinstance(additions.get('theme'), dict) and additions['theme']:
            theme_claims.append({'module': module, 'theme': additions['theme'],
                                 'at': additions_file.stat().st_mtime})

        for item in additions.get('menu_items', []):
            if item.get('is_home'):
                home_claims.append({
                    'module': module,
                    'path':   item.get('path', ''),
                    'label':  item.get('label', ''),
                    # Install order, not alphabetical order: the glob above is
                    # sorted by name, and "last installed" is a fact about when
                    # the additions file was written.
                    'at':     additions_file.stat().st_mtime,
                })
            all_menu.append({
                'label':         item.get('label', ''),
                'path':          item.get('path', ''),
                'min_list_role': item.get('min_list_role', ''),
                # Per-entity menu icon (name from generator MENU_ICONS); MenuLeft
                # maps it to a react-icon, falling back to grid when absent.
                'icon':          item.get('icon', ''),
                'module':        module,
                # SCOPE_application_menu.md §5 — the heading this entry sits
                # under, or None. An additions file written before groups
                # existed has none and renders flat, as it always did.
                'group':         item.get('group') or None,
            })

        # Role ladder from the module's manifest — same derivation as the
        # generated roles.py (anonymous tier, lowest non-anonymous default,
        # highest rank privileged).
        manifest = _read_installed_manifest(backend_root, module) or {}
        roles    = manifest.get('roles') or []
        if roles:
            all_roles[module] = {
                'ranks':        {r['name']: r['rank'] for r in roles},
                'anonymous':    next((r['name'] for r in roles if r.get('is_anonymous')),
                                     roles[0]['name']),
                'default_auth': next((r['name'] for r in roles if not r.get('is_anonymous')),
                                     roles[-1]['name']),
                'privileged':   roles[-1]['name'],
            }

    lines = []
    if all_imports:
        lines.append("import { lazyWithRetry } from './common/tools/lazyWithRetry';")
        lines.append('')
        prev_module = None
        for name, imp_path, stmt in all_imports:
            # Add a comment separator when the module changes
            module_guess = imp_path.split('/')[1] if imp_path.startswith('./') else ''
            if module_guess != prev_module:
                lines.append(f"// ── {module_guess} ──")
                prev_module = module_guess
            # Emit verbatim so the named→default coercion (.then(...)) survives.
            lines.append(stmt if stmt.endswith(';') else stmt + ';')
        lines.append('')

    routes_js = ',\n  '.join(
        f'{{ path: "{p}", Component: {c} }}' for p, c in all_routes
    ) if all_routes else ''
    lines.append(f"export const moduleRoutes = [{f'{chr(10)}  {routes_js},{chr(10)}' if routes_js else ''}];")
    lines.append('')

    # JSON-encoded, not interpolated: a label is the owner's own words, and a
    # quote in one ("Cours d'été") used to end the string literal mid-word.
    menu_js = ',\n  '.join(
        json.dumps(item, ensure_ascii=False) for item in all_menu
    ) if all_menu else ''
    lines.append(f"export const moduleMenuItems = [{f'{chr(10)}  {menu_js},{chr(10)}' if menu_js else ''}];")
    lines.append('')
    lines.append(f"export const moduleRoles = {json.dumps(all_roles, indent=2)};")
    lines.append('')

    # The landing route. Empty string when no installed module claims one, so
    # App.js keeps its own Home — a falsy export is also what an older registry
    # written before this existed gives an importing App.js.
    home = sorted(home_claims, key=lambda c: c['at'])[-1] if home_claims else None
    lines.append(f"export const moduleHome = {json.dumps(home['path'] if home else '')};")
    lines.append('')

    # The theme the shell applies to <html> (common/tools/theme.js). `{}` when
    # no installed module declares one, so the framework keeps its own look.
    theme = sorted(theme_claims, key=lambda c: c['at'])[-1] if theme_claims else None
    lines.append(f"export const moduleTheme = {json.dumps(theme['theme'] if theme else {}, indent=2)};")
    lines.append('')

    registry_path.write_text('\n'.join(lines))
    return {
        'path':      home['path'] if home else '',
        'module':    home['module'] if home else '',
        'label':     home['label'] if home else '',
        'displaced': [c for c in home_claims if c is not home],
        'theme': {
            'module':    theme['module'] if theme else '',
            'displaced': [c['module'] for c in theme_claims if c is not theme],
        },
    }


# --------------------------------------------------------------------------- #
# Auth endpoints
# --------------------------------------------------------------------------- #

# The trusted-device store lives in a file, NOT in the Django session: the
# base session expires after SESSION_COOKIE_AGE (4h) and is flushed on base
# logout, which silently re-prompted for a 2FA code on every connect even
# though Migratis trusts the device for a week. The file decouples the trust
# from the base app's login lifecycle. It holds only the `tfa_verified`
# cookie value (not a session), keyed by instance URL + account email.

def _trust_file() -> Path:
    d = _patches_dir(Path(settings.BASE_DIR))
    d.mkdir(exist_ok=True)
    return d / '.installer_trust.json'


def _load_trust_store() -> dict:
    try:
        return json.loads(_trust_file().read_text())
    except (OSError, ValueError):
        return {}


def _save_trust_store(store: dict):
    # Owner-only permissions from the moment of creation — the file holds the
    # 2FA-skip token for the Migratis connection.
    f  = _trust_file()
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as fh:
        fh.write(json.dumps(store, indent=2))
    try:
        os.chmod(f, 0o600)  # in case the file pre-existed with wider perms
    except OSError:
        pass
    _chown_to_owner(f, Path(settings.BASE_DIR))


def _trust_key(url, email):
    return f"{(url or '').rstrip('/')}|{(email or '').strip().lower()}"


def _store_tfa_cookie(url, email, session):
    """Persist the Migratis trusted-device cookie (`tfa_verified`) for this
    instance + account so future logins skip 2FA for up to a week — the
    installer's counterpart to the browser keeping the cookie. The expiry
    mirrors Migratis' max-age, so the trust survives disconnects and stale
    Migratis sessions but is not honoured forever."""
    value = session.cookies.get(MIGRATIS_TFA_COOKIE)
    if not value:
        return
    store = _load_trust_store()
    store[_trust_key(url, email)] = {
        'value':   value,
        'expires': (datetime.now(dt_timezone.utc)
                    + timedelta(days=MIGRATIS_TFA_TRUST_DAYS)).isoformat(),
    }
    _save_trust_store(store)


def _trusted_tfa_cookie(url, email):
    """Return the stored, non-expired trusted-device cookie value for this
    instance + account, or None. Drops the entry once it has expired so 2FA
    is asked again after a week."""
    store = _load_trust_store()
    key   = _trust_key(url, email)
    entry = store.get(key)
    if not entry:
        return None
    try:
        if datetime.fromisoformat(entry['expires']) <= datetime.now(dt_timezone.utc):
            store.pop(key, None)
            _save_trust_store(store)
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return entry.get('value')


@router.post('/connect', auth=None)
def installer_connect(request):
    try:
        body = json.loads(request.body)
    except Exception:
        return _err('form', 'invalid-request')

    email    = (body.get('email') or '').strip()
    password = (body.get('password') or '').strip()
    url      = (body.get('url') or MIGRATIS_BACKEND_URL).rstrip('/')

    if not email or not password:
        return _err('form', 'missing-credentials')

    # Replay the stored trusted-device cookie so a remembered device skips 2FA
    # (the Migratis login logs in directly when `tfa_verified` is present).
    trusted = _trusted_tfa_cookie(url, email)
    login_cookies = {MIGRATIS_TFA_COOKIE: trusted} if trusted else None

    try:
        s    = http_requests.Session()
        resp = s.post(
            f'{url}/backend/api/user/login',
            data={'email': email, 'password': password},
            cookies=login_cookies,
            timeout=10,
        )
    except Exception:
        return JsonResponse({'detail': [{'url': ['connection-failed']}]}, status=503)

    if resp.status_code != 200:
        return JsonResponse({
            'detail': [{'credentials': ['invalid-credentials']}],
            '_debug': {'status': resp.status_code, 'body': resp.text[:500]},
        }, status=401)

    try:
        payload = resp.json()
    except Exception:
        payload = {}

    # The Migratis login enforces 2FA: when valid credentials are supplied
    # without a trusted-device cookie it returns 200 with {tfa_required: True}
    # (a code is emailed) and does NOT log in. Surface that so the frontend can
    # collect the code; remember the instance URL for the verify step.
    if payload.get('tfa_required'):
        request.session['migratis_url'] = url
        request.session.pop('migratis_cookies', None)
        request.session.modified = True
        return JsonResponse({'tfa_required': True, 'email': email})

    # A real login carries a user (and a session cookie). Anything else is not
    # an authenticated session — do not store empty cookies and claim success.
    if not payload.get('user'):
        return JsonResponse({'detail': [{'credentials': ['invalid-credentials']}]}, status=401)

    request.session['migratis_cookies'] = dict(s.cookies)
    request.session['migratis_url']     = url
    request.session.modified            = True

    return JsonResponse({'user': payload.get('user', {})})


@router.post('/tfa', auth=None)
def installer_tfa(request):
    """Complete the Migratis 2FA flow: verify the emailed code, then store the
    resulting authenticated session cookies so subsequent calls are connected."""
    try:
        body = json.loads(request.body)
    except Exception:
        return _err('form', 'invalid-request')

    email = (body.get('email') or '').strip()
    code  = (body.get('code') or '').strip()
    url   = (body.get('url') or request.session.get('migratis_url') or MIGRATIS_BACKEND_URL).rstrip('/')

    if not email or not code:
        return JsonResponse({'detail': [{'code': ['tfa-code-required']}]}, status=400)

    try:
        s    = http_requests.Session()
        resp = s.post(
            f'{url}/backend/api/user/tfa/verify',
            data={'email': email, 'code': code, 'remember_device': 'true'},
            timeout=10,
        )
    except Exception:
        return JsonResponse({'detail': [{'url': ['connection-failed']}]}, status=503)

    if resp.status_code != 200:
        # Propagate the remote's error key (tfa-code-invalid / -expired / -max-attempts).
        try:
            return JsonResponse(resp.json(), status=resp.status_code)
        except Exception:
            return JsonResponse({'detail': [{'code': ['tfa-code-invalid']}]}, status=400)

    try:
        payload = resp.json()
    except Exception:
        payload = {}

    if not payload.get('user'):
        return JsonResponse({'detail': [{'code': ['tfa-code-invalid']}]}, status=400)

    request.session['migratis_cookies'] = dict(s.cookies)
    request.session['migratis_url']     = url
    request.session.modified            = True

    # Remember this device so the next connect skips 2FA for a week.
    _store_tfa_cookie(url, email, s)

    return JsonResponse({'user': payload.get('user', {})})


@router.delete('/connect', auth=None)
def installer_disconnect(request):
    request.session.pop('migratis_cookies', None)
    request.session.pop('migratis_url', None)
    return JsonResponse({'success': True})


@router.get('/session', auth=None)
def installer_session(request):
    """Is a Migratis session stored — and which Migratis is the default one.

    `default_url` is the URL every endpoint here falls back to when the connect
    form's URL field is left blank. It travels so the form can SHOW it: the
    field's own label says "leave blank for the default" beside a placeholder,
    and a placeholder written by hand is free to disagree with the value the
    server will actually use. It did — `http://host.docker.internal:8000`, the
    address of a Migratis running on the developer's own machine, offered to
    every reader of a template whose default has been `https://migratis.ai`
    since it was configurable at all.
    """
    return JsonResponse({
        'connected':   bool(request.session.get('migratis_cookies')),
        'default_url': MIGRATIS_BACKEND_URL,
    })


# --------------------------------------------------------------------------- #
# App listing
# --------------------------------------------------------------------------- #

@router.get('/apps', auth=None)
def installer_list_apps(request):
    s, url = _session(request)
    if s is None:
        return JsonResponse({'detail': [{'session': ['not-connected']}]}, status=401)

    try:
        resp = s.get(f'{url}/backend/api/generator/application/list?limit=100&offset=0', timeout=10)
    except Exception:
        return JsonResponse({'detail': [{'session': ['connection-failed']}]}, status=503)

    # The stored Migratis session went stale (logged out / expired upstream).
    # Forget it so the UI returns to the login form rather than looping on errors.
    if resp.status_code in (401, 403):
        _clear_migratis_session(request)
        return _session_expired_response()
    if resp.status_code != 200:
        return _session_expired_response()

    # Annotate each app with its derived module name and whether it is already
    # installed, so the UI can present installed apps as installed rather than
    # offering to install them again. The remote schema does not expose `module`.
    # Installed apps also get upgrade info: the remote `generation` counter vs
    # the schema_version recorded in the local manifest at install time.
    backend_root = Path(settings.BASE_DIR)
    installed = set(_get_installed_modules(backend_root))
    apps = []
    for a in resp.json().get('items', []):
        if a.get('status') != 'generated':
            continue
        module = _module_name(a.get('name'))
        a['module'] = module
        a['installed'] = module in installed
        if a['installed']:
            manifest = _read_installed_manifest(backend_root, module) or {}
            installed_version = manifest.get('schema_version')
            remote_version    = a.get('generation') or 0
            # Apps installed before schema versioning have no recorded version;
            # they are treated as v1 (the first versioned generation freezes
            # the existing 0001_initial as its baseline) and flagged legacy so
            # the UI can warn that pre-versioning spec changes are not covered.
            a['installed_schema_version'] = installed_version
            a['upgrade_legacy']     = installed_version is None
            a['upgrade_available']  = remote_version > (installed_version or 1)
        apps.append(a)
    return JsonResponse({'apps': apps})


# --------------------------------------------------------------------------- #
# Installation
# --------------------------------------------------------------------------- #

@router.post('/install/{app_id}', auth=None)
def installer_install(request, app_id: int):
    s, url = _session(request)
    if s is None:
        return JsonResponse({'detail': [{'session': ['not-connected']}]}, status=401)

    # Optional install-time config collected by the wizard: {admin, email, stripe}.
    try:
        config = json.loads(request.body) if request.body else {}
    except Exception:
        config = {}

    try:
        resp = s.get(f'{url}/backend/api/generator/application/{app_id}/download', timeout=60)
    except Exception:
        return JsonResponse({'detail': [{'download': ['download-failed']}]}, status=503)

    if resp.status_code in (401, 403):
        _clear_migratis_session(request)
        return _session_expired_response()
    if resp.status_code != 200:
        return JsonResponse({'detail': [{'download': ['download-failed']}]}, status=resp.status_code)

    try:
        result = _apply_package(resp.content, config=config)
    except Exception as exc:
        return JsonResponse({'detail': [{'install': [str(exc)]}]}, status=500)

    return JsonResponse(result)


# --------------------------------------------------------------------------- #
# Model B — apply a caller-held package directly (agent lane)
#
# An agent that drove the generator with its own PAT already holds the generated
# ZIP (generate → download), so the base needs no Migratis round-trip, cookies,
# or 2FA to install it — only a Migratis-agnostic apply endpoint. Both endpoints
# below terminate in the same _apply_package / _apply_upgrade as the human path,
# so pre-flight compile validation, deferred migrate+seed, and the
# destructive-op confirmation gate apply identically. The Model B design
# (agent-held package → base installer) is recorded in the migratis repo's
# git history.
# --------------------------------------------------------------------------- #

def _agent_endpoint_allowed(request) -> bool:
    """Gate for the Model B agent endpoints.

    Unlike /install/{id} — which is implicitly gated by a stored Migratis
    session (``_session()`` returns None without one) — these endpoints accept an
    arbitrary caller-supplied package and hand it to ``_apply_package`` /
    ``_apply_upgrade``, which write code into the running project. With no
    session to lean on they need their own gate, or anyone who can reach the port
    could execute code in this base.

    Policy (closes the trust boundary deferred in the Model B design, §5 —
    see the migratis repo's git history):
      - If ``settings.INSTALLER_AGENT_TOKEN`` is set, require a matching
        ``X-Installer-Token`` header (constant-time compare). This is how an
        off-box / remote agent authenticates.
      - Otherwise the endpoint is **loopback-only**: only on-box callers
        (an agent or operator running on the same host) are accepted, so it is
        never reachable across the network without an explicitly configured
        token.
    """
    token = (getattr(settings, 'INSTALLER_AGENT_TOKEN', '') or '').strip()
    if token:
        presented = request.headers.get('X-Installer-Token', '')
        return bool(presented) and hmac.compare_digest(presented, token)
    return request.META.get('REMOTE_ADDR', '') in ('127.0.0.1', '::1', 'localhost')


def _agent_forbidden_response():
    """Self-describing 403 for the package endpoints. An agent facing a bare
    `auth: forbidden` pattern-matches to "I need credentials" and reaches for
    the only token it holds — its Migratis PAT (observed installing app 47).
    Spell out the actual gate and explicitly rule the Migratis token out."""
    token_configured = bool(
        (getattr(settings, 'INSTALLER_AGENT_TOKEN', '') or '').strip())
    if token_configured:
        how = ("INSTALLER_AGENT_TOKEN is configured on this server — send the "
               "matching 'X-Installer-Token' header.")
    else:
        # Name the file, not "the settings": Django reads backend/migratis/.env
        # (settings.py's own directory), while backend/.env is Compose's. An
        # operator who puts the token in the wrong one gets this same 403 back
        # with no hint that anything was configured at all.
        how = ("Call it from the machine running this base backend "
               "(loopback, e.g. http://127.0.0.1:<port>/backend/api/installer/...). "
               "To allow an off-box caller instead, set INSTALLER_AGENT_TOKEN in "
               "backend/migratis/.env (the file Django reads — NOT backend/.env, "
               "which is Compose's), restart the backend so it is read, and send "
               "the value as 'X-Installer-Token'.")
    return JsonResponse({
        'detail': [{'auth': ['forbidden']}],
        'code':   'installer_forbidden',
        'reason': (
            "The installer package gate refused this caller. " + how +
            " Your Migratis bearer/PAT is NEVER accepted here — it authenticates "
            "the generator, not this installer; do not send it, and no Migratis "
            "round-trip is needed to install a package you already hold."
        ),
    }, status=403)


def _read_package_body(request):
    """Extract (zip_bytes, config) from a Migratis-agnostic install request.

    Accepts the generated package in whichever shape the caller finds easiest,
    so an agent can POST the artifact it already holds:
      - multipart/form-data: file field ``package`` (+ optional ``config`` field,
        a JSON string);
      - application/json: ``{"package_b64": "<base64>", "config": {...}}``;
      - raw ZIP body (application/zip / application/octet-stream / unset
        Content-Type), with ``config`` supplied as a JSON-encoded query param.

    Returns ``(zip_bytes, config_dict)``. Raises ``ValueError`` on a malformed
    body (the caller maps that to a 400).
    """
    ctype = (request.content_type or '').lower()

    if ctype.startswith('multipart/form-data'):
        upload = request.FILES.get('package')
        if upload is None:
            raise ValueError('missing-package')
        raw_cfg = request.POST.get('config')
        try:
            config = json.loads(raw_cfg) if raw_cfg else {}
        except Exception:
            raise ValueError('invalid-config')
        return upload.read(), config

    if ctype.startswith('application/json'):
        try:
            payload = json.loads(request.body) if request.body else {}
        except Exception:
            raise ValueError('invalid-json')
        b64 = payload.get('package_b64') or payload.get('package')
        if not b64:
            raise ValueError('missing-package')
        try:
            zip_bytes = base64.b64decode(b64)
        except Exception:
            raise ValueError('invalid-base64')
        config = payload.get('config') or {}
        return zip_bytes, config

    # Raw ZIP bytes as the body (config, if any, rides on the query string).
    if not request.body:
        raise ValueError('missing-package')
    raw_cfg = request.GET.get('config')
    try:
        config = json.loads(raw_cfg) if raw_cfg else {}
    except Exception:
        raise ValueError('invalid-config')
    return request.body, config


@router.post('/install-package', auth=None)
def installer_install_package(request):
    """Apply a generated package the caller already holds — no Migratis fetch.

    The install is asynchronous exactly like /install/{id}: _apply_package
    defers migrate+seed to the autoreload (dev) or a restart (prod). The caller
    should treat ``migrate_deferred``/``restart_required`` in the response as
    "not live yet" and re-check /installed (or a route) after the restart.
    """
    if not _agent_endpoint_allowed(request):
        return _agent_forbidden_response()

    try:
        zip_bytes, config = _read_package_body(request)
    except ValueError as exc:
        return JsonResponse({'detail': [{'package': [str(exc)]}]}, status=400)

    try:
        result = _apply_package(zip_bytes, config=config)
    except RuntimeError as exc:
        # Pre-flight Python compile validation rejected the package.
        return JsonResponse({'detail': [{'package': [str(exc)]}]}, status=422)
    except Exception as exc:
        return JsonResponse({'detail': [{'install': [str(exc)]}]}, status=500)

    return JsonResponse(result)


@router.post('/upgrade-package', auth=None)
def installer_upgrade_package(request):
    """In-place upgrade from a caller-held ZIP — Model B counterpart of
    /upgrade/{id}. Destructive changes need explicit consent: without
    ``confirm`` the response is 409 with ``needs_confirmation`` + the row-count
    ``preview`` for the caller to surface to its principal. Set ``confirm`` in
    the JSON/multipart ``config`` (or ``?confirm=1`` for a raw-body POST) to
    apply data-loss changes.
    """
    if not _agent_endpoint_allowed(request):
        return _agent_forbidden_response()

    try:
        zip_bytes, config = _read_package_body(request)
    except ValueError as exc:
        return JsonResponse({'detail': [{'package': [str(exc)]}]}, status=400)

    confirm = (bool(config.get('confirm'))
               or request.GET.get('confirm') in ('1', 'true', 'True'))
    try:
        result = _apply_upgrade(zip_bytes, Path(settings.BASE_DIR), confirm=confirm)
    except ValueError as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=400)
    except RuntimeError as exc:
        return JsonResponse({'detail': [{'package': [str(exc)]}]}, status=422)
    except Exception as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=500)
    if result.get('needs_confirmation'):
        return JsonResponse(result, status=409)
    return JsonResponse(result)


@router.get('/frontend-zip/{app_id}', auth=None)
def installer_frontend_zip(request, app_id: int):
    s, url = _session(request)
    if s is None:
        return JsonResponse({'detail': [{'session': ['not-connected']}]}, status=401)

    try:
        resp = s.get(f'{url}/backend/api/generator/application/{app_id}/download', timeout=60)
    except Exception:
        return JsonResponse({'detail': [{'download': ['download-failed']}]}, status=503)

    if resp.status_code in (401, 403):
        _clear_migratis_session(request)
        return _session_expired_response()
    if resp.status_code != 200:
        return JsonResponse({'detail': [{'download': ['download-failed']}]}, status=resp.status_code)

    with zipfile.ZipFile(io.BytesIO(resp.content), 'r') as zf:
        manifest = json.loads(zf.read('manifest.json'))
        module   = manifest['module']

        out_buf = io.BytesIO()
        with zipfile.ZipFile(out_buf, 'w', zipfile.ZIP_DEFLATED) as out:
            for name in zf.namelist():
                if name.startswith('frontend/src/'):
                    out.writestr(name[len('frontend/'):], zf.read(name))
            if 'frontend/app_additions.json' in zf.namelist():
                raw = json.loads(zf.read('frontend/app_additions.json'))
                out.writestr('app_additions.json', json.dumps(raw, indent=2))
                out.writestr('INSTALL.md', _build_install_instructions(module, raw))

    out_buf.seek(0)
    response = HttpResponse(out_buf.read(), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{module}_frontend.zip"'
    return response


# --------------------------------------------------------------------------- #
# Installed modules listing
# --------------------------------------------------------------------------- #

@router.get('/installed', auth=None)
def installer_list_installed(request):
    backend_root = Path(settings.BASE_DIR)
    try:
        modules = _get_installed_modules(backend_root)
    except Exception as exc:
        return JsonResponse({'detail': [{'installed': [str(exc)]}]}, status=500)
    return JsonResponse({'modules': modules})


# --------------------------------------------------------------------------- #
# Uninstallation
# --------------------------------------------------------------------------- #

@router.post('/uninstall/{module}', auth=None)
def installer_uninstall(request, module: str, force: bool = False):
    """Remove an installed module.

    Removed with it: the module's tables and migration rows, its settings
    patch, both source trees, its entries in the frontend registry — and the
    `{module}:{role}` auth Groups its role ladder created, which used to
    survive the application they belonged to and go on offering themselves in
    every Group picker in the admin.

    `force` is only ever needed after a refusal, and the refusal says so: it
    backs the module's data up and then drops the tables and migration rows a
    broken migration graph left `migrate zero` unable to unwind. It destroys
    data on purpose, which is why it is opt-in and why the default answer to
    that situation is a 409 that names what would be lost.
    """
    backend_root = Path(settings.BASE_DIR)

    if module not in _get_installed_modules(backend_root):
        return JsonResponse({'detail': [{'module': ['not-installed']}]}, status=404)

    try:
        result = _remove_module(module, backend_root, force=force)
    except UninstallWouldOrphanData as exc:
        # Not an error in the caller's request and not a crash — a refusal, with
        # the remedy named. Removing the files here would leave these tables
        # behind with nothing on disk that mentions them, and the next install
        # would fail on "table already exists".
        return JsonResponse({
            'detail': [{'uninstall': ['uninstall-would-orphan-data']}],
            'module': module,
            'tables': exc.tables,
            'migration_rows': exc.migrations,
            'migrate_output': exc.migrate_output,
            'remedy': (
                f'`migrate {module} zero` failed and the module still owns '
                f'{len(exc.tables)} table(s) and {len(exc.migrations)} migration '
                f'row(s). Nothing has been deleted. Repair the migration graph and '
                f'retry, or re-send with ?force=true to back the data up '
                f'(backups/<module>_uninstall_<ts>/data.json) and drop it.'
            ),
        }, status=409)
    except Exception as exc:
        return JsonResponse({'detail': [{'uninstall': [str(exc)]}]}, status=500)

    return JsonResponse(result)


# --------------------------------------------------------------------------- #
# Upgrade
# --------------------------------------------------------------------------- #
#
# An installed module is upgraded in place, keeping its data:
#   preview — download the package, read upgrade.json (the per-version
#             operation lists Migratis records at each generation), pick the
#             versions newer than the locally installed schema_version, and
#             annotate destructive/lossy operations with live row counts so
#             the user confirms exactly what the upgrade will touch.
#   apply   — backup (dumpdata + code snapshot), write ONLY the new migration
#             files (not watched by the autoreloader), run `migrate <module>`
#             synchronously, and only on success write the rest of the package
#             (watched backend sources last, mirroring _apply_package's
#             ordering). On migrate failure the DB is unwound to the previously
#             applied migration and the new migration files are removed, so
#             the old version keeps running untouched.
#
# Seeds are intentionally NOT re-run on upgrade (user-edited data must
# survive); the response carries the command to refresh translations manually.

def _read_installed_manifest(backend_root: Path, module: str):
    f = _patches_dir(backend_root) / f'{module}_manifest.json'
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def _download_package(request, s, url, app_id):
    """Download a generated package ZIP. Returns (zip_bytes, error_response)."""
    try:
        resp = s.get(f'{url}/backend/api/generator/application/{app_id}/download', timeout=60)
    except Exception:
        return None, JsonResponse({'detail': [{'download': ['download-failed']}]}, status=503)
    if resp.status_code in (401, 403):
        _clear_migratis_session(request)
        return None, _session_expired_response()
    if resp.status_code != 200:
        return None, JsonResponse({'detail': [{'download': ['download-failed']}]}, status=resp.status_code)
    return resp.content, None


def _op_severity(op):
    if op.get('destructive') or op.get('op') in ('remove_field', 'delete_model'):
        return 'destructive'
    if op.get('lossy'):
        return 'lossy'
    return 'safe'


def _probe_rows(module, op):
    """Best-effort live row count for a destructive/lossy operation, shown on
    the confirmation screen ('column X dropped — 1240 rows hold a value').
    ORM-based — the module is installed, so its (pre-upgrade) models are in
    the app registry, and the queries work on any backend (SQLite in local
    bases, Postgres in production). Returns None when the count cannot be
    computed (e.g. ops on a model renamed in the same upgrade)."""
    from django.apps import apps as django_apps
    from django.db.models.functions import Length

    model_name = op.get('model')
    if not model_name:
        return None
    try:
        model = django_apps.get_model(module, model_name)
    except Exception:
        return None

    name = op.get('name')
    try:
        if op.get('op') == 'delete_model':
            return model.objects.count()
        if not name:
            return None
        if op.get('field') == 'ManyToManyField':
            return None  # the data lives in a join table, not a column
        non_null = model.objects.exclude(**{f'{name}__isnull': True})
        if op.get('op') == 'remove_field':
            return non_null.count()
        probe = op.get('probe') or {}
        kind  = probe.get('kind')
        if kind == 'non_numeric':
            return non_null.exclude(
                **{f'{name}__regex': probe.get('pattern', r'^-?[0-9]+$')}
            ).count()
        if kind == 'too_long':
            return (non_null.annotate(_probe_len=Length(name))
                    .filter(_probe_len__gt=probe.get('max_length', 255)).count())
        if kind == 'non_boolean':
            return non_null.exclude(
                **{f'{name}__iregex': r'^(true|false|t|f|0|1|yes|no)$'}
            ).count()
        if kind == 'null_required':
            return model.objects.filter(**{f'{name}__isnull': True}).count()
        if kind == 'time_truncated':
            return non_null.exclude(**{f'{name}__time': '00:00:00'}).count()
        return non_null.count()
    except Exception:
        return None


def _build_upgrade_preview(zip_bytes: bytes, backend_root: Path) -> dict:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
        manifest = json.loads(zf.read('manifest.json'))
        upgrade  = (json.loads(zf.read('upgrade.json'))
                    if 'upgrade.json' in zf.namelist() else {})
    module = manifest['module']
    if module not in _get_installed_modules(backend_root):
        raise ValueError('not-installed')

    local             = _read_installed_manifest(backend_root, module) or {}
    installed_version = local.get('schema_version')
    # Pre-versioning installs have no recorded version: the first versioned
    # generation froze the already-applied 0001_initial as its v1 baseline,
    # so they are treated as v1 (flagged legacy for the UI caveat).
    effective = installed_version or 1
    target    = manifest.get('schema_version') or upgrade.get('schema_version') or 1

    changes = []
    requires_confirmation = False
    for v in (upgrade.get('versions') or []):
        if not (effective < v.get('version', 0) <= target):
            continue
        for op in (v.get('operations') or []):
            severity = _op_severity(op)
            entry = {
                'version':  v['version'],
                'op':       op.get('op'),
                'model':    op.get('model') or op.get('new_model') or op.get('old_model'),
                'name':     op.get('name') or op.get('new_name'),
                'old_name': op.get('old_name'),
                'from':     (op.get('from_decl') or {}).get('field'),
                'to':       (op.get('to_decl') or {}).get('field'),
                'severity': severity,
                'rows':     None,
            }
            if severity != 'safe':
                entry['rows'] = _probe_rows(module, op)
                requires_confirmation = True
            changes.append(entry)

    return {
        'module':                module,
        'installed_version':     effective,
        'target_version':        target,
        'legacy':                installed_version is None,
        'up_to_date':            target <= effective,
        'changes':               changes,
        'requires_confirmation': requires_confirmation,
    }


def _last_applied_migration(module: str):
    from django.db import connection
    with connection.cursor() as cur:
        cur.execute(
            'SELECT name FROM django_migrations WHERE app = %s ORDER BY id DESC LIMIT 1',
            [module],
        )
        row = cur.fetchone()
    return row[0] if row else None


def _reconcile_schema_drift(module: str) -> list:
    """
    Add columns the installed models declare but the tables lack.

    Apps installed before schema versioning froze their AI-written
    0001_initial; any spec change made between that install and the first
    versioned generation has no migration, so models.py can reference
    columns that were never created. That drift breaks every ORM read —
    including the dumpdata backup that gates an upgrade.

    Strictly additive: missing columns are added (NOT NULL ones get a
    type-appropriate backfill default), nothing is altered or dropped, and
    missing TABLES are left to the migration chain. Returns the list of
    columns added ('table.column').
    """
    import datetime as _dt
    from django.apps import apps as django_apps
    from django.db import connection
    from django.utils import timezone as _tz

    _BACKFILL = {
        'CharField': '', 'TextField': '', 'EmailField': '', 'URLField': '',
        'SlugField': '',
        'IntegerField': 0, 'BigIntegerField': 0, 'SmallIntegerField': 0,
        'PositiveIntegerField': 0, 'PositiveSmallIntegerField': 0,
        'DecimalField': 0, 'FloatField': 0.0, 'BooleanField': False,
        'DateTimeField': _tz.now, 'DateField': _dt.date.today,
        'JSONField': dict,
    }

    try:
        app_config = django_apps.get_app_config(module)
    except LookupError:
        return []

    def _columns(table):
        with connection.cursor() as cur:
            return {c.name for c in connection.introspection.get_table_description(cur, table)}

    added = []
    existing_tables = set(connection.introspection.table_names())
    for model in app_config.get_models():
        table = model._meta.db_table
        if table not in existing_tables:
            continue
        # Add one field at a time and RECOMPUTE what's missing after each:
        # on SQLite a NOT NULL add goes through a full table remake built
        # from the model, which heals every missing column of that table in
        # one shot — blindly looping over the original list would then try
        # to re-add columns that already exist.
        while True:
            cols = _columns(table)
            missing = [f for f in model._meta.local_fields if f.column not in cols]
            if not missing:
                break
            field = missing[0]
            new_field = field.clone()
            # clone() returns an unbound field — rebind so the schema
            # editor sees column/attname/concrete.
            new_field.set_attributes_from_name(field.name)
            new_field.model = model
            if not new_field.null and not new_field.has_default():
                internal = new_field.get_internal_type()
                if internal in _BACKFILL:
                    new_field.default = _BACKFILL[internal]
                else:
                    new_field.null = True
            with connection.schema_editor() as editor:
                editor.add_field(model, new_field)
            added += sorted(f'{table}.{c}' for c in (_columns(table) - cols))
    return added


def _apply_upgrade(zip_bytes: bytes, backend_root: Path, confirm: bool) -> dict:
    frontend_root = Path(getattr(settings, 'FRONTEND_SRC_DIR', '/frontend/src'))
    patches_dir   = _patches_dir(backend_root)

    preview = _build_upgrade_preview(zip_bytes, backend_root)
    module  = preview['module']
    if preview['up_to_date']:
        raise ValueError('already-up-to-date')
    if preview['requires_confirmation'] and not confirm:
        return {'needs_confirmation': True, 'preview': preview}

    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
        names    = zf.namelist()
        manifest = json.loads(zf.read('manifest.json'))

        # ── Pre-flight: never apply a package whose Python doesn't compile ──
        invalid = _validate_package_python(zf, module)
        if invalid:
            raise RuntimeError('package-invalid: ' + '; '.join(invalid))

        # ── 0. Repair legacy schema drift (additive only) ──────────────────
        # Pre-versioning installs may have columns declared in models.py that
        # no migration ever created; the ORM-based dumpdata below would fail
        # on them. Add what's missing so the backup (and the app) work.
        repaired_columns = _reconcile_schema_drift(module)

        # ── 1. Backup: data dump + code snapshot ───────────────────────────
        ts = datetime.now(dt_timezone.utc).strftime('%Y%m%d_%H%M%S')
        backup_dir = backend_root / 'backups' / f"{module}_v{preview['installed_version']}_{ts}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        dump = subprocess.run(
            ['python', 'manage.py', 'dumpdata', module, '--indent', '2',
             '-o', str(backup_dir / 'data.json')],
            cwd=str(backend_root), capture_output=True, text=True, timeout=300,
        )
        if dump.returncode != 0:
            # No backup → no upgrade. The whole point is never to risk the data.
            shutil.rmtree(backup_dir, ignore_errors=True)
            raise RuntimeError(f"backup-failed: {(dump.stderr or dump.stdout)[-500:]}")
        if (backend_root / module).exists():
            shutil.copytree(backend_root / module, backup_dir / 'backend')
        if (frontend_root / module).exists():
            shutil.copytree(frontend_root / module, backup_dir / 'frontend')
        for fname in (f'{module}.py', f'{module}_manifest.json', f'{module}_additions.json'):
            src = patches_dir / fname
            if src.exists():
                shutil.copy2(src, backup_dir / fname)

        # ── 2. Write ONLY the migration files that are NOT already there ───
        # This used to write any migration whose bytes differed, on the belief
        # that "modules already on disk are identical (the chain is
        # append-only)". They are not: the generator re-renders the whole chain
        # every time, and cosmetic drift is enough — app 8's regeneration
        # emitted `choices=[['film', 'Film']]` where the installed
        # `0016_upgrade_v16.py` had `choices=[('film', 'Film')]`.
        #
        # Rewriting an already-applied migration is at best pointless (the DB
        # has applied it; new bytes cannot change that) and at worst fatal: the
        # file is an IMPORTED module, so Django's StatReloader sees it change
        # and restarts the dev server — in the middle of this request, before
        # `migrate` has run and long before the source files are written. That
        # is exactly what happened to the app 8 upgrade: migration 0017 landed,
        # the server reloaded, the POST never completed, and the install sat on
        # the old source with two unapplied migrations and no answer given.
        # `_pending_install.json` exists because the INSTALL path already knew
        # about this hazard; the upgrade did not.
        #
        # So: append-only, enforced rather than assumed. A migration already on
        # disk is left exactly as it is, and the ones that were skipped despite
        # differing are named in the response — silence there is what made this
        # take a log dive to find.
        last_applied       = _last_applied_migration(module)
        new_migrations     = []
        migrations_skipped = []
        mig_prefix         = f'backend/{module}/migrations/'
        for name in names:
            if not name.startswith(mig_prefix) or name.endswith('/'):
                continue
            content = zf.read(name)
            if name.endswith('.py'):
                content = _fix_backend_py(content, module, name)
            dest = backend_root / name[len('backend/'):]
            if dest.exists():
                if dest.read_bytes() != content:
                    migrations_skipped.append(dest.name)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            new_migrations.append(dest)
        pycache = backend_root / module / 'migrations' / '__pycache__'
        if pycache.exists():
            shutil.rmtree(pycache, ignore_errors=True)

        # ── 3. Migrate synchronously (the app is already installed, so the
        #       subprocess sees it in INSTALLED_APPS) ───────────────────────
        migrate = subprocess.run(
            ['python', 'manage.py', 'migrate', module],
            cwd=str(backend_root), capture_output=True, text=True, timeout=300,
        )
        if migrate.returncode != 0:
            # ── Auto-rollback: unwind the DB, drop the new migration files ──
            rolled_back = False
            if last_applied:
                undo = subprocess.run(
                    ['python', 'manage.py', 'migrate', module, last_applied],
                    cwd=str(backend_root), capture_output=True, text=True, timeout=300,
                )
                rolled_back = undo.returncode == 0
            for f in new_migrations:
                try:
                    f.unlink()
                except OSError:
                    pass
            return {
                'success':        False,
                'module':         module,
                'from_version':   preview['installed_version'],
                'to_version':     preview['target_version'],
                'repaired_columns': repaired_columns,
                'migrate_ok':     False,
                'migrate_output': (migrate.stdout or migrate.stderr)[-2000:],
                'rolled_back':    rolled_back,
                'backup_path':    str(backup_dir.relative_to(backend_root)),
            }

        # ── 4. Frontend module — mirror the package exactly (drop files of
        #       removed entities), then metadata + registry ─────────────────
        frontend_ok = frontend_root.exists()
        if frontend_ok:
            module_dir = frontend_root / module
            if module_dir.exists():
                shutil.rmtree(module_dir)
            for name in names:
                if not name.startswith('frontend/src/'):
                    continue
                rel = name[len('frontend/src/'):]
                if not rel or rel.endswith('/'):
                    continue
                dest = frontend_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(name))

        manifest_file = patches_dir / f'{module}_manifest.json'
        manifest_file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))

        # The map declaration travels on every upgrade too: an owner who
        # changed which region their users are in would otherwise keep the
        # tile_urls of the install, and rediscover it when a route fails.
        _apply_routing_tile_urls(backend_root, manifest, None)
        # The declaration travels on every upgrade too; a newly added
        # source must be able to name its key without a reinstall.
        _apply_datasource_keys(backend_root, manifest, None)
        if 'frontend/app_additions.json' in names:
            additions = json.loads(zf.read('frontend/app_additions.json'))
            (patches_dir / f'{module}_additions.json').write_text(
                json.dumps(additions, indent=2, ensure_ascii=False)
            )

        # The settings patch follows the new package (modules_needed may have
        # changed); settings_patches/*.py are exec'd, not imported, so writing
        # them does not trigger the autoreloader.
        if 'backend/settings_patch.py' in names:
            settings_txt = (backend_root / 'migratis' / 'settings.py').read_text()
            patch_src    = zf.read('backend/settings_patch.py').decode('utf-8')
            filtered = '\n'.join(
                line for line in patch_src.splitlines()
                if not (line.startswith('INSTALLED_APPS +=') and line in settings_txt)
            )
            (patches_dir / f'{module}.py').write_text(filtered)

        _write_language_patch(backend_root)
        home = None
        if frontend_ok:
            _sync_frontend_flags(backend_root, frontend_root)
            _sync_frontend_language(backend_root, frontend_root)
            home = _rebuild_registry(backend_root, frontend_root)

        # ── 4b. Defer the seed to InstallerConfig.ready() ──────────────────
        # An upgrade brings new words with it — entity and field labels, and
        # every key the emitted code looks up — and used to hand the user a
        # command to run by hand instead. Nobody ran it, so an upgraded module
        # kept the vocabulary of the install and logged `missingKey` for the
        # rest. The seed command is `get_or_create` throughout, so running it is
        # additive and idempotent; it just cannot run HERE, because the file it
        # would run is written in step 5 below and that write is what restarts
        # the server. Which is precisely what `_pending_install.json` is for:
        # the install path defers migrate+seed through it for the same reason.
        # Written before step 5 so it survives the reload that step 5 triggers.
        pending = patches_dir / '_pending_install.json'
        pending_payload = {}
        if pending.exists():
            # An install of this module deferred moments ago stashes the admin
            # credentials here and they have not been used yet. Clobbering the
            # file would drop the superuser the wizard promised to create.
            try:
                pending_payload = json.loads(pending.read_text()) or {}
            except (OSError, ValueError):
                pending_payload = {}
        pending_payload['module'] = module
        pending.write_text(json.dumps(pending_payload))

        # ── 5. Backend source files LAST — they are watched by the
        #       autoreloader, so the dev reload fires only after everything
        #       above has completed (mirrors _apply_package's ordering) ─────
        for name in names:
            if not name.startswith('backend/'):
                continue
            rel = name[len('backend/'):]
            if (not rel or rel == 'settings_patch.py'
                    or name.startswith(mig_prefix) or name.endswith('/')):
                continue
            content = zf.read(name)
            if name.endswith('.py'):
                content = _fix_backend_py(content, module, name)
            dest = backend_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

        # ── 6. Ownership fixes ──────────────────────────────────────────────
        uid, gid = _volume_owner(backend_root)
        if uid != 0:
            _chown_tree(backend_root / module, uid, gid)
            _chown_tree(patches_dir, uid, gid)
            _chown_tree(backup_dir, uid, gid)
            if frontend_ok:
                _chown_tree(frontend_root / module, uid, gid)
                registry = frontend_root / 'module_registry.js'
                if registry.exists():
                    try:
                        os.chown(registry, uid, gid)
                    except OSError:
                        pass

        _sync_framework_routers(backend_root)

    return {
        'success':              True,
        'module':               module,
        'from_version':         preview['installed_version'],
        'to_version':           preview['target_version'],
        'legacy':               preview['legacy'],
        'repaired_columns':     repaired_columns,
        'migrate_ok':           True,
        'migrate_output':       (migrate.stdout or migrate.stderr)[-2000:],
        'frontend_ok':          frontend_ok,
        'backup_path':          str(backup_dir.relative_to(backend_root)),
        # Migrations already on disk are never rewritten (append-only). These
        # differed from the package's copy and were left alone — cosmetic
        # re-rendering by the generator, and named here so that it can be told
        # apart from a chain that has genuinely diverged.
        'migrations_skipped':   migrations_skipped,
        # The seed runs on the reload the source write triggers, through
        # `_pending_install.json` — the same route the install path uses. In
        # production, where nothing autoreloads, it runs on the restart
        # `restart_required` is already asking for.
        'seed_deferred':        True,
        'translations_command': f'docker exec backend-base-api-1 python /backend/manage.py seed_{module}',
        'restart_required':     not _backend_autoreloads(),
        **_routing_service_notice(backend_root, manifest),
        **_datasource_key_notice(backend_root, manifest),
        **_derivation_schedule_notice(manifest),
        **_home_route_notice(home, module),
        **_theme_notice(home, module),
    }


@router.post('/upgrade/{app_id}/preview', auth=None)
def installer_upgrade_preview(request, app_id: int):
    s, url = _session(request)
    if s is None:
        return _session_expired_response()
    zip_bytes, err = _download_package(request, s, url, app_id)
    if err:
        return err
    try:
        preview = _build_upgrade_preview(zip_bytes, Path(settings.BASE_DIR))
    except ValueError as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=400)
    except Exception as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=500)
    return JsonResponse(preview)


@router.post('/upgrade/{app_id}', auth=None)
def installer_upgrade(request, app_id: int):
    s, url = _session(request)
    if s is None:
        return _session_expired_response()
    try:
        body = json.loads(request.body) if request.body else {}
    except Exception:
        body = {}
    zip_bytes, err = _download_package(request, s, url, app_id)
    if err:
        return err
    try:
        result = _apply_upgrade(zip_bytes, Path(settings.BASE_DIR),
                                confirm=bool(body.get('confirm')))
    except ValueError as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=400)
    except Exception as exc:
        return JsonResponse({'detail': [{'upgrade': [str(exc)]}]}, status=500)
    if result.get('needs_confirmation'):
        return JsonResponse(result, status=409)
    return JsonResponse(result)


# --------------------------------------------------------------------------- #
# Package application logic
# --------------------------------------------------------------------------- #

def _apply_package(zip_bytes: bytes, config: dict = None) -> dict:
    """
    Extract a generated package ZIP and apply it to this project.

    Backend:
      1. Write backend app source files.
      2. Activate required framework routers in api/views.py (uncomment).
      3. Write settings_patches/<module>.py with module-only INSTALLED_APPS line.
      4. Write settings_patches/<module>_additions.json for registry rebuild.

    Frontend:
      5. Write frontend source files.
      6. Rebuild module_registry.js.

    DB:
      7. migrate --run-syncdb
      8. seed_<module>
    """
    backend_root  = Path(settings.BASE_DIR)
    frontend_root = Path(getattr(settings, 'FRONTEND_SRC_DIR', '/frontend/src'))
    patches_dir   = _patches_dir(backend_root)
    patches_dir.mkdir(exist_ok=True)
    installed_files = []

    with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r') as zf:
        names    = zf.namelist()
        manifest = json.loads(zf.read('manifest.json'))
        module   = manifest['module']

        # ── Pre-flight: never apply a package whose Python doesn't compile ──
        invalid = _validate_package_python(zf, module)
        if invalid:
            raise RuntimeError('package-invalid: ' + '; '.join(invalid))

        # ── 1. Backend source files ────────────────────────────────────────
        for name in names:
            if not name.startswith('backend/'):
                continue
            rel = name[len('backend/'):]
            if rel in ('', 'settings_patch.py'):
                continue
            dest = backend_root / rel
            if name.endswith('/'):
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            content = zf.read(name)
            if name.endswith('.py'):
                content = _fix_backend_py(content, module, name)
            dest.write_bytes(content)
            installed_files.append(f'backend/{rel}')

        # IMPORTANT — ordering vs. the StatReloader.
        # Writing api/views.py (an imported module) triggers Django's autoreloader,
        # which restarts the process ~1 s later and kills this request handler.
        # The new app dir (step 1) and settings_patches/*.py are NOT watched (not
        # imported / exec'd), so they don't trigger it. Therefore every write that
        # MUST complete — settings patch, .env/config, language, feature flags,
        # the slow frontend copy, and the pending marker — happens first, and the
        # api/views.py router activation is done LAST so the reload fires only
        # after the response is composed.

        # ── 2. Settings patch file (idempotent) ────────────────────────────
        patch_file = patches_dir / f'{module}.py'
        if not patch_file.exists():
            # Only write the module's own INSTALLED_APPS line — filter out
            # framework lines that are already present in settings.py.
            settings_txt = (backend_root / 'migratis' / 'settings.py').read_text()
            patch_src    = zf.read('backend/settings_patch.py').decode('utf-8')
            filtered = '\n'.join(
                line for line in patch_src.splitlines()
                if not (line.startswith('INSTALLED_APPS +=') and line in settings_txt)
            )
            patch_file.write_text(filtered)

        # Persist the manifest so reconciliation can recompute the language set
        # and module metadata after any later install/uninstall.
        manifest_file = patches_dir / f'{module}_manifest.json'
        manifest_file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))

        # ── 3. Install-time config (.env + frontend Stripe key) ────────────
        # Fast and critical — do it before the slow frontend copy. Returns admin
        # creds to defer (user tables don't exist until migrate runs).
        admin = _apply_install_config(backend_root, frontend_root, config)

        # ── 3b. The map the application declared ──────────────────────────
        # Read from the manifest rather than from `config`, so both install
        # paths get it: the wizard downloads the package from Migratis, and the
        # agent lane already holds the ZIP and never makes a Migratis round trip.
        # `config['routing']['ROUTING_TILE_URLS']` still wins when a caller
        # supplies one — the host operator is allowed to overrule the designer.
        _apply_routing_tile_urls(backend_root, manifest, config)
        _apply_datasource_keys(backend_root, manifest, config)

        # ── 4. Default language (backend patch) ────────────────────────────
        _write_language_patch(backend_root)

        # ── 5. Frontend additions metadata ────────────────────────────────
        additions = {}
        if 'frontend/app_additions.json' in names:
            additions = json.loads(zf.read('frontend/app_additions.json'))
            additions_file = patches_dir / f'{module}_additions.json'
            additions_file.write_text(json.dumps(additions, indent=2, ensure_ascii=False))

        # ── 6. Feature flags + frontend language (fast, before the copy) ───
        # Turn on the feature flags for the framework apps the module activates
        # (_FRONTEND_FLAGS) so module routes/links render, and point the frontend
        # default language at the app's main_language.
        frontend_ok = frontend_root.exists()
        if frontend_ok:
            _sync_frontend_flags(backend_root, frontend_root)
            _sync_frontend_language(backend_root, frontend_root)

        # ── 7. Defer migrate + seed (+ admin) to InstallerConfig.ready() ───
        # Written before the slow copy so it survives even if a stray reload
        # interrupts the request. The user app tables don't exist until the
        # deferred migrate runs, so admin creation is deferred alongside it.
        pending = patches_dir / '_pending_install.json'
        pending_payload = {'module': module}
        if admin:
            # Stash admin creds for deferred create_superuser (file removed after
            # the deferred run succeeds). Local-container installer only.
            pending_payload['admin'] = admin
        pending.write_text(json.dumps(pending_payload))

        # ── 8. Frontend source files + registry (the slow part) ────────────
        home = None
        if frontend_ok:
            for name in names:
                if not name.startswith('frontend/src/'):
                    continue
                rel = name[len('frontend/src/'):]
                if not rel or rel.endswith('/'):
                    continue
                dest = frontend_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(name))
                installed_files.append(f'frontend/src/{rel}')
            home = _rebuild_registry(backend_root, frontend_root)

        # ── 9. Fix ownership — chown written files back to the volume owner ─
        uid, gid = _volume_owner(backend_root)
        if uid != 0:  # only needed when container runs as root
            _chown_tree(backend_root / module, uid, gid)
            _chown_tree(patches_dir, uid, gid)
            if frontend_ok:
                _chown_tree(frontend_root / module, uid, gid)
                registry = frontend_root / 'module_registry.js'
                if registry.exists():
                    try:
                        os.chown(registry, uid, gid)
                    except OSError:
                        pass

        # ── 10. Framework router activation — LAST (triggers the reload) ───
        # Reconcile api/views.py against the apps now in INSTALLED_APPS. Done last
        # so the autoreload restart happens only after every critical write above
        # has completed and the response is ready to return.
        _sync_framework_routers(backend_root)

    return {
        'success':          True,
        'module':           module,
        'installed_files':  installed_files,
        'manifest':         manifest,
        'frontend_ok':      frontend_ok,
        'migrate_ok':       None,
        'migrate_output':   'Deferred — will run automatically on backend restart.',
        'seed_ok':          None,
        'seed_output':      'Deferred — will run automatically on backend restart.',
        'migrate_deferred': True,
        # Dev autoreloader restarts the worker (and runs the deferred migrate) on
        # its own when api/views.py is rewritten; only production needs a manual one.
        'restart_required': not _backend_autoreloads(),
        **_routing_service_notice(backend_root, manifest),
        **_datasource_key_notice(backend_root, manifest),
        **_derivation_schedule_notice(manifest),
        # The landing route and the theme the registry rebuild resolved. The
        # home notice used to be read only by the upgrade path, which never
        # assigned `home` — a NameError on every upgrade, and silence here.
        **_home_route_notice(home, module),
        **_theme_notice(home, module),
    }


# The one place a value chosen on migratis.ai becomes a line in a compose file.
# Every token must be an absolute http(s) URL and nothing else: the string is
# handed to a shell-driven entrypoint on this host, so anything carrying
# whitespace-separated surprises, quotes, `$`, backticks or `;` is discarded
# whole rather than sanitised. Migratis resolves these from its own catalog and
# never composes one from an identifier; this is the receiving end of the same
# rule, because a receiving end that trusts its sender is not a boundary.
_TILE_URL_RE = re.compile(r'^https?://[A-Za-z0-9._~:/?&=%+-]+$')


def _safe_tile_urls(raw: str) -> str:
    """The space-separated `tile_urls` value, or '' if anything is off."""
    tokens = (raw or '').split()
    if not tokens or len(tokens) > 16:
        return ''
    for token in tokens:
        if not _TILE_URL_RE.match(token) or '..' in token:
            return ''
    return ' '.join(tokens)


def _compose_env_path(backend_root: Path) -> Path:
    """The `.env` **Compose** reads — not the one Django reads.

    There are two, they sit one directory apart, and confusing them is the
    single most likely way to make this feature look broken while every file on
    disk says it should work:

    * ``backend/migratis/.env`` is the *Django settings* env. ``read_env()``
      resolves it relative to settings.py, and the backend process reads it.
      Compose variable substitution never looks at it.
    * ``backend/.env`` is what *Compose* reads, because the build scripts copy
      the compose file into ``backend/`` and run compose from there. Writing
      ``ROUTING_TILE_URLS`` into the first one and expecting ``tile_urls=${...}``
      to see it is the bug this function exists to prevent.

    The file may not exist yet — no install has ever needed it — and creating it
    disturbs nothing: the only other substitutions in the compose files
    (``DB_NAME``/``DB_USER``/``DB_PASSWORD``) all carry defaults and are absent
    from it either way. It is gitignored, like the Dockerfile and requirements
    beside it.
    """
    return backend_root / '.env'


def _apply_routing_tile_urls(backend_root: Path, manifest: dict, config: dict = None) -> str:
    """Write the map the application declared where Compose will find it.

    Returns the value written (or the one already in force), '' when there is
    nothing to write. Never starts anything: a file write is not a container
    start, which is what keeps this on the right side of the boundary the
    installer must not cross.

    Precedence is deliberate — a value the caller supplied wins over the
    manifest. The designer knows what the application is about; the host
    operator knows what their host can build, and they are the one who has to
    live with an extract measured in hours.
    """
    supplied = ((config or {}).get('routing') or {}).get('ROUTING_TILE_URLS')
    raw = supplied if supplied is not None else (manifest or {}).get('routing_tile_urls')
    value = _safe_tile_urls(raw or '')
    if not value:
        return ''
    _upsert_env_file(_compose_env_path(backend_root), {'ROUTING_TILE_URLS': value})
    return value


def _upsert_env_file(env_path: Path, updates: dict) -> None:
    """Upsert keys into an arbitrary env file, preserving other lines and order.

    The sibling of ``_update_env``, which is hard-wired to the Django env file.
    Kept separate rather than parameterised so neither call site can quietly
    start writing to the other file (see ``_compose_env_path``).
    """
    updates = {k: v for k, v in (updates or {}).items() if v not in (None, '')}
    if not updates:
        return
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    remaining = dict(updates)
    out = []
    for line in lines:
        key = line.split('=', 1)[0].strip() if '=' in line else ''
        if key in remaining:
            out.append(f'{key}={remaining.pop(key)}')
        else:
            out.append(line)
    for key, val in remaining.items():
        out.append(f'{key}={val}')
    env_path.write_text('\n'.join(out) + '\n')
    _chown_to_owner(env_path, env_path.parent)


def _routing_service_notice(backend_root: Path, manifest: dict = None) -> dict:
    """Say out loud that installing the module did not start the engine.

    This is the one step in the activation chain that does NOT follow from
    ticking the module. The installer is Django code running inside the api
    container: it writes files, patches settings, runs migrate and seed. It has
    no Docker socket — and must not be given one, because mounting the docker
    socket into a web-facing container is host root for anyone who reaches that
    endpoint. So an install with `routing` selected activates all of the code
    and none of the service.

    Returning `restart_required` already has exactly this shape — the code is in
    place, a human must do one thing — and this is the same honesty. Silence
    here would produce an installed app whose routes are quietly straight lines,
    which is the failure the whole routing module exists to remove.

    **The notice quotes the concrete value.** It used to say "build the tiles
    from an OSM extract" and link to geofabrik.de, which left the reader to guess
    a region for an application someone else designed — and the default they got
    by guessing nothing was Monaco. The application now declares the map it
    needs, so the step stops meaning "go find an extract" and starts meaning
    "run this".

    Returns {} when routing is not installed, or when an engine URL is already
    configured and nothing is owed.
    """
    if 'routing' not in _installed_framework_apps(backend_root):
        return {}
    if (getattr(settings, 'ROUTING_ENGINE_URL', '') or '').strip():
        return {}

    tile_urls = _safe_tile_urls((manifest or {}).get('routing_tile_urls') or '')
    extracts = [str(s) for s in ((manifest or {}).get('routing_extracts') or [])]
    env_path = _compose_env_path(backend_root)

    if tile_urls:
        coverage = (
            f'The application declares its map coverage as '
            f'{", ".join(extracts) or "the extract below"}, which has been '
            f'written to {env_path} as ROUTING_TILE_URLS. That is the file '
            f'Compose reads — not backend/migratis/.env, which is the Django '
            f'settings env and is invisible to variable substitution. Override '
            f'it there by hand if your host needs different coverage.'
        )
        tile_step = f'ROUTING_TILE_URLS={tile_urls}'
    else:
        coverage = (
            'The application declares no map coverage, so the engine will build '
            'the framework default (Monaco) — about a minute, and wrong for '
            'almost every real application. Choose the region your users are in '
            f'at https://download.geofabrik.de/ and set ROUTING_TILE_URLS in '
            f'{env_path}, which is the file Compose reads — not '
            f'backend/migratis/.env, which is the Django settings env and is '
            f'invisible to variable substitution.'
        )
        tile_step = ('Set ROUTING_TILE_URLS to the .pbf extract(s) you need, '
                     'space-separated.')

    return {
        'routing_service_required': {
            'reason': 'routing-engine-not-configured',
            'message': (
                'The routing module is installed, but no routing engine is '
                'configured — route fields will store the line exactly as '
                'traced. Start the engine and point ROUTING_ENGINE_URL at it; '
                'the installer cannot start a container. ' + coverage
            ),
            'tile_urls':        tile_urls,
            'tile_urls_file':   str(env_path),
            'routing_extracts': extracts,
            'steps': [
                tile_step,
                'docker compose --profile routing up -d',
                'The first start BUILDS THE TILES from that extract — minutes to '
                'hours, and the real disk/RAM spike. A bigger extract costs more '
                'of both.',
                'Set ROUTING_ENGINE_URL in backend/migratis/.env '
                '(e.g. http://base-routing:8002) and restart the backend.',
            ],
        }
    }


def _apply_datasource_keys(backend_root: Path, manifest: dict, config: dict = None) -> list:
    """Write the external-source keys the host operator supplied, and return the
    names still unset.

    SCOPE_external_data_sources.md@d2de531 §8.2 P6. The manifest carries the
    **declaration** — slug, url, paths, provides, auth mode and auth *name* — and
    never a secret: a key never leaves the deployment that holds it or the
    application that owns it (D12). So what arrives here is a list of env var
    NAMES, and the value is the operator's to supply.

    **Which `.env`** is the trap `_apply_routing_tile_urls` documents one
    function up, with the opposite answer, and for the reason that decides it:
    *whoever does the reading owns the file.* `ROUTING_TILE_URLS` goes to
    `backend/.env` because **Compose** substitutes it into the routing service.
    A data-source key is read by the **Django process** through
    `settings_patch.py`, so it goes to `backend/migratis/.env`, which is the
    file `read_env()` resolves. Writing it to the Compose env would leave every
    lookup answering `datasource-refused` with a key sitting on disk one
    directory away.
    """
    names = list((manifest or {}).get('datasource_keys') or [])
    if not names:
        return []
    supplied = (config or {}).get('datasource') or {}
    updates = {name: supplied[name] for name in names
               if isinstance(supplied.get(name), str) and supplied[name].strip()}
    if updates:
        _update_env(backend_root, updates)
    env_path = backend_root / 'migratis' / '.env'
    present = set()
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            key, _, value = line.partition('=')
            if value.strip():
                present.add(key.strip())
    return [name for name in names if name not in present]


def _datasource_key_notice(backend_root: Path, manifest: dict = None) -> dict:
    """Say out loud which keys the application still needs.

    The `routing_service_required` shape exactly, and for the same reason: the
    install activated all of the code and none of the access, and silence here
    produces an application whose lookup button answers `datasource-refused`
    forever with the explanation nowhere.

    Returns {} when nothing is missing, so a fully-configured install says
    nothing.
    """
    missing = _apply_datasource_keys(backend_root, manifest, None)
    if not missing:
        return {}
    return {
        'datasource_key_required': {
            'reason': 'datasource-credential-missing',
            'message': (
                'This application reads from an external API that needs a key. '
                'Migratis never receives or ships one — a key belongs to the '
                'deployment that holds it. Set the variable(s) below and restart '
                'the backend; until then the lookup button will report that the '
                'source refused the request.'
            ),
            'settings': missing,
            'settings_file': str(backend_root / 'migratis' / '.env'),
            'steps': [
                'Obtain a key from each provider (see the source\'s documentation '
                'link on the Data sources page).',
                'Add each NAME=value line to backend/migratis/.env — the file '
                'Django reads, not the Compose one beside it.',
                'Restart the backend.',
            ],
        }
    }


def _derivation_schedule_notice(manifest: dict = None) -> dict:
    """The crontab trap, said out loud (SCOPE_calculated_tables.md@753d52c §9).

    `manage.py crontab add` runs once, at container boot. A module that brings a
    scheduled calculated table appends to CRONJOBS through its settings patch,
    and that schedule stays inert until something re-runs the command — which
    the backend's restart does. Returns {} when nothing is scheduled.
    """
    schedules = list((manifest or {}).get('derivation_schedules') or [])
    if not schedules:
        return {}
    return {
        'derivation_schedule_requires_restart': {
            'reason': 'derivation-schedule-inert-until-restart',
            'message': (
                'This application recalculates some of its tables on a schedule '
                f'({", ".join(schedules)}). The schedule is registered when the '
                'backend container starts, so it does not run until the backend '
                'is restarted.'
            ),
            'steps': ['Restart the backend container (it re-runs `manage.py crontab add`).'],
        }
    }


def _theme_notice(registry: dict = None, module: str = '') -> dict:
    """Say whose theme the shell now wears (D8 — one per deployment, last
    installed wins, reported). Silent when the module just installed neither
    took the theme nor lost it."""
    theme = (registry or {}).get('theme') or {}
    winner = theme.get('module') or ''
    displaced = theme.get('displaced') or []
    if not winner or (winner != module and module not in displaced):
        return {}
    if winner == module:
        message = f"This deployment now wears the {module} application's theme."
        if displaced:
            message += (' The most recently installed application wins, so '
                        + ', '.join(displaced) + " keeps its pages but not its colours.")
    else:
        message = (f"The {module} application declares a theme, but {winner} was "
                   f"installed after it and its theme is the one applied.")
    return {'module_theme': {'reason': 'module-theme', 'message': message,
                             'module': winner, 'displaced': displaced}}


def _home_route_notice(home: dict = None, module: str = '') -> dict:
    """Say which page now answers `/`, and which claim lost.

    Composed pages, D1. Two installed modules may each declare a landing page;
    one of them has to win, and the rule is last-installed-wins. Resolving it
    in silence is the failure the decision names by hand — a declaration
    accepted and ignored — so the install response carries both halves: the
    page that took the route, and every page that asked and did not get it.

    Returns {} when no installed module claims a landing route, and when the
    module just installed neither took `/` nor lost it — an install that
    changed nothing about the landing route says nothing.
    """
    if not home or not home.get('path'):
        return {}
    displaced = [c for c in (home.get('displaced') or []) if c.get('module')]
    if home.get('module') != module and not any(c['module'] == module for c in displaced):
        return {}
    notice = {
        'reason':  'module-home-route',
        'message': (
            f"The home page ( / ) now opens {home.get('label') or home['path']} "
            f"from the {home['module']} application."
        ),
        'path':    home['path'],
        'module':  home['module'],
    }
    if displaced:
        notice['displaced'] = [
            {'module': c['module'], 'path': c['path'], 'label': c['label']}
            for c in displaced
        ]
        notice['message'] += (
            ' The most recently installed application wins, so '
            + ', '.join(
                f"{c['label'] or c['path']} ({c['module']})" for c in displaced
            )
            + ' keeps its own menu entry but no longer answers / .'
        )
    return {'module_home_route': notice}


def _installed_framework_apps(backend_root: Path) -> set:
    """
    Return the set of framework router keys whose Django app is currently active
    in INSTALLED_APPS — scanning base settings.py plus every remaining
    settings_patches/<module>.py. Commented-out lines are ignored, so a framework
    app counts as active only if some currently-installed module still requires it.
    """
    texts = []
    settings_file = backend_root / 'migratis' / 'settings.py'
    if settings_file.exists():
        texts.append(settings_file.read_text())
    patches_dir = _patches_dir(backend_root)
    if patches_dir.exists():
        for patch in patches_dir.glob('*.py'):
            try:
                texts.append(patch.read_text())
            except OSError:
                pass

    active = set()
    for key, _rname, _rmod, _rpath in _FRAMEWORK_ROUTERS:
        token = f'migratis.{key}.apps'
        for txt in texts:
            if any(token in line and not line.strip().startswith('#')
                   for line in txt.splitlines()):
                active.add(key)
                break
    return active


def _sync_framework_routers(backend_root: Path) -> bool:
    """
    Reconcile the framework router imports/mounts in api/views.py with the set of
    framework apps still present in INSTALLED_APPS. Uncomment routers whose app is
    active; comment routers whose app is no longer installed. Idempotent.

    This is the uninstall counterpart to step 2 of _apply_package: install
    uncomments routers a module needs, and this re-comments them once no remaining
    module needs them — preventing api/views.py from importing models for an app
    that is no longer in INSTALLED_APPS.
    """
    api_views = backend_root / 'migratis' / 'api' / 'views.py'
    if not api_views.exists():
        return False

    txt    = api_views.read_text()
    active = _installed_framework_apps(backend_root)
    changed = False
    for key, rname, rmod, rpath in _FRAMEWORK_ROUTERS:
        for stmt in (f'from {rmod} import router as {rname}',
                     f'api.add_router("{rpath}", {rname})'):
            commented = f'# {stmt}'
            if key in active:
                if commented in txt:
                    txt = txt.replace(commented, stmt)
                    changed = True
            else:
                # Only comment a statement that is currently active (the commented
                # form absent guards against double-commenting and against the
                # aligned always-on i18n/cookie mounts that use different spacing).
                if commented not in txt and stmt in txt:
                    txt = txt.replace(stmt, commented)
                    changed = True

    if changed:
        api_views.write_text(txt)
        _chown_to_owner(api_views, backend_root)
    return changed


# --------------------------------------------------------------------------- #
# Frontend feature flags + language reconciliation
# --------------------------------------------------------------------------- #

# Frontend feature flag (frontend/src/settings.js) → framework app key. Toggled
# to match the apps currently in INSTALLED_APPS so module routes/links light up
# (without this, /register and friends stay gated off and render blank).
_FRONTEND_FLAGS = [
    ('USER',         'user'),
    ('SUBSCRIPTION', 'subscription'),
    ('SUPPORT',      'support'),
    ('COOKIE',       'cookie'),
    ('CREDITS',      'credits'),
    ('ROUTING',      'routing'),
    ('DATASOURCE',   'datasource'),
]

_LANG_NAMES = {
    'en': 'English', 'fr': 'French', 'es': 'Spanish', 'ro': 'Romanian',
    'pt': 'Portuguese', 'de': 'German', 'it': 'Italian', 'nl': 'Dutch',
    'zh': 'Chinese',
}


def _chown_to_owner(path: Path, backend_root: Path):
    """Best-effort chown a single written file back to the volume owner so files
    created while the container runs as root stay editable by the host user."""
    uid, gid = _volume_owner(backend_root)
    if uid != 0:
        try:
            os.chown(path, uid, gid)
        except OSError:
            pass


def _sync_frontend_flags(backend_root: Path, frontend_root: Path) -> bool:
    """
    Reconcile the feature flags in frontend/src/settings.js with the framework
    apps currently in INSTALLED_APPS. Mirrors _sync_framework_routers: install
    turns a flag on, uninstall turns it back off once no module needs it. Without
    this the user/subscription/support/cookie routes in App.js stay gated off
    (e.g. /register renders blank). Idempotent.
    """
    settings_js = frontend_root / 'settings.js'
    if not settings_js.exists():
        return False

    txt     = settings_js.read_text()
    active  = _installed_framework_apps(backend_root)
    changed = False
    for flag, key in _FRONTEND_FLAGS:
        desired = 'true' if key in active else 'false'
        pattern = re.compile(rf'(export const {flag}\s*=\s*)(?:true|false)(\s*;)')
        new_txt = pattern.sub(rf'\g<1>{desired}\g<2>', txt)
        if new_txt != txt:
            txt = new_txt
            changed = True

    if changed:
        settings_js.write_text(txt)
        _chown_to_owner(settings_js, backend_root)
    return changed


def _installed_manifests(backend_root: Path) -> list:
    """Return manifest dicts for every installed module, ordered oldest→newest by
    file mtime so the most-recently-installed app wins for the primary language."""
    patches_dir = _patches_dir(backend_root)
    out = []
    if patches_dir.exists():
        for mf in patches_dir.glob('*_manifest.json'):
            try:
                out.append((mf.stat().st_mtime, json.loads(mf.read_text())))
            except (OSError, ValueError):
                pass
    out.sort(key=lambda t: t[0])
    return [m for _mtime, m in out]


def _language_config(backend_root: Path):
    """Compute (primary_language, [codes]) from installed manifests. primary =
    most-recently-installed app's main_language; codes = union of every app's
    main_language ∪ languages. Returns (None, []) when no app is installed."""
    manifests = _installed_manifests(backend_root)
    if not manifests:
        return None, []
    codes = set()
    primary = None
    for m in manifests:
        main = m.get('main_language') or 'en'
        codes.add(main)
        codes.update(m.get('languages') or [])
        primary = main  # newest wins (manifests are oldest→newest)
    return primary, sorted(codes)


def _write_language_patch(backend_root: Path) -> None:
    """Write settings_patches/zzz_language.py so backend LANGUAGE_CODE/LANGUAGES
    follow the installed app's main_language. Named to sort last among patches so
    it wins over the base settings.py default and any module patch. Removed when
    no app remains."""
    patch = _patches_dir(backend_root) / 'zzz_language.py'
    primary, codes = _language_config(backend_root)
    if not primary:
        if patch.exists():
            patch.unlink()
        return
    langs = ', '.join(f"('{c}', '{_LANG_NAMES.get(c, c.upper())}')" for c in codes)
    patch.write_text(
        "# ── language ── managed by the installer; follows the installed app ──\n"
        f"LANGUAGE_CODE = '{primary}'\n"
        f"LANGUAGES = [{langs}]\n"
    )
    _chown_to_owner(patch, backend_root)


def _sync_frontend_language(backend_root: Path, frontend_root: Path) -> bool:
    """Patch frontend/src/i18n.js fallbackLng + supportedLngs to match the
    installed app's languages (reverts to 'en' when none). The default language
    becomes the app's main_language; with the i18n module its chosen languages
    become selectable. Idempotent."""
    i18n_js = frontend_root / 'i18n.js'
    if not i18n_js.exists():
        return False
    primary, codes = _language_config(backend_root)
    if not primary:
        primary, codes = 'en', ['en']
    supported = '[' + ', '.join(f"'{c}'" for c in codes) + ']'

    txt = i18n_js.read_text()
    new = re.sub(r"fallbackLng:\s*'[^']*'", f"fallbackLng: '{primary}'", txt)
    new = re.sub(r"supportedLngs:\s*\[[^\]]*\]", f"supportedLngs: {supported}", new)
    if new != txt:
        i18n_js.write_text(new)
        _chown_to_owner(i18n_js, backend_root)
        return True
    return False


def _update_env(backend_root: Path, updates: dict) -> None:
    """Upsert keys into the base .env (backend/migratis/.env), preserving other
    lines and order. Only non-empty values are written. Persists the EMAIL_*/
    STRIPE_* settings collected by the install wizard."""
    updates = {k: v for k, v in (updates or {}).items() if v not in (None, '')}
    if not updates:
        return
    env_path  = backend_root / 'migratis' / '.env'
    lines     = env_path.read_text().splitlines() if env_path.exists() else []
    remaining = dict(updates)
    out = []
    for line in lines:
        key = line.split('=', 1)[0].strip() if '=' in line else ''
        if key in remaining:
            out.append(f'{key}={remaining.pop(key)}')
        else:
            out.append(line)
    for key, val in remaining.items():
        out.append(f'{key}={val}')
    env_path.write_text('\n'.join(out) + '\n')
    _chown_to_owner(env_path, backend_root)


def _set_frontend_stripe_key(backend_root: Path, frontend_root: Path, pub_key: str):
    """Override the publishable STRIPE_API_KEY literal in frontend/src/settings.js."""
    if not pub_key:
        return
    settings_js = frontend_root / 'settings.js'
    if not settings_js.exists():
        return
    txt = settings_js.read_text()
    new = re.sub(
        r"(export const STRIPE_API_KEY\s*=\s*).*?(;)",
        lambda m: f'{m.group(1)}"{pub_key}"{m.group(2)}',
        txt, count=1,
    )
    if new != txt:
        settings_js.write_text(new)
        _chown_to_owner(settings_js, backend_root)


def _apply_install_config(backend_root: Path, frontend_root: Path, config: dict) -> dict:
    """Apply the wizard config: write EMAIL_*/STRIPE_* to .env, set the frontend
    publishable key, and return the admin credentials to defer for superuser
    creation (the user tables don't exist until migrate runs). Returns {} when no
    admin was supplied."""
    config = config or {}
    env_updates = {}
    env_updates.update(config.get('email') or {})
    stripe = config.get('stripe') or {}
    env_updates.update({k: v for k, v in stripe.items() if k != 'STRIPE_API_KEY'})
    # Road routing: the address of the engine the operator runs. Same shape as
    # the Stripe keys — a value the installer can only write down, never
    # provide. Empty (or absent) leaves the feature off, which is the correct
    # state for a host with no engine: route fields still work and store the
    # line exactly as traced.
    routing = config.get('routing') or {}
    if routing.get('ROUTING_ENGINE_URL') is not None:
        env_updates['ROUTING_ENGINE_URL'] = routing['ROUTING_ENGINE_URL']
    if routing.get('ROUTING_ENGINE'):
        env_updates['ROUTING_ENGINE'] = routing['ROUTING_ENGINE']
    _update_env(backend_root, env_updates)

    if frontend_root.exists():
        _set_frontend_stripe_key(backend_root, frontend_root, stripe.get('STRIPE_API_KEY', ''))

    admin = config.get('admin') or {}
    if admin.get('email') and admin.get('password'):
        return {'email': admin['email'], 'password': admin['password']}
    return {}


class UninstallWouldOrphanData(Exception):
    """`migrate <module> zero` failed and the module still holds database state.

    Carries what is left, so the refusal can name it.
    """

    def __init__(self, tables, migrations, migrate_output):
        super().__init__('uninstall-would-orphan-data')
        self.tables = tables
        self.migrations = migrations
        self.migrate_output = migrate_output


def _module_tables(module: str) -> list:
    """Tables this module still owns in the database.

    The app registry is the authoritative list, but a module whose `models.py`
    no longer imports has no registry entry and its tables are still there — so
    the default `<app_label>_<model>` prefix is unioned in, and the result is
    intersected with the tables that actually exist.
    """
    from django.apps import apps as django_apps
    from django.db import connection

    named = set()
    try:
        for model in django_apps.get_app_config(module).get_models():
            named.add(model._meta.db_table)
            for m2m in model._meta.local_many_to_many:
                through = m2m.remote_field.through
                if through is not None:
                    named.add(through._meta.db_table)
    except LookupError:
        pass

    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
    named |= {t for t in existing if t.startswith(f'{module}_')}
    return sorted(named & existing)


def _module_migration_rows(module: str) -> list:
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT name FROM django_migrations WHERE app = %s ORDER BY name', [module]
        )
        return [row[0] for row in cursor.fetchall()]


def _drop_module_state(module: str, backend_root: Path) -> dict:
    """Back the module's data up, then drop its tables and migration rows.

    Only ever reached through `force`. The backup is not optional and its
    failure is fatal — the upgrade path's rule, for the same reason: *no backup,
    no destructive change.*
    """
    from django.db import connection

    ts = datetime.now(dt_timezone.utc).strftime('%Y%m%d_%H%M%S')
    backup_dir = backend_root / 'backups' / f'{module}_uninstall_{ts}'
    backup_dir.mkdir(parents=True, exist_ok=True)
    dump = subprocess.run(
        ['python', 'manage.py', 'dumpdata', module, '--indent', '2',
         '-o', str(backup_dir / 'data.json')],
        cwd=str(backend_root), capture_output=True, text=True, timeout=300,
    )
    if dump.returncode != 0:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise RuntimeError(
            f'backup-failed: {(dump.stderr or dump.stdout)[-500:]}'
        )
    if (backend_root / module).exists():
        shutil.copytree(backend_root / module, backup_dir / 'backend', dirs_exist_ok=True)

    tables = _module_tables(module)
    rows = _module_migration_rows(module)
    cascade = ' CASCADE' if connection.vendor == 'postgresql' else ''
    with connection.constraint_checks_disabled():
        with connection.cursor() as cursor:
            for table in tables:
                cursor.execute(
                    f'DROP TABLE IF EXISTS {connection.ops.quote_name(table)}{cascade}'
                )
            cursor.execute('DELETE FROM django_migrations WHERE app = %s', [module])
    return {'backup': str(backup_dir), 'tables_dropped': tables,
            'migration_rows_deleted': rows}


def _remove_module_role_groups(module: str) -> list:
    """Delete the auth Groups this module's role ladder created.

    `roles.bootstrap_role_groups` creates one `django.contrib.auth` Group per
    non-anonymous role, namespaced `{module}:{role}` precisely so two installed
    applications cannot share one. Uninstall dropped the module's tables, its
    migration rows, its settings patch and both source trees — and left those
    Groups behind, with their members still in them, for an application that no
    longer exists. They then show up in every Group picker in the Django admin,
    and an install of a *different* module that happens to reuse the name finds
    a ladder already populated with strangers.

    The namespace is what makes this safe to do by prefix: `{module}:` can only
    have been written by this module. A pre-namespacing bare Group (`admin`) is
    deliberately NOT matched — it may be any application's, or the deployment's
    own, and guessing there is how one uninstall takes down another app's roles.

    Deleting a Group removes its memberships with it; the user rows are
    untouched.
    """
    from django.contrib.auth.models import Group

    groups = list(Group.objects.filter(name__startswith=f'{module}:')
                  .values_list('name', flat=True))
    if groups:
        Group.objects.filter(name__startswith=f'{module}:').delete()
    return sorted(groups)


def _remove_module(module: str, backend_root: Path, force: bool = False) -> dict:
    """
    Reverse _apply_package for a given module.

    **A failed unwind is not a successful uninstall.** Step 1 runs
    `migrate <module> zero`, and that command fails outright when the module's
    migration graph is broken — which is exactly the state a botched install
    leaves behind. This used to record `migrate_ok: False` and carry on deleting
    files, so the tables and the `django_migrations` rows survived with nothing
    left on disk that mentioned them; the next install then failed on
    "table already exists" with nothing anywhere connecting the two.

    So a failed unwind is now sorted into the two cases it actually covers:

    * **Nothing left to unwind** — the module never migrated, so `zero` had no
      work to do and its failure means nothing. Proceed. This is the common
      case, and it is the one a broken package produces: the install died before
      `migrate` ever succeeded.
    * **State left behind** — refuse, before a single file is deleted, and name
      the tables and migration rows that would have been orphaned. Deleting the
      files here is what makes the problem un-diagnosable later.

    `force` is the way out of the second case, since refusing with no remedy
    just trades one dead end for another: it backs the data up with `dumpdata`
    and then drops the tables and the migration rows. The backup is not
    optional and its failure is fatal — the upgrade path's rule, for the same
    reason.
    """
    frontend_root = Path(getattr(settings, 'FRONTEND_SRC_DIR', '/frontend/src'))
    patches_dir   = _patches_dir(backend_root)

    # ── 0. Fix any broken migration imports (e.g. `import backend.<module>.*`)
    #       and clear __pycache__ so Python doesn't use stale .pyc files.
    migrations_dir = backend_root / module / 'migrations'
    if migrations_dir.exists():
        for mig in migrations_dir.glob('*.py'):
            try:
                txt = mig.read_text()
                if 'backend.' in txt:
                    mig.write_text(txt.replace('backend.', ''))
            except OSError:
                pass
        pycache = migrations_dir / '__pycache__'
        if pycache.exists():
            shutil.rmtree(pycache, ignore_errors=True)
    # Also clear the module-level __pycache__
    mod_pycache = backend_root / module / '__pycache__'
    if mod_pycache.exists():
        shutil.rmtree(mod_pycache, ignore_errors=True)

    # ── 1. Migrate to zero ────────────────────────────────────────────────
    # Must run while the app directory and settings patch still exist so that
    # Django can find migration files and the app is in INSTALLED_APPS.
    migrate = subprocess.run(
        ['python', 'manage.py', 'migrate', module, 'zero'],
        cwd=str(backend_root), capture_output=True, text=True, timeout=120,
    )

    # ── 1b. A failed unwind: is there anything left, or was there nothing? ─
    # Asked BEFORE anything is deleted, because the answer decides whether
    # deleting is safe and because the files are what make the leftovers
    # identifiable afterwards.
    forced = None
    if migrate.returncode != 0:
        tables = _module_tables(module)
        rows = _module_migration_rows(module)
        if tables or rows:
            if not force:
                raise UninstallWouldOrphanData(
                    tables, rows, (migrate.stderr or migrate.stdout)[-1000:],
                )
            forced = _drop_module_state(module, backend_root)

    # ── 1c. Drop the module's role Groups ─────────────────────────────────
    # After the refusal above, so an uninstall that stops on orphaned data
    # leaves the ladder its users are still in exactly as it found it.
    groups_removed = _remove_module_role_groups(module)

    # ── 2. Delete settings patch file FIRST ───────────────────────────────
    # Deleting the patch removes the app from INSTALLED_APPS before the app
    # directory is removed. The StatReloader fires here and reloads Django
    # cleanly (no app, no migration warning). Deleting the directory afterwards
    # triggers at most another harmless reload.
    for fname in [f'{module}.py', f'{module}_additions.json', f'{module}_manifest.json']:
        f = patches_dir / fname
        if f.exists():
            f.unlink()

    # ── 2b. Re-comment framework routers no longer needed ─────────────────
    # Install uncomments routers in api/views.py; mirror that on uninstall so we
    # never import models for an app that has just left INSTALLED_APPS (which
    # Django reports as "Model ... doesn't declare an explicit app_label").
    # Runs after the patch file is deleted so the active-app scan reflects the
    # removal, and before the app directory is gone.
    _sync_framework_routers(backend_root)

    # ── 2c. Reconcile feature flags + language for the remaining apps ──────
    # Mirror install: turn flags back off and revert the default language once no
    # remaining app needs them (resets to base 'en' when the last app is removed).
    _write_language_patch(backend_root)
    if frontend_root.exists():
        _sync_frontend_flags(backend_root, frontend_root)
        _sync_frontend_language(backend_root, frontend_root)

    # ── 3. Remove backend app directory ───────────────────────────────────
    app_dir = backend_root / module
    if app_dir.exists():
        shutil.rmtree(app_dir)

    # ── 4. Remove frontend module directory ───────────────────────────────
    frontend_ok = False
    module_dir  = frontend_root / module
    if module_dir.exists():
        shutil.rmtree(module_dir)
        frontend_ok = True

    # ── 5. Rebuild module_registry.js (without the removed module) ────────
    if frontend_root.exists():
        _rebuild_registry(backend_root, frontend_root)
        frontend_ok = True

    return {
        'success':          True,
        'module':           module,
        'frontend_ok':      frontend_ok,
        'migrate_ok':       migrate.returncode == 0,
        # The `{module}:{role}` auth Groups the ladder created. Named, because
        # a membership silently disappearing is exactly what an admin needs to
        # be able to trace afterwards.
        'groups_removed':   groups_removed,
        # `migrate_ok: false` on its own never said whether that mattered. This
        # does: the module owns no tables and no migration rows any more,
        # whichever way that came about.
        'database_clean':   not (_module_tables(module) or _module_migration_rows(module)),
        'forced_cleanup':   forced,
        'migrate_output':   (migrate.stdout or migrate.stderr)[-1000:],
        # See _apply_package: in dev the autoreloader reloads on the api/views.py
        # change; only production requires a manual restart to drop the module.
        'restart_required': not _backend_autoreloads(),
    }


def _build_install_instructions(module: str, additions: dict) -> str:
    imports = '\n'.join(additions.get('imports', []))
    routes  = '\n'.join(additions.get('routes',  []))
    return (
        f"# Frontend install — {module}\n\n"
        f"## 1. Copy files\n"
        f"Extract the `src/` folder into `frontend/src/`.\n\n"
        f"## 2. module_registry.js is updated automatically by the installer.\n\n"
        f"## 3. Restart the frontend\n"
        f"```bash\nnpm start\n```\n"
    )

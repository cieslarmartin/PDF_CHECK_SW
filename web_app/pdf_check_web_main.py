# pdf_dokucheck_pro_v41_with_api.py
# DokuCheck - Build 41 (Flask verze s API + Agent data)
# AKTUALIZACE 41: Excel export, TSA filtr, příprava pro licenční systém
# Režimy: "Z Agenta" (primární) | "Serverová / Cloudová kontrola" (upload/disk)
#
# © 2025 Ing. Martin Cieślar
#
# Spuštění: python pdf_check_web_main.py

from flask import Flask, request, jsonify, render_template_string, render_template, Response, redirect, url_for, session, flash, current_app, send_from_directory, make_response
import io
import logging
import re
import os
import sys
import traceback
import json
import subprocess
import threading
import webbrowser

# Nejdřív musí být ve sys.path složka web_app (tento soubor), jinak „import version“ může načíst
# omylem /home/.../version.py v kořeni klonu (starý WEB_BUILD), pokud tam někde vznikl.
_WEB_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _WEB_APP_DIR not in sys.path:
    sys.path.insert(0, _WEB_APP_DIR)
_PROJECT_ROOT = os.path.dirname(_WEB_APP_DIR)
if _PROJECT_ROOT not in sys.path:
    sys.path.append(_PROJECT_ROOT)

# NOVÉ IMPORTY PRO API:
from api_endpoint import register_api_routes, consume_one_time_token
from database import Database
try:
    from settings_loader import get_pricing_tarifs, get_email_order_confirmation_subject, load_settings_for_views, DEFAULT_PRICING_TARIFS, normalize_tarif_slug, get_tarif_display_name
except ImportError:
    get_pricing_tarifs = get_email_order_confirmation_subject = load_settings_for_views = None
    normalize_tarif_slug = get_tarif_display_name = None
    DEFAULT_PRICING_TARIFS = {"basic": {"label": "Basic", "amount_czk": 1090}, "pro": {"label": "Pro", "amount_czk": 1590}, "firemni": {"label": "Firemní", "amount_czk": 6360}}

# NOVÉ: Admin systém
from admin_routes import admin_bp, get_db, admin_required
from version import (
    WEB_BUILD,
    WEB_VERSION,
    BUILD_NOTES,
    AGENT_BUILD_ID,
    AGENT_VERSION_DISPLAY,
)
try:
    from tsa_registry import is_tsa_issuer_qualified
except ImportError:
    def is_tsa_issuer_qualified(tsa_issuer):
        return False

# =============================================================================
# AUTOMATICKÉ UVOLNĚNÍ PORTU
# =============================================================================

def kill_port(port=5000):
    """Zabije všechny procesy na daném portu před spuštěním"""
    try:
        result = subprocess.run(
            f'netstat -ano | findstr :{port}',
            shell=True, capture_output=True, text=True
        )
        killed = []
        for line in result.stdout.strip().split('\n'):
            if 'LISTENING' in line:
                parts = line.strip().split()
                if parts:
                    pid = parts[-1]
                    if pid not in killed and pid.isdigit():
                        subprocess.run(f'taskkill /F /PID {pid}', shell=True, 
                                      capture_output=True, stderr=subprocess.DEVNULL)
                        killed.append(pid)
        if killed:
            print(f"  Uvolněn port {port} (ukončeno {len(killed)} procesů)")
    except:
        pass

app = Flask(__name__, template_folder='templates')
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024


def _allow_local_disk_scan():
    """Skenování disků jen na localhost / s ALLOW_SCAN_FOLDER=1 – nikdy na PythonAnywhere."""
    if os.environ.get('PYTHONANYWHERE_SITE') or os.environ.get('PYTHONANYWHERE_DOMAIN'):
        return False
    if os.environ.get('ALLOW_SCAN_FOLDER', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        return True
    try:
        host = (request.host or '').split(':')[0].lower()
    except RuntimeError:
        host = ''
    return host in ('127.0.0.1', 'localhost')


# =============================================================================
# PRIVÁTNÍ MOBILNÍ ADMIN (PWA) – pouze pro admina, bez dopadu na veřejný web
# =============================================================================

@app.route('/admin/m-dashboard', methods=['GET'])
@admin_required
def admin_mobile_dashboard():
    """Privátní mobilní dashboard (PWA)."""
    return render_template('admin/mobile_app.html')


@app.route('/admin/m-dashboard/manifest.json', methods=['GET'])
@admin_required
def admin_mobile_manifest():
    resp = make_response(send_from_directory('static/admin_mobile_pwa', 'manifest.json'))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/admin/m-dashboard/service-worker.js', methods=['GET'])
@admin_required
def admin_mobile_service_worker():
    resp = make_response(send_from_directory('static/admin_mobile_pwa', 'service-worker.js'))
    resp.headers['Content-Type'] = 'application/javascript; charset=utf-8'
    resp.headers['Cache-Control'] = 'no-store'
    return resp

# Kanonická doména a HTTPS (obcházení problému s DNS přesměrováním na Wedosu)
CANONICAL_HOST = 'www.dokucheck.cz'
BARE_DOMAIN = 'dokucheck.cz'


@app.before_request
def inject_mail_config_from_db():
    """Načte nastavení e-mailů z DB (Nastavení → E-maily) do app.config; má přednost před env."""
    try:
        db = get_db()
        for key, config_key in [
            ('mail_server', 'MAIL_SERVER'), ('mail_username', 'MAIL_USERNAME'),
            ('mail_default_sender', 'MAIL_DEFAULT_SENDER'),
            ('order_notification_email', 'ORDER_NOTIFICATION_EMAIL'), ('admin_info_email', 'ADMIN_INFO_EMAIL'),
        ]:
            val = (db.get_global_setting(key, '') or '').strip()
            if val:
                current_app.config[config_key] = val
        port_val = (db.get_global_setting('mail_port', '') or '').strip()
        if port_val:
            try:
                current_app.config['MAIL_PORT'] = int(port_val)
            except ValueError:
                pass
    except Exception:
        pass


def _is_local_host(host: str) -> bool:
    """Lokální / vývojová adresa – nepřesměrovávat na HTTPS ani na www.

    Kromě localhost sem patří i privátní IP rozsahy: 10.0.2.2 je adresa,
    pod kterou Android emulátor vidí tento počítač (test mobilní aplikace),
    a 192.168.x.x / 172.16-31.x.x je běžná domácí či firemní síť.
    """
    h = (host or '').strip().lower()
    if h in ('127.0.0.1', 'localhost', '::1', '0.0.0.0'):
        return True
    if h.endswith('.local'):
        return True
    parts = h.split('.')
    if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        a, b = int(parts[0]), int(parts[1])
        if a == 10 or a == 127 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31):
            return True
    return False


@app.before_request
def enforce_https_and_www():
    """
    Vynucení HTTPS a kanonické URL www.dokucheck.cz.
    Na PythonAnywhere se HTTPS detekuje přes hlavičku X-Forwarded-Proto.
    Na localhost (run_local.py) se přesměrování neprovádí – běží čistě HTTP na 8080.
    """
    host = (request.host or '').split(':')[0].lower()
    if _is_local_host(host):
        return None  # Lokální testování (localhost, LAN, Android emulátor) – žádné HTTPS/www přesměrování

    # HTTPS: za proxy (PythonAnywhere) přichází X-Forwarded-Proto
    is_https = request.is_secure or (request.headers.get('X-Forwarded-Proto') == 'https')
    full_path = (request.full_path or request.path or '/').rstrip('?')
    if not full_path.startswith('/'):
        full_path = '/' + full_path

    # Doména bez www -> trvalé přesměrování na https://www.dokucheck.cz
    if host == BARE_DOMAIN:
        target = f'https://{CANONICAL_HOST}{full_path}'
        return redirect(target, code=301)

    # HTTP -> trvalé přesměrování na HTTPS (zachovat host a cestu)
    if not is_https:
        target = f'https://{request.host}{full_path}'
        return redirect(target, code=301)


@app.before_request
def redirect_admin_login_trailing_slash():
    """`/admin/` a `/login/` bez tohoto vrací Flask 404 (strict_slashes). Přesměrování na cestu bez koncového lomítka."""
    p = request.path or ''
    if len(p) <= 1 or not p.endswith('/'):
        return None
    if (
        p == '/admin/'
        or p.startswith('/admin/')
        or p == '/login/'
        or p.startswith('/login/')
        or p == '/logout/'
        or p.startswith('/logout/')
        or p == '/setup/'
        or p.startswith('/setup/')
    ):
        target = p.rstrip('/')
        qs = request.query_string.decode() if request.query_string else ''
        loc = target + ('?' + qs if qs else '')
        return redirect(loc, code=308)
    return None


_SKIP_PREFIXES = ('/static/', '/admin', '/api/', '/favicon', '/login', '/logout', '/setup', '/__')

@app.before_request
def csrf_before_request():
    try:
        from csrf_protect import csrf_protect_request
        return csrf_protect_request()
    except ImportError:
        return None


@app.after_request
def security_headers(response):
    """Bezpečnostní HTTP hlavičky (bez dopadu na API logiku)."""
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    # HSTS jen přes HTTPS / za proxy
    is_https = request.is_secure or (request.headers.get('X-Forwarded-Proto') == 'https')
    if is_https:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    return response


@app.after_request
def track_page_view(response):
    """Zaznamenává návštěvy všech veřejných HTML stránek (ne API/statika/admin)."""
    if response.status_code >= 300:
        return response
    # Jen HTML odpovědi (ne JSON/SSE/binárky)
    ctype = (response.content_type or '').lower()
    if ctype and 'text/html' not in ctype:
        return response
    path = request.path or '/'
    if any(path.startswith(p) for p in _SKIP_PREFIXES):
        return response
    try:
        from analytics_ua import (
            is_bot_user_agent, parse_device_type, parse_browser, make_visitor_id,
        )
        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
        referrer = (request.referrer or '')[:500]
        if referrer and ('dokucheck.cz' in referrer or '127.0.0.1' in referrer or 'localhost' in referrer):
            referrer = ''
        ua = (request.headers.get('User-Agent') or '')[:300]
        is_bot = is_bot_user_agent(ua)
        visitor_id = make_visitor_id(ip, ua)
        device_type = parse_device_type(ua)
        browser = parse_browser(ua)
        utm_source = request.args.get('utm_source', '')[:100]
        utm_medium = request.args.get('utm_medium', '')[:100]
        utm_campaign = request.args.get('utm_campaign', '')[:100]
        db = Database()
        db.record_page_view(
            ip, path, referrer=referrer or None,
            utm_source=utm_source or None,
            utm_medium=utm_medium or None,
            utm_campaign=utm_campaign or None,
            user_agent=ua or None,
            visitor_id=visitor_id,
            device_type=device_type,
            browser=browser,
            is_bot=1 if is_bot else 0,
        )
    except Exception:
        pass
    return response


@app.errorhandler(500)
def handle_500(error):
    """Zapíše pád serveru do admin systémových logů (nikdy nesmí shodit odpověď)."""
    try:
        msg = str(getattr(error, 'original_exception', None) or error)[:2000]
        Database().insert_system_log('ERROR', f'HTTP 500: {msg}')
    except Exception:
        pass
    return ('Interní chyba serveru', 500)


@app.context_processor
def inject_csrf_token():
    try:
        from csrf_protect import get_csrf_token
        return {'csrf_token': get_csrf_token}
    except ImportError:
        return {'csrf_token': lambda: ''}


@app.context_processor
def inject_web_build():
    """Číslo buildu a poznámky k buildu dostupné ve všech šablonách."""
    return {
        'web_build': getattr(WEB_BUILD, '__call__', lambda: WEB_BUILD)() if callable(getattr(WEB_BUILD, '__call__', None)) else WEB_BUILD,
        'web_version': getattr(WEB_VERSION, '__call__', lambda: WEB_VERSION)() if callable(getattr(WEB_VERSION, '__call__', None)) else WEB_VERSION,
        'build_notes': getattr(BUILD_NOTES, '__call__', lambda: BUILD_NOTES)() if callable(getattr(BUILD_NOTES, '__call__', None)) else (BUILD_NOTES or ''),
    }


# NOVÉ: Secret key pro sessions (admin panel)
import os
_SECRET_FALLBACK = 'pdfcheck_secret_key_2025_change_in_production'
_secret_from_env = (os.environ.get('SECRET_KEY') or '').strip()
app.secret_key = _secret_from_env or _SECRET_FALLBACK
if not _secret_from_env:
    logging.getLogger(__name__).warning(
        'SECRET_KEY není nastaven v prostředí – používá se lokální vývojový fallback. '
        'Na produkci nastavte silný náhodný SECRET_KEY (odhlásí aktivní session).'
    )
# Na PythonAnywhere s HTTPS nastavte SESSION_COOKIE_SECURE=1 (nebo nechte auto-detekci níže)
_is_pa = bool(os.environ.get('PYTHONANYWHERE_SITE') or os.environ.get('PYTHONANYWHERE_DOMAIN'))
_secure_env = os.environ.get('SESSION_COOKIE_SECURE', '').strip().lower()
if _secure_env in ('1', 'true', 'yes', 'on'):
    app.config['SESSION_COOKIE_SECURE'] = True
elif _secure_env in ('0', 'false', 'no', 'off'):
    app.config['SESSION_COOKIE_SECURE'] = False
else:
    # Auto: na PythonAnywhere / produkci zapnout Secure cookies
    app.config['SESSION_COOKIE_SECURE'] = _is_pa
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = 86400  # 24 hodin

# Flask-Mail – SMTP (výchozí objednavky@dokucheck.cz; příjemce notifikací objednavky@)
# MAIL_USERNAME a MAIL_PASSWORD: na PythonAnywhere → Web → Environment variables (nebo WSGI)
app.config['MAIL_SERVER'] = os.environ.get('MAIL_SERVER', 'smtp.seznam.cz')
app.config['MAIL_PORT'] = int(os.environ.get('MAIL_PORT', '465') or 465)
app.config['MAIL_USE_SSL'] = True
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME', 'objednavky@dokucheck.cz')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD', '')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_DEFAULT_SENDER', 'DokuCheck Objednávky <objednavky@dokucheck.cz>')
try:
    from flask_mail import Mail
    mail = Mail(app)
except ImportError:
    mail = None

# =============================================================================
# HTML ŠABLONA - NOVÝ DESIGN V26 se splash screenem
# =============================================================================

HTML_TEMPLATE = '''
<!DOCTYPE html>
<html lang="cs">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>DokuCheck</title>
    <link rel="icon" type="image/svg+xml" href="/static/logo/dokucheck-icon.svg">
    <link rel="icon" type="image/x-icon" href="/static/favicon.ico" sizes="16x16 32x32 48x48">
    <script src="https://cdn.sheetjs.com/xlsx-0.20.3/package/dist/xlsx.full.min.js"></script>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { 
            font-family: 'Segoe UI', Tahoma, sans-serif; 
            min-height: 100vh; 
            background: #f3f4f6;
            color: #374151;
            font-size: 14px;
        }

        /* ===== HLAVNÍ APLIKACE ===== */
        #main-app { min-height: 100vh; display: flex; flex-direction: column; }

        /* Header */
        #header {
            background: white;
            border-bottom: 2px solid #1e5a8a;
            padding: 8px 16px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            box-shadow: 0 2px 4px rgba(0,0,0,0.05);
        }
        .header-logo { display: flex; align-items: center; gap: 12px; }
        .header-logo-text { text-align: left; }
        .header-logo-title { font-size: 1.1em; font-weight: 700; }
        .header-logo-title .pdf { color: #1e5a8a; }
        .header-logo-title .doku { color: #374151; }
        .header-logo-title .pro { color: #9ca3af; font-weight: 400; }
        .header-logo-subtitle { color: #9ca3af; font-size: 0.7em; }
        .header-actions { display: flex; align-items: center; gap: 12px; }
        .header-user-widget { display: flex; align-items: center; gap: 10px; margin-left: auto; }
        .header-btn {
            padding: 8px 16px;
            border-radius: 8px;
            font-weight: 600;
            font-size: 0.85em;
            cursor: pointer;
            border: none;
            background: transparent;
            color: #6b7280;
        }
        .header-btn:hover { color: #1e5a8a; }
        .header-btn-primary { background: #1e5a8a; color: white !important; }
        .header-btn-primary:hover { background: #174a6e; color: white !important; }
        .header-btn-logout { background: #fef2f2; color: #dc2626; border: 1px solid #fecaca; }
        .header-btn-logout:hover { background: #fee2e2; color: #b91c1c; }
        .header-logged-in-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
        .header-divider { width: 1px; height: 20px; background: #e5e7eb; }
        .header-build { font-size: 0.7em; color: #9ca3af; white-space: nowrap; }
        .header-btn-nav { background: #eff6ff !important; border: 1px solid #bfdbfe; color: #1e5a8a; }
        .header-btn-nav:hover { background: #dbeafe !important; color: #1e5a8a; text-decoration: none; border-color: #93c5fd; }

        /* License Badge */
        .license-badge {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 4px 10px;
            border-radius: 4px;
            font-size: 0.75em;
            font-weight: 600;
        }
        .license-badge.free { background: #f3f4f6; color: #6b7280; }
        .license-badge.basic { background: #dbeafe; color: #1d4ed8; }
        .license-badge.pro { background: #ede9fe; color: #7c3aed; }
        .license-badge.enterprise { background: #fef3c7; color: #b45309; }
        .license-badge-icon { font-size: 1.1em; }

        /* Feature Lock – výrazný zámeček, motivuje k upgradu */
        .feature-locked {
            position: relative;
            opacity: 0.85;
            pointer-events: none;
        }
        /* Řádek filtrů v hlavičce: zůstane klikací, aby při kliknutí vyskočila hláška o Pro licenci */
        #table-header-filters.feature-locked { pointer-events: auto; }
        #table-header-filters.feature-locked .table-header-btn {
            position: relative;
            opacity: 0.9;
        }
        #table-header-filters.feature-locked .table-header-btn::before {
            content: '🔒 ';
            font-size: 1.1em;
            margin-right: 2px;
        }
        .feature-locked::after {
            content: '🔒 Pro';
            position: absolute;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            font-size: 1.6em;
            font-weight: 700;
            color: #7c3aed;
            text-shadow: 0 0 10px rgba(255,255,255,0.6);
            white-space: nowrap;
        }
        #table-header-filters.feature-locked::after { display: none; }
        .lock-icon { font-size: 1.35em; color: #7c3aed; margin-left: 6px; font-weight: 700; }
        .upgrade-hint {
            font-size: 0.7em;
            color: #7c3aed;
            background: #ede9fe;
            padding: 2px 6px;
            border-radius: 4px;
            cursor: pointer;
        }
        .upgrade-hint:hover { background: #ddd6fe; }

        /* Layout */
        #layout { display: flex; flex: 1; overflow: hidden; }

        /* Sidebar */
        #sidebar {
            width: 280px;
            background: white;
            border-right: 1px solid #e5e7eb;
            display: flex;
            flex-direction: column;
        }
        .sidebar-content { flex: 1; overflow-y: auto; padding: 12px; }
        .sidebar-footer { padding: 12px; border-top: 1px solid #e5e7eb; }

        /* Mode switcher */
        .mode-switcher { display: flex; background: #f3f4f6; border-radius: 8px; padding: 4px; margin-bottom: 12px; }
        .mode-btn {
            flex: 1;
            padding: 10px;
            border: none;
            border-radius: 6px;
            font-size: 0.85em;
            font-weight: 500;
            cursor: pointer;
            background: transparent;
            color: #6b7280;
        }
        .mode-btn.active { background: #1e5a8a; color: white; }
        .mode-btn:not(.active):hover { background: #e5e7eb; }

        /* Drop zone */
        .drop-zone {
            border: 2px dashed #d1d5db;
            border-radius: 8px;
            padding: 24px;
            text-align: center;
            cursor: pointer;
            margin-bottom: 12px;
            background: #f9fafb;
        }
        .drop-zone:hover, .drop-zone.dragover { border-color: #1e5a8a; background: #eff6ff; }
        .drop-zone-icon { font-size: 2em; opacity: 0.5; margin-bottom: 8px; }
        .drop-zone-text { font-weight: 500; color: #374151; }
        .drop-zone-hint { font-size: 0.75em; color: #9ca3af; }

        /* Buttons */
        .btn {
            width: 100%;
            padding: 10px 16px;
            border: none;
            border-radius: 8px;
            font-size: 0.85em;
            font-weight: 500;
            cursor: pointer;
            margin-bottom: 8px;
        }
        .btn-primary { background: #1e5a8a; color: white; }
        .btn-primary:hover { background: #174a6e; }
        .btn-cyan { background: #0891b2; color: white; }
        .btn-cyan:hover { background: #0e7490; }
        .btn-green { background: #16a34a; color: white; }
        .btn-green:hover { background: #15803d; }
        .btn-orange { background: #ea580c; color: white; }
        .btn-orange:hover { background: #c2410c; }
        .btn-gray { background: #6b7280; color: white; }
        .btn-gray:hover { background: #4b5563; }

        /* Disk mode */
        .disk-mode { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px; padding: 12px; }
        .disk-path {
            padding: 8px;
            background: white;
            border: 1px solid #e5e7eb;
            border-radius: 4px;
            font-size: 0.75em;
            color: #6b7280;
            margin-bottom: 8px;
            word-break: break-all;
        }
        .disk-tip { margin-top: 12px; padding: 8px; background: #eff6ff; border-radius: 4px; font-size: 0.75em; color: #1e5a8a; }

        /* Filters */
        .filter-section { margin-top: 16px; padding-top: 12px; border-top: 1px solid #e5e7eb; }
        .filter-section.filter-section-locked .filter-title::before { content: '🔒 '; font-size: 0.9em; opacity: 0.9; }
        .filter-title { font-size: 0.7em; font-weight: 600; color: #9ca3af; text-transform: uppercase; margin-bottom: 8px; }
        .filter-buttons { display: flex; gap: 4px; }
        .filter-btn {
            flex: 1;
            padding: 4px 6px;
            border: 1px solid #e5e7eb;
            border-radius: 4px;
            background: white;
            font-size: 0.7em;
            cursor: pointer;
            color: #6b7280;
        }
        .filter-btn.active { background: #1e5a8a; color: white; border-color: #1e5a8a; }
        .filter-btn:not(.active):hover { border-color: #1e5a8a; }
        .sort-select { width: 100%; padding: 8px; border: 1px solid #e5e7eb; border-radius: 4px; font-size: 0.75em; }

        /* Legend – po segmentech (PDF/A, Podpis, Časové razítko, ISSŘ) */
        .legend-wrapper { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }
        .legend-segment { background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 6px; overflow: hidden; font-size: 0.7em; color: #6b7280; }
        .legend-segment-title { font-weight: 600; color: #374151; padding: 6px 8px; background: #f3f4f6; border-bottom: 1px solid #e5e7eb; font-size: 0.95em; }
        .legend-segment-body { padding: 6px 8px; display: flex; flex-direction: column; gap: 2px; }
        .legend-item { display: flex; align-items: center; gap: 4px; }

        /* Main content */
        #main-content { flex: 1; display: flex; flex-direction: column; overflow: hidden; padding: 12px; min-width: 0; }

        /* ===== MOBIL: sidebar jako drawer, bez šedé plochy vpravo ===== */
        @media (max-width: 991px) {
            body, #main-app { overflow-x: hidden; }
            #layout { position: relative; min-height: 0; }
            #main-content { min-height: 0; }
            #sidebar {
                position: fixed;
                left: 0;
                top: 0;
                bottom: 0;
                width: 280px;
                max-width: 85vw;
                z-index: 1001;
                transform: translateX(-100%);
                transition: transform 0.25s ease-out;
                box-shadow: 4px 0 20px rgba(0,0,0,0.15);
            }
            body.app-sidebar-open #sidebar { transform: translateX(0); }
            #app-sidebar-overlay {
                display: none;
                position: fixed;
                inset: 0;
                background: rgba(0,0,0,0.4);
                z-index: 1000;
                transition: opacity 0.2s;
            }
            body.app-sidebar-open #app-sidebar-overlay { display: block; }
            #main-content { padding-left: 12px; padding-right: 12px; }
            .app-table-wrapper { overflow-x: auto; -webkit-overflow-scrolling: touch; }
            .header-build { font-size: 0.65em; }
            #header { padding: 6px 12px; flex-wrap: wrap; gap: 6px; }
            .app-table-wrapper .table-header,
            .app-table-wrapper .results-container { min-width: 600px; }
            .header-btn-menu { display: inline-flex !important; align-items: center; justify-content: center; }
            /* Režim „Zobrazit jako desktop“ na mobilu */
            body.app-desktop-view { overflow: auto !important; }
            body.app-desktop-view #main-app { width: 1024px; min-width: 1024px; overflow-x: visible; }
            body.app-desktop-view #layout { min-height: auto; }
            body.app-desktop-view #sidebar { position: static !important; transform: none !important; width: 280px; max-width: none; box-shadow: none; z-index: auto; }
            body.app-desktop-view #app-sidebar-overlay { display: none !important; }
            body.app-desktop-view .header-btn-menu { display: none !important; }
            body.app-desktop-view .header-btn-desktop-view .label-desktop { display: inline !important; }
            body.app-desktop-view .header-btn-desktop-view .label-mobile { display: none !important; }
            .header-btn-desktop-view .label-desktop { display: none; }
            .header-btn-desktop-view .label-mobile { display: inline; }
            .header-btn-desktop-view { display: inline-flex !important; align-items: center; justify-content: center; }
        }
        @media (min-width: 992px) {
            #app-sidebar-overlay { display: none !important; }
            .header-btn-menu { display: none !important; }
            .header-btn-desktop-view { display: none !important; }
        }

        /* Summary */
        .summary-bar {
            background: white;
            border: 1px solid #e5e7eb;
            border-radius: 8px;
            padding: 8px 16px;
            margin-bottom: 8px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 8px;
        }
        .summary-total { font-weight: 600; color: #374151; }
        .summary-total span { color: #1e5a8a; }
        .summary-stats { display: flex; gap: 16px; font-size: 0.8em; }
        .stat-ok { color: #16a34a; }
        .stat-fail { color: #dc2626; }

        /* Actions */
        .actions-bar { display: flex; gap: 8px; margin-bottom: 8px; }
        .action-btn {
            padding: 6px 12px;
            background: white;
            border: 1px solid #e5e7eb;
            border-radius: 4px;
            font-size: 0.75em;
            cursor: pointer;
        }
        .action-btn:hover { background: #f9fafb; }
        .action-btn.danger { color: #dc2626; border-color: #fecaca; }
        .action-btn.danger:hover { background: #fef2f2; }

        /* Active filter */
        .active-filter {
            background: #eff6ff;
            border: 1px solid #bfdbfe;
            border-radius: 8px;
            padding: 8px 12px;
            margin-bottom: 8px;
            display: none;
            align-items: center;
            gap: 12px;
            font-size: 0.8em;
            color: #1e5a8a;
        }
        .active-filter.visible { display: flex; }
        .active-filter-clear {
            background: white;
            border: 1px solid #bfdbfe;
            border-radius: 4px;
            padding: 4px 8px;
            font-size: 0.75em;
            cursor: pointer;
            font-weight: 600;
        }
        .active-filter-clear:hover { background: #1e5a8a; color: white; }

        /* Table header */
        .table-header {
            background: #1f2937;
            color: white;
            border-radius: 8px 8px 0 0;
            display: grid;
            grid-template-columns: 3fr 1fr 1fr 2.5fr 1.5fr 1.5fr 0.8fr;
            gap: 4px;
            font-size: 0.75em;
            font-weight: 600;
        }
        .table-header-cell { padding: 10px 8px; position: relative; }
        .table-header-btn {
            background: transparent;
            border: none;
            color: white;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 4px;
            width: 100%;
            font-weight: 600;
            font-size: 1em;
        }
        .table-header-btn:hover { color: #93c5fd; }
        .table-header-btn .arrow { opacity: 0.5; font-size: 0.8em; }

        /* Filter dropdown */
        .filter-dropdown {
            position: absolute;
            top: 100%;
            left: 0;
            background: white;
            border: 1px solid #e5e7eb;
            border-radius: 8px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.15);
            z-index: 100;
            min-width: 160px;
            max-height: 250px;
            overflow-y: auto;
            display: none;
        }
        .filter-dropdown.visible { display: block; }
        .filter-dropdown-item {
            padding: 8px 12px;
            font-size: 0.85em;
            cursor: pointer;
            color: #374151;
            display: flex;
            align-items: center;
            gap: 8px;
            border: none;
            background: transparent;
            width: 100%;
            text-align: left;
        }
        .filter-dropdown-item:hover { background: #eff6ff; }
        .filter-dropdown-item.clear { border-bottom: 1px solid #e5e7eb; font-weight: 500; color: #6b7280; }
        .filter-dot { width: 8px; height: 8px; border-radius: 50%; }
        .filter-dropdown-search { padding: 8px; border-bottom: 1px solid #e5e7eb; }
        .filter-dropdown-search input {
            width: 100%;
            padding: 6px 8px;
            border: 1px solid #e5e7eb;
            border-radius: 4px;
            font-size: 0.85em;
        }

        /* Results */
        .results-container {
            flex: 1;
            background: white;
            border: 1px solid #e5e7eb;
            border-top: none;
            border-radius: 0 0 8px 8px;
            overflow-y: auto;
        }

        /* Batch */
        .batch { border-bottom: 1px solid #e5e7eb; }
        .batch:last-child { border-bottom: none; }
        .batch-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 8px 12px;
            background: #f9fafb;
            cursor: pointer;
        }
        .batch-header:hover { background: #f3f4f6; }
        .batch-header-left { display: flex; align-items: center; gap: 8px; }
        .batch-arrow { color: #9ca3af; font-size: 0.8em; transition: transform 0.2s; }
        .batch-arrow.collapsed { transform: rotate(-90deg); }
        .batch-name { font-weight: 500; color: #374151; }
        .batch-time { font-size: 0.75em; color: #9ca3af; }
        .batch-folder { font-size: 0.7em; color: #6b7280; margin-left: 8px; padding: 2px 6px; background: #f3f4f6; border-radius: 4px; }
        .batch-header-right { display: flex; align-items: center; gap: 12px; font-size: 0.75em; }
        .batch-stat { color: #16a34a; }
        .batch-count { color: #9ca3af; }
        .batch-btn {
            padding: 4px 8px;
            background: white;
            border: 1px solid #e5e7eb;
            border-radius: 4px;
            font-size: 0.8em;
            cursor: pointer;
        }
        .batch-btn:hover { background: #f9fafb; }
        .batch-btn.delete:hover { background: #fef2f2; border-color: #fecaca; color: #dc2626; }
        .batch-content { display: none; padding-left: 6px; }
        .batch-content.visible { display: block; }

        /* Folder */
        .folder { border-left: 1px dashed #e5e7eb; margin-left: 3px; }
        .folder-header { display: flex; align-items: center; gap: 6px; padding: 4px 8px; cursor: pointer; }
        .folder-header:hover { background: #f9fafb; }
        .folder-arrow { color: #9ca3af; font-size: 0.7em; transition: transform 0.2s; flex-shrink: 0; }
        .folder-arrow.collapsed { transform: rotate(-90deg); }
        .folder-icon { color: #fbbf24; flex-shrink: 0; }
        .folder-name { font-weight: 500; color: #374151; font-size: 0.8em; min-width: 0; }
        .folder-stats { font-size: 0.7em; color: #9ca3af; flex-shrink: 0; }
        .folder-content { display: none; margin-left: 3px; border-left: 1px dashed #e5e7eb; padding-left: 3px; }
        .folder-content.visible { display: block; }
        .folder-flat { padding: 0; }

        /* File row */
        .file-row-wrapper { border-bottom: 1px solid #f3f4f6; }
        .file-row-wrapper:last-child { border-bottom: none; }
        .file-row {
            display: grid;
            grid-template-columns: 3fr 1fr 1fr 2.5fr 1.5fr 1.5fr 0.8fr;
            gap: 4px;
            padding: 8px;
            align-items: center;
        }
        .file-row:hover { background: #eff6ff; }
        .file-row.has-sigs { cursor: pointer; }
        .file-row.has-sigs:hover { background: #dbeafe; }
        .file-name { font-weight: 500; color: #374151; font-size: 0.8em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .file-cell { text-align: center; font-size: 0.75em; }
        .file-signer { color: #6b7280; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .file-signer.sig-expandable { color: #1e5a8a; font-weight: 600; cursor: pointer; }
        .file-ckait { font-family: monospace; color: #1e5a8a; }

        /* Rozbalovací podpisy */
        .signatures-detail {
            display: none;
            background: #f8fafc;
            border-top: 1px solid #e5e7eb;
            padding: 8px 8px 8px 32px;
        }
        .signatures-detail.visible { display: block; }
        .signature-row {
            display: grid;
            grid-template-columns: 40px 2fr 1.2fr 90px 80px 1fr;
            gap: 8px;
            padding: 6px 8px;
            background: white;
            border-radius: 4px;
            margin-bottom: 4px;
            font-size: 0.75em;
            align-items: center;
            border: 1px solid #e5e7eb;
        }
        .signature-row:last-child { margin-bottom: 0; }
        .sig-index { color: #9ca3af; font-weight: 600; }
        .sig-name { color: #374151; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .sig-ckait { font-family: monospace; color: #1e5a8a; text-align: center; }
        .sig-tsa { text-align: center; }
        .tsa-issuer-text { font-size: 0.7em; color: #6b7280; margin-top: 2px; word-break: break-word; }
        .sig-date { color: #6b7280; font-size: 0.9em; }
        .file-warning {
            background: #fff7ed;
            border-top: 1px solid #fed7aa;
            color: #c2410c;
            font-size: 0.75em;
            padding: 6px 12px 6px 32px;
        }

        /* Badges */
        .badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.75em; font-weight: 600; }
        .badge-green { background: #dcfce7; color: #16a34a; }
        .badge-yellow { background: #fef9c3; color: #ca8a04; }
        .badge-orange { background: #ffedd5; color: #ea580c; }
        .badge-red { background: #fee2e2; color: #dc2626; }
        .badge-gray { background: #f3f4f6; color: #9ca3af; }

        /* Footer */
        #footer {
            background: #1f2937;
            border-top: 1px solid #374151;
            padding: 10px 16px;
            text-align: center;
            font-size: 0.7em;
            color: #9ca3af;
        }
        #footer strong { color: #d1d5db; }
        #footer a { color: #9ca3af; }
        #footer a:hover { color: #e5e7eb; }
        #footer .footer-provozovatel { font-size: 0.85em; color: #6b7280; margin-top: 6px; }

        /* Modal */
        .modal-overlay {
            position: fixed;
            top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(0,0,0,0.5);
            display: none;
            align-items: center;
            justify-content: center;
            z-index: 1000;
            padding: 20px;
        }
        .modal-overlay.visible { display: flex; }
        .modal {
            background: white;
            border-radius: 12px;
            box-shadow: 0 10px 40px rgba(0,0,0,0.2);
            max-width: 500px;
            width: 100%;
            max-height: 80vh;
            overflow: hidden;
        }
        .modal-header {
            background: linear-gradient(135deg, #1e5a8a, #2d7ab8);
            color: white;
            padding: 16px 20px;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .modal-header h3 { font-weight: 600; }
        .modal-close { background: transparent; border: none; color: rgba(255,255,255,0.8); font-size: 1.5em; cursor: pointer; }
        .modal-close:hover { color: white; }
        .modal-tabs { display: flex; border-bottom: 1px solid #e5e7eb; background: #f9fafb; }
        .modal-tab {
            flex: 1;
            padding: 12px;
            border: none;
            background: transparent;
            font-size: 0.85em;
            font-weight: 500;
            color: #6b7280;
            cursor: pointer;
        }
        .modal-tab.active { background: white; color: #1e5a8a; border-bottom: 2px solid #1e5a8a; }
        .modal-tab:hover:not(.active) { background: #f3f4f6; }
        .modal-content { padding: 20px; overflow-y: auto; max-height: 50vh; font-size: 0.9em; line-height: 1.6; }
        .modal-content h4 { font-size: 1.1em; margin-bottom: 12px; color: #1f2937; }
        .modal-content ul { margin-left: 16px; margin-bottom: 12px; }
        .modal-content li { margin-bottom: 4px; }
        .modal-content .info-box { padding: 12px; border-radius: 8px; margin: 12px 0; }
        .modal-content .info-box.green { background: #dcfce7; border: 1px solid #bbf7d0; color: #166534; }
        .modal-content .info-box.blue { background: #dbeafe; border: 1px solid #bfdbfe; color: #1e40af; }
        .modal-content .info-box.yellow { background: #fef9c3; border: 1px solid #fef08a; color: #854d0e; }
        .modal-footer { padding: 12px 20px; background: #fffbeb; border-top: 1px solid #fef08a; font-size: 0.75em; color: #92400e; }

        /* Help modal – širší, čitelnější */
        #help-modal .modal { max-width: 800px; width: 100%; }
        #help-modal .modal-content { padding: 28px 36px 32px; max-height: 70vh; line-height: 1.75; }
        #help-modal .modal-content h4 { font-size: 1.05em; color: #1e5a8a; margin: 28px 0 10px; padding-bottom: 6px; border-bottom: 1px solid #e5e7eb; font-weight: 600; }
        #help-modal .modal-content h4:first-child { margin-top: 0; }
        #help-modal .modal-content p { margin-bottom: 14px; color: #4b5563; }
        #help-modal .modal-content ul { margin: 8px 0 14px 20px; }
        #help-modal .modal-content li { margin-bottom: 6px; }
        #help-modal .modal-content .help-pro { background: #ede9fe; color: #5b21b6; padding: 2px 8px; border-radius: 4px; font-size: 0.85em; font-weight: 600; }
        #help-modal .modal-content .help-legal { margin-top: 24px; padding: 16px; background: #fef3c7; border: 1px solid #fcd34d; border-radius: 8px; font-size: 0.9em; color: #92400e; }

        .hidden { display: none !important; }

        /* Preview file list */
        .preview-file-item {
            display: flex;
            justify-content: space-between;
            padding: 8px 12px;
            border-bottom: 1px solid #f3f4f6;
            font-size: 0.85em;
        }
        .preview-file-item:hover { background: #f9fafb; }
        .preview-file-name {
            color: #374151;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            flex: 1;
            margin-right: 12px;
        }
        .preview-file-size { color: #9ca3af; white-space: nowrap; }
        .preview-more {
            padding: 12px;
            text-align: center;
            color: #6b7280;
            font-style: italic;
            background: #f9fafb;
        }
    </style>
</head>
<body>
    <script>
    (function(){
        try {
            if (localStorage.getItem('dokucheck-app-desktop-view') === '1') { document.body.classList.add('app-desktop-view'); }
        } catch (e) {}
    })();
    </script>
    <!-- Diagnostika: zobrazí chybu JS přímo na stránce (nemusíte otevírat F12) -->
    <div id="js-error-box" style="display:none;position:fixed;top:0;left:0;right:0;z-index:99999;background:#dc2626;color:white;padding:14px 20px;font-family:Consolas,monospace;font-size:13px;line-height:1.4;box-shadow:0 4px 12px rgba(0,0,0,0.3);max-height:50vh;overflow:auto;">
        <strong>Chyba na stránce:</strong><br>
        <span id="js-error-text"></span>
        <div style="margin-top:10px;font-size:11px;opacity:0.9;">Pošlete tento text vývojáři. Konzole: F12 → záložka Console.</div>
        <button onclick="document.getElementById('js-error-box').style.display='none'" style="margin-top:10px;padding:6px 12px;background:rgba(255,255,255,0.2);border:1px solid white;color:white;cursor:pointer;border-radius:4px;">Skrýt</button>
    </div>
    <script>
    window.onerror = function(msg, url, line, col, err) {
        var box = document.getElementById('js-error-box');
        var text = document.getElementById('js-error-text');
        if (box && text) {
            text.textContent = msg + (url ? ' | ' + url + ':' + line : '');
            box.style.display = 'block';
        }
        return false;
    };
    window.addEventListener('unhandledrejection', function(e) {
        var box = document.getElementById('js-error-box');
        var text = document.getElementById('js-error-text');
        if (box && text) {
            text.textContent = 'Promise: ' + (e.reason && e.reason.message ? e.reason.message : String(e.reason));
            box.style.display = 'block';
        }
    });
    </script>
    <!-- ===== HLAVNÍ APLIKACE ===== -->
    <div id="main-app">
        <div id="app-sidebar-overlay" aria-hidden="true" onclick="document.body.classList.remove('app-sidebar-open')"></div>
        <header id="header">
            <button type="button" class="header-btn header-btn-menu" id="app-menu-toggle" onclick="document.body.classList.toggle('app-sidebar-open'); document.getElementById('app-sidebar-overlay').setAttribute('aria-hidden', document.body.classList.contains('app-sidebar-open') ? 'false' : 'true');" aria-label="Otevřít menu" style="display:none;padding:8px 12px;min-width:44px;min-height:44px;">
                <span aria-hidden="true">☰</span>
            </button>
            <button type="button" class="header-btn header-btn-desktop-view" id="app-desktop-view-btn" onclick="var b=document.body;var on=b.classList.toggle('app-desktop-view');try{localStorage.setItem('dokucheck-app-desktop-view',on?'1':'');}catch(e){}document.querySelectorAll('.header-btn-desktop-view .label-desktop, .header-btn-desktop-view .label-mobile').forEach(function(s){s.style.display=s.classList.contains('label-desktop')?(on?'inline':'none'):(on?'none':'inline');});" aria-label="Zobrazit jako desktop" style="display:none;padding:8px 10px;min-height:44px;font-size:0.75em;white-space:nowrap;">
                <span class="label-mobile">Desktop</span>
                <span class="label-desktop" style="display:none;">Mobil</span>
            </button>
            <div class="header-logo">
                <img src="/static/logo/dokucheck-icon.svg" alt="" style="height:32px;width:32px;">
                <div class="header-logo-text">
                    <div class="header-logo-title" style="font-family:'Inter',sans-serif;font-weight:900;letter-spacing:-0.06em;">
                        <span style="color:#020617;">Doku</span><span style="color:#16A34A;">Check</span>
                    </div>
                    <div class="header-logo-subtitle">Kontrola projektové dokumentace</div>
                </div>
            </div>
            <div class="header-actions">
                <a href="/" class="header-btn header-btn-nav" style="text-decoration:none;">Zpět na web</a>
                <div class="header-divider"></div>
                <button class="header-btn" onclick="showHelpModal()">❓ Nápověda</button>
                <div class="header-divider"></div>
                <button class="header-btn" onclick="showInfoModal()">📘 Info</button>
                <span class="header-build">Web: {{ web_version|default('n/a') }} (Build {{ web_build|default('n/a') }}) | Agent: {{ agent_version|default('n/a') }} (Build {{ agent_build|default('n/a') }})</span>
                <div class="header-user-widget">
                    <button type="button" id="header-login-btn" class="header-btn header-btn-primary" onclick="showLoginModal()">👤 PŘIHLÁSIT SE</button>
                    <span id="logged-in-area" style="display:none;align-items:center;gap:10px;" class="header-logged-in-row">
                        <span id="license-badge" class="license-badge free">
                            <span class="license-badge-icon">🆓</span>
                            <span id="license-tier-name">Free</span>
                        </span>
                        <span id="logged-in-display" style="font-weight:700;color:#374151;"></span>
                        <span id="daily-quota-display" style="font-size:0.75em;color:#6b7280;display:none;"></span>
                        <button type="button" class="header-btn header-btn-logout" onclick="doLogout()">Odhlásit</button>
                    </span>
                </div>
            </div>
        </header>

        <div id="layout">
            <div id="sidebar">
                <div class="sidebar-content">
                    <div class="mode-switcher">
                        <button class="mode-btn active" id="mode-agent" onclick="setMode('agent')">🌐 Z Agenta</button>
                        <button class="mode-btn" id="mode-local" onclick="setMode('local')">☁️ Cloudová kontrola</button>
                    </div>
                    <div style="font-size:0.75em;color:#6b7280;margin-bottom:10px;padding:8px;background:#f0fdf4;border-radius:6px;border:1px solid #bbf7d0;">🔒 Systém načítá pouze metadata, PDF dokumenty zůstávají na vašem lokálním disku.</div>
                    <div style="font-size:0.7em;color:#6b7280;margin-bottom:10px;padding:0 4px;"><strong>Z Agenta</strong> = soubory zůstaly na disku, na server šla jen metadata. <strong>Serverová / Cloudová kontrola</strong> = nahrání PDF zde – celé soubory jdou na server (cloud).</div>

                    <!-- AGENT MODE - načítání dat z API -->
                    <div id="agent-mode">
                        <div id="agent-login-required-msg" style="display:none;padding:14px;background:#fef3c7;border:1px solid #f59e0b;border-radius:8px;font-size:0.9em;color:#92400e;margin-bottom:12px;">
                            Pro zobrazení historie z Agenta se přihlaste v horní liště.
                        </div>
                        <div id="agent-mode-content">
                            <div style="text-align:center;padding:16px;background:#eff6ff;border-radius:8px;margin-bottom:12px;">
                                <div style="font-size:2em;margin-bottom:8px;">🌐</div>
                                <div style="font-weight:600;color:#1e5a8a;">Z Agenta – výsledky z Desktop aplikace</div>
                                <div style="font-size:0.8em;color:#6b7280;margin-top:4px;">Soubory zůstaly na disku, na server šla jen metadata (výsledky kontroly)</div>
                            </div>
                            <button class="btn btn-primary" id="btn-load-agent-results" onclick="loadAgentResults()">🔄 Načíst výsledky</button>
                            <div id="agent-stats" style="margin-top:16px;padding:12px;background:#f9fafb;border-radius:8px;display:none;">
                                <div style="font-size:0.75em;color:#6b7280;margin-bottom:8px;">STATISTIKY</div>
                                <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
                                    <div style="text-align:center;padding:8px;background:white;border-radius:4px;">
                                        <div style="font-size:1.5em;font-weight:700;color:#1e5a8a;" id="agent-total">0</div>
                                        <div style="font-size:0.7em;color:#6b7280;">Celkem</div>
                                    </div>
                                    <div style="text-align:center;padding:8px;background:white;border-radius:4px;">
                                        <div style="font-size:1.5em;font-weight:700;color:#16a34a;" id="agent-pdfa-ok">0</div>
                                        <div style="font-size:0.7em;color:#6b7280;">PDF/A-3</div>
                                    </div>
                                </div>
                            </div>
                            <div id="device-filter-wrap" style="display:none;margin-top:12px;padding:10px;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;">
                                <label for="device-filter-select" style="display:block;font-size:0.75em;color:#166534;font-weight:600;margin-bottom:6px;">Filtrovat podle zařízení</label>
                                <select id="device-filter-select" onchange="onDeviceFilterChange()" style="width:100%;padding:8px;border:1px solid #86efac;border-radius:6px;font-size:0.85em;background:white;color:#374151;">
                                    <option value="">Všechna zařízení</option>
                                </select>
                                <div style="font-size:0.7em;color:#6b7280;margin-top:6px;">Názvy zařízení můžete upravit v <a href="/portal#zarizeni" style="color:#1e5a8a;">Portálu – Můj účet</a>.</div>
                            </div>
                            <div class="disk-tip" style="margin-top:12px;">
                                💡 <strong>Z Agenta:</strong> Soubory zůstávají na disku, na server odcházejí jen metadata (výsledky kontroly).
                            </div>
                        </div>
                    </div>

                    <!-- UPLOAD MODE - Serverová / Cloudová kontrola = celé soubory jdou na server -->
                    <div id="upload-mode" class="hidden">
                        <div style="font-size:0.75em;color:#6b7280;margin-bottom:8px;padding:6px 8px;background:#fef3c7;border-radius:6px;">Celé PDF soubory se odesílají na server (cloud). Pro kontrolu bez odeslání souborů použijte Desktop aplikaci (Z Agenta – na server jdou jen metadata).</div>
                        <div id="free-quota-banner" style="display:none;margin-bottom:12px;padding:10px 14px;border-radius:8px;background:#eff6ff;border:1px solid #bfdbfe;color:#1e40af;font-size:0.9em;"></div>
                        <div id="free-paywall" style="display:none;margin-bottom:12px;padding:14px 16px;border-radius:8px;background:#fef3c7;border:1px solid #fcd34d;color:#92400e;">
                            <div id="free-paywall-title" style="font-weight:700;margin-bottom:8px;"></div>
                            <div id="free-paywall-body" style="margin-bottom:12px;line-height:1.45;"></div>
                            <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
                                <a id="free-paywall-cta" href="/checkout?tarif=basic" class="btn btn-primary btn-sm" style="text-decoration:none;">Získat licenci</a>
                                <span id="free-paywall-reset" style="font-size:0.85em;color:#78716c;"></span>
                            </div>
                        </div>
                        <div class="drop-zone" id="drop-zone">
                            <div class="drop-zone-icon">📂</div>
                            <div class="drop-zone-text">Přetáhněte PDF soubory</div>
                            <div class="drop-zone-hint">nebo složky sem</div>
                        </div>
                        <button class="btn btn-primary" onclick="selectFiles()">📄 Vybrat soubory</button>
                        <button class="btn btn-cyan" onclick="selectFolder()">📁 Vybrat složku</button>
                        <input type="file" id="file-input" multiple accept=".pdf" style="display:none">
                        <input type="file" id="folder-input" webkitdirectory style="display:none">
                    </div>

                    <div id="disk-mode" class="hidden">
                        <div class="disk-mode">
                            <div class="disk-path" id="disk-path">Vyberte složku pro skenování</div>
                            <button class="btn btn-cyan" onclick="selectDiskFolder()">📁 Vybrat složku na disku</button>
                            <div id="disk-scan-section" class="hidden">
                                <div style="font-size:0.75em;color:#6b7280;margin:8px 0;" id="disk-count"></div>
                                <button class="btn btn-green" onclick="scanDiskFolder()">🔍 Skenovat složku</button>
                            </div>
                            <div class="disk-tip">💡 <strong>Tip:</strong> Disk mód čte soubory přímo bez uploadu.</div>
                        </div>
                    </div>

                    <div class="filter-section">
                        <div class="filter-title">Filtr PDF/A-3</div>
                        <div class="filter-buttons" id="filter-pdfa">
                            <button class="filter-btn active" data-value="all">Vše</button>
                            <button class="filter-btn" data-value="ok">✓ A-3</button>
                            <button class="filter-btn" data-value="fail">✗ A-3</button>
                        </div>
                    </div>

                    <div class="filter-section" style="margin-top:10px;padding-top:0;border-top:none;">
                        <div class="filter-title">Filtr Podpis</div>
                        <div class="filter-buttons" id="filter-sig">
                            <button class="filter-btn active" data-value="all">Vše</button>
                            <button class="filter-btn" data-value="ok">✓ Podpis</button>
                            <button class="filter-btn" data-value="fail">✗ Podpis</button>
                        </div>
                    </div>

                    <div class="filter-section" style="margin-top:10px;padding-top:0;border-top:none;">
                        <div class="filter-title">Filtr Razítko (VČR)</div>
                        <div class="filter-buttons" id="filter-tsa">
                            <button class="filter-btn active" data-value="all">Vše</button>
                            <button class="filter-btn" data-value="tsa">✓ VČR</button>
                            <button class="filter-btn" data-value="local">LOK</button>
                            <button class="filter-btn" data-value="none">Bez razítka</button>
                        </div>
                    </div>

                    <div class="filter-section" style="margin-top:10px;padding-top:0;border-top:none;">
                        <div class="filter-title">Řazení</div>
                        <select class="sort-select" id="sort-select" onchange="renderResults()">
                            <option value="name-asc">Podle názvu (A-Z)</option>
                            <option value="name-desc">Podle názvu (Z-A)</option>
                            <option value="path-asc">Podle cesty (A-Z)</option>
                            <option value="pdfa-desc">PDF/A-3 (ANO první)</option>
                            <option value="pdfa-asc">PDF/A-3 (NE první)</option>
                            <option value="sig-desc">Podpis (ANO první)</option>
                            <option value="sig-asc">Podpis (NE první)</option>
                        </select>
                    </div>

                    <div class="legend-wrapper">
                        <div class="legend-segment">
                            <div class="legend-segment-title">PDF/A</div>
                            <div class="legend-segment-body">
                                <div class="legend-item"><span class="badge badge-green">A-3</span> Vyhovuje</div>
                                <div class="legend-item"><span class="badge badge-red">A-2 / A-1 / NE</span> Nevyhovuje</div>
                            </div>
                        </div>
                        <div class="legend-segment">
                            <div class="legend-segment-title">Podpis</div>
                            <div class="legend-segment-body">
                                <div class="legend-item"><span class="badge badge-green">OK</span> Platný podpis + autorizace</div>
                                <div class="legend-item"><span class="badge badge-red">PARTIAL/FAIL</span> Chybí nebo neplatný</div>
                            </div>
                        </div>
                        <div class="legend-segment">
                            <div class="legend-segment-title">Časové razítko (autorita)</div>
                            <div class="legend-segment-body">
                                <div class="legend-item"><span class="badge badge-green">TSA</span> Kvalifikované + rozpoznání autority (PostSignum, I.CA, eIdentity)</div>
                                <div class="legend-item"><span class="badge badge-red">LOK</span> Z hodin PC</div>
                                <div class="legend-item"><span class="badge badge-red">NONE</span> Žádné</div>
                            </div>
                        </div>
                        <div class="legend-segment">
                            <div class="legend-segment-title">ISSŘ (podací razítko)</div>
                            <div class="legend-segment-body">
                                <div class="legend-item"><span class="badge badge-green">✅ OK</span> Úřad může vložit podací razítko</div>
                                <div class="legend-item"><span class="badge badge-red">🔒 Zamčeno</span> Level 1 – úřad nemůže vložit</div>
                            </div>
                        </div>
                    </div>
                </div>

                <div class="sidebar-footer">
                    <button class="btn btn-green" id="btn-export-excel" onclick="exportExcel()" title="Export výsledků do Excelu">
                        📑 Export do Excelu
                    </button>
                    <button class="btn btn-gray" onclick="clearAll()">🗑️ Vymazat vše</button>
                </div>
            </div>

            <div id="main-content">
                <div class="summary-bar">
                    <span class="summary-total">Celkem: <span id="total-count">0</span> souborů</span>
                    <div class="summary-stats">
                        <span class="stat-ok">PDF/A-3: <span id="pdfa-ok">0</span> ✓</span>
                        <span class="stat-fail">PDF/A-3: <span id="pdfa-fail">0</span> ✗</span>
                        <span class="stat-ok">Podpis: <span id="sig-ok">0</span> ✓</span>
                    </div>
                </div>

                <div class="actions-bar">
                    <button class="action-btn" onclick="expandAll()">▼ Rozbalit vše</button>
                    <button class="action-btn" onclick="collapseAll()">▲ Sbalit vše</button>
                    <span style="color:#9ca3af;margin:0 4px;">|</span>
                    <button class="action-btn" onclick="expandLevel(1)" title="Rozbalit 1. úroveň">L1</button>
                    <button class="action-btn" onclick="expandLevel(2)" title="Rozbalit do 2. úrovně">L2</button>
                    <button class="action-btn" onclick="expandLevel(3)" title="Rozbalit do 3. úrovně">L3</button>
                    <button class="action-btn danger" onclick="deleteAllBatches()">Smazat vše ze serveru</button>
                </div>

                <div class="active-filter" id="active-filter">
                    <span>🔍 Filtr: <strong id="filter-column"></strong> = <span id="filter-value"></span></span>
                    <button class="active-filter-clear" onclick="clearHeaderFilter()">✕ Zrušit</button>
                </div>

                <div id="only-your-checks-label" style="display:none;padding:6px 12px;background:#eff6ff;border-radius:6px;font-size:0.85em;color:#1e5a8a;margin-bottom:8px;">✓ Zobrazeny pouze vaše kontroly a historie (pod vaším přihlašovacím jménem)</div>

                <div class="app-table-wrapper">
                <div class="table-header" id="table-header-filters">
                    <div class="table-header-cell">Název souboru</div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('pdfa',event)">PDF/A <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-pdfa">
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('pdfa','A3')"><span class="filter-dot" style="background:#22c55e"></span>PDF/A-3 (správně)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('pdfa','A2')"><span class="filter-dot" style="background:#ef4444"></span>PDF/A-2</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('pdfa','A1')"><span class="filter-dot" style="background:#ef4444"></span>PDF/A-1</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('pdfa','NONE')"><span class="filter-dot" style="background:#ef4444"></span>Není PDF/A</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('pdfa','__EXCEPT_GREEN__')">Vše kromě zeleného</button>
                        </div>
                    </div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('sig',event)">Podpis <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-sig">
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('sig','OK')"><span class="filter-dot" style="background:#22c55e"></span>Autorizovaná osoba</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('sig','PARTIAL')"><span class="filter-dot" style="background:#ef4444"></span>Podpis (ne autor.)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('sig','FAIL')"><span class="filter-dot" style="background:#ef4444"></span>Žádný podpis</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('sig','__EXCEPT_GREEN__')">Vše kromě zeleného</button>
                        </div>
                    </div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('signer',event)">Jméno (CN) <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-signer">
                            <div class="filter-dropdown-search"><input type="text" placeholder="Hledat jméno..." id="search-signer" oninput="filterSignerList()"></div>
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <div id="signer-list"></div>
                        </div>
                    </div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('ckait',event)">Autorizace <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-ckait">
                            <div class="filter-dropdown-search"><input type="text" placeholder="Hledat číslo..." id="search-ckait" oninput="filterCkaitList()"></div>
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <div id="ckait-list"></div>
                        </div>
                    </div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('tsa',event)">Čas. razítko <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-tsa" style="right:0;left:auto;">
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('tsa','TSA')"><span class="filter-dot" style="background:#22c55e"></span>VČR (vlož. čas. razítko)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('tsa','LOCAL')"><span class="filter-dot" style="background:#ef4444"></span>LOK (z hodin PC)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('tsa','NONE')"><span class="filter-dot" style="background:#ef4444"></span>Bez razítka</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('tsa','__EXCEPT_GREEN__')">Vše kromě zeleného</button>
                        </div>
                    </div>
                    <div class="table-header-cell">
                        <button class="table-header-btn" onclick="toggleDropdown('issr',event)" title="ISSŘ: dokument nesmí být zamčen DocMDP Level 1 (podací razítko)">ISSŘ <span class="arrow">▼</span></button>
                        <div class="filter-dropdown" id="dropdown-issr" style="right:0;left:auto;">
                            <button class="filter-dropdown-item clear" onclick="setHeaderFilter(null,null)">✕ Zobrazit vše</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('issr','OK')"><span class="filter-dot" style="background:#22c55e"></span>Kompatibilní (OK)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('issr','LOCKED')"><span class="filter-dot" style="background:#ef4444"></span>Zamčeno (Level 1)</button>
                            <button class="filter-dropdown-item" onclick="setHeaderFilter('issr','__EXCEPT_GREEN__')">Vše kromě zeleného</button>
                        </div>
                    </div>
                </div>

                <div class="results-container" id="results-container">
                    <div style="padding:40px;text-align:center;color:#9ca3af;">
                        <div style="font-size:3em;margin-bottom:16px;">📂</div>
                        <div>Nahrajte PDF soubory pro kontrolu</div>
                    </div>
                </div>
                </div>
            </div>
        </div>

        <footer id="footer">
            <strong>⚠️</strong> <span class="footer-disclaimer">{{ footer_disclaimer }}</span>
            <span style="margin:0 8px;">|</span>
            <a href="/vop">VOP</a>
            <span style="margin:0 6px;">·</span>
            <a href="/gdpr">GDPR</a>
            <span style="margin:0 6px;">·</span>
            <a href="/#kontakt">Kontakt</a>
            <span style="margin:0 8px;">|</span>
            Build {{ web_build }} | © {{ provider_name }}
            <div class="footer-provozovatel">Provozovatel: {{ provider_name }}, {{ provider_address }}, IČO: {{ provider_ico }}</div>
        </footer>
    </div>

    <!-- ===== INFO MODAL ===== -->
    <div class="modal-overlay" id="info-modal">
        <div class="modal">
            <div class="modal-header">
                <h3>📘 Informace o aplikaci</h3>
                <button class="modal-close" onclick="hideInfoModal()">×</button>
            </div>
            <div class="modal-content">
                <div id="info-card-content" class="info-card-body" style="line-height:1.6;">Načítám…</div>
            </div>
            <div class="modal-footer">
                <strong>⚖️ Právní upozornění:</strong> {{ app_legal_notice }}
            </div>
        </div>
    </div>

    <!-- ===== UPLOAD PREVIEW MODAL ===== -->
    <div class="modal-overlay" id="upload-preview-modal">
        <div class="modal" style="max-width:600px;">
            <div class="modal-header">
                <h3>📋 Náhled souborů k analýze</h3>
                <button class="modal-close" onclick="hideUploadPreview()">×</button>
            </div>
            <div class="modal-content" style="padding:0;">
                <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:1px;background:#e5e7eb;">
                    <div style="background:white;padding:16px;text-align:center;">
                        <div style="font-size:2em;color:#1e5a8a;">📄</div>
                        <div style="font-size:1.5em;font-weight:bold;color:#1e5a8a;" id="preview-file-count">0</div>
                        <div style="font-size:0.8em;color:#6b7280;">PDF souborů</div>
                    </div>
                    <div style="background:white;padding:16px;text-align:center;">
                        <div style="font-size:2em;color:#0891b2;">📁</div>
                        <div style="font-size:1.5em;font-weight:bold;color:#0891b2;" id="preview-folder-count">0</div>
                        <div style="font-size:0.8em;color:#6b7280;">složek</div>
                    </div>
                    <div style="background:white;padding:16px;text-align:center;">
                        <div style="font-size:2em;color:#16a34a;">💾</div>
                        <div style="font-size:1.5em;font-weight:bold;color:#16a34a;" id="preview-total-size">0 MB</div>
                        <div style="font-size:0.8em;color:#6b7280;">celkem</div>
                    </div>
                </div>
                <div style="padding:16px;max-height:300px;overflow-y:auto;" id="preview-file-list">
                </div>
            </div>
            <div style="padding:16px;border-top:1px solid #e5e7eb;display:flex;gap:12px;justify-content:flex-end;">
                <button onclick="hideUploadPreview()" style="padding:10px 20px;background:#f3f4f6;border:1px solid #d1d5db;border-radius:8px;cursor:pointer;">Zrušit</button>
                <button onclick="confirmUpload()" style="padding:10px 24px;background:linear-gradient(135deg,#22c55e,#16a34a);color:white;border:none;border-radius:8px;font-weight:600;cursor:pointer;">✓ Spustit analýzu</button>
            </div>
        </div>
    </div>

    <!-- ===== UPLOAD PROGRESS MODAL ===== -->
    <div class="modal-overlay" id="upload-progress-modal">
        <div class="modal" style="max-width:500px;">
            <div class="modal-header" style="background:linear-gradient(135deg,#0891b2,#0e7490);">
                <h3>⏳ Analyzuji soubory...</h3>
            </div>
            <div class="modal-content" style="text-align:center;padding:32px;">
                <div style="margin-bottom:24px;">
                    <div style="height:24px;background:#e5e7eb;border-radius:12px;overflow:hidden;">
                        <div id="upload-progress-bar" style="height:100%;background:linear-gradient(90deg,#1e5a8a,#2d7ab8);border-radius:12px;transition:width 0.3s;width:0%;"></div>
                    </div>
                    <div style="margin-top:12px;font-size:1.2em;font-weight:600;color:#1e5a8a;" id="upload-progress-text">0 / 0 (0%)</div>
                </div>
                <div style="font-size:0.9em;color:#6b7280;">
                    <span>Aktuálně: </span>
                    <span id="upload-progress-file" style="font-weight:500;color:#374151;">—</span>
                </div>
            </div>
        </div>
    </div>

    <!-- ===== DISK SCAN PROGRESS MODAL ===== -->
    <div class="modal-overlay" id="disk-progress-modal">
        <div class="modal" style="max-width:500px;">
            <div class="modal-header" style="background:linear-gradient(135deg,#7c3aed,#6d28d9);">
                <h3>🔍 Skenování složky...</h3>
            </div>
            <div class="modal-content" style="text-align:center;padding:32px;">
                <div style="margin-bottom:24px;">
                    <div style="height:24px;background:#e5e7eb;border-radius:12px;overflow:hidden;">
                        <div id="disk-progress-bar" style="height:100%;background:linear-gradient(90deg,#7c3aed,#8b5cf6);border-radius:12px;transition:width 0.3s;width:0%;"></div>
                    </div>
                    <div style="margin-top:12px;font-size:1.2em;font-weight:600;color:#7c3aed;" id="disk-progress-text">0 / 0 (0%)</div>
                </div>
                <div style="font-size:0.9em;color:#6b7280;">
                    <span>Aktuálně: </span>
                    <span id="disk-progress-file" style="font-weight:500;color:#374151;">—</span>
                </div>
            </div>
        </div>
    </div>

    <!-- ===== HELP MODAL ===== -->
    <div class="modal-overlay" id="help-modal">
        <div class="modal">
            <div class="modal-header" style="background:linear-gradient(135deg,#059669,#047857);">
                <h3>❓ Návod na používání</h3>
                <button class="modal-close" onclick="hideHelpModal()">×</button>
            </div>
            <div class="modal-content">
                <div id="help-card-content" class="help-card-body" style="line-height:1.6;">Načítám…</div>
                <div id="help-tsa-authorities" style="margin-top:24px;padding-top:16px;border-top:1px solid #e5e7eb;"><p style="margin:0;font-size:0.95em;color:#374151;">DokuCheck rozpoznává a validuje kvalifikovaná časová razítka autorit PostSignum, I.CA a eIdentity.</p></div>
            </div>
        </div>
    </div>

    <!-- ===== LOGIN MODAL (přihlášení z hlavičky) ===== -->
    <div class="modal-overlay" id="login-modal">
        <div class="modal" style="max-width:420px;">
            <div class="modal-header" style="background:linear-gradient(135deg,#1e5a8a,#174a6e);">
                <h3>👤 Přihlášení</h3>
                <button class="modal-close" onclick="hideLoginModal()">×</button>
            </div>
            <div class="modal-content" style="padding:20px;">
                <div style="margin-bottom:12px;">
                    <label style="display:block;font-size:0.85em;font-weight:600;color:#374151;margin-bottom:4px;">E-mail</label>
                    <input type="text" id="login-email" placeholder="E-mail" style="width:100%;padding:10px 12px;border:1px solid #e5e7eb;border-radius:8px;font-size:0.95em;box-sizing:border-box;" onkeydown="if(event.key==='Enter'){ event.preventDefault(); doLogin(); }">
                </div>
                <div style="margin-bottom:16px;">
                    <label style="display:block;font-size:0.85em;font-weight:600;color:#374151;margin-bottom:4px;">Heslo</label>
                    <input type="password" id="login-password" placeholder="Heslo" style="width:100%;padding:10px 12px;border:1px solid #e5e7eb;border-radius:8px;font-size:0.95em;box-sizing:border-box;" onkeydown="if(event.key==='Enter'){ event.preventDefault(); doLogin(); }">
                </div>
                <button type="button" class="btn btn-primary" onclick="doLogin()" style="width:100%;padding:10px;">Přihlásit</button>
            </div>
        </div>
    </div>

<script>
// ===== GLOBÁLNÍ STAV =====
let batches = [];
let batchCounter = 0;
let currentMode = 'upload';
let selectedDiskPath = '';
let sidebarFilters = { pdfa: 'all', sig: 'all', tsa: 'all' };
let headerFilter = { column: null, value: null };
let treeCollapsedIds = new Set();
let deviceFilterId = ''; // Firemní: filtr dávek podle machine_id
let allAgentBatches = []; // nefiltrované dávky z API (pro přepínání filtru)

// ===== MODE =====
function setMode(mode) {
    currentMode = mode;

    // Hlavní přepínač: agent vs local
    document.getElementById('mode-agent').classList.toggle('active', mode === 'agent');
    document.getElementById('mode-local').classList.toggle('active', mode === 'local' || mode === 'upload' || mode === 'disk');

    // Zobrazení panelů
    document.getElementById('agent-mode').classList.toggle('hidden', mode !== 'agent');
    document.getElementById('upload-mode').classList.toggle('hidden', mode !== 'upload' && mode !== 'local');
    document.getElementById('disk-mode').classList.toggle('hidden', mode !== 'disk');

    // Pokud lokální, zobraz upload jako default
    if (mode === 'local') {
        document.getElementById('upload-mode').classList.remove('hidden');
    }

    // Při přepnutí na agent, automaticky načti data
    if (mode === 'agent') {
        loadAgentResults();
    }
    if (mode === 'local' || mode === 'upload') {
        if (typeof refreshFreeQuota === 'function') refreshFreeQuota();
    }
}

// ===== FILE UPLOAD =====
function selectFiles() { document.getElementById('file-input').click(); }
function selectFolder() { document.getElementById('folder-input').click(); }

var freeQuotaState = null;

function updateFreeQuotaUI(data) {
    freeQuotaState = data || null;
    var banner = document.getElementById('free-quota-banner');
    var paywall = document.getElementById('free-paywall');
    if (!banner || !paywall) return;
    var user = (typeof getStoredUser === 'function') ? getStoredUser() : null;
    var paid = !!(data && data.paid) || !!(user && user.tier >= 1 && (user.tier_name || '').toLowerCase() !== 'trial' && (user.tier_name || '').toLowerCase() !== 'free');
    if (paid || (data && data.unlimited)) {
        banner.style.display = 'none';
        paywall.style.display = 'none';
        return;
    }
    if (data && data.exhausted) {
        banner.style.display = 'none';
        paywall.style.display = 'block';
        var t = document.getElementById('free-paywall-title');
        var b = document.getElementById('free-paywall-body');
        var r = document.getElementById('free-paywall-reset');
        var c = document.getElementById('free-paywall-cta');
        if (t) t.textContent = data.paywall_title || data.counter_message || 'Vyčerpali jste bezplatné kontroly pro tento měsíc.';
        if (b) b.textContent = data.paywall_body || '';
        if (r) r.textContent = data.reset_hint || '';
        if (c && data.paywall_cta_url) { c.href = data.paywall_cta_url; c.textContent = data.paywall_cta_label || 'Získat licenci'; }
        return;
    }
    paywall.style.display = 'none';
    if (data && data.counter_message) {
        banner.style.display = 'block';
        banner.textContent = data.counter_message;
        if (data.remaining === 1) {
            banner.style.background = '#fef3c7';
            banner.style.borderColor = '#fcd34d';
            banner.style.color = '#92400e';
        } else {
            banner.style.background = '#eff6ff';
            banner.style.borderColor = '#bfdbfe';
            banner.style.color = '#1e40af';
        }
    } else {
        banner.style.display = 'none';
    }
}

async function refreshFreeQuota() {
    try {
        var user = (typeof getStoredUser === 'function') ? getStoredUser() : null;
        var headers = (user && user.api_key) ? { 'Authorization': 'Bearer ' + user.api_key } : {};
        var r = await fetch('/api/web-trial/status', { headers: headers });
        var data = await r.json().catch(function() { return {}; });
        updateFreeQuotaUI(data);
        return data;
    } catch (e) {
        return null;
    }
}

function showFreePaywallFromResult(result) {
    updateFreeQuotaUI(Object.assign({ exhausted: true }, result || {}));
}

document.getElementById('file-input').addEventListener('change', function(e) {
    if (e.target.files.length > 0) {
        const files = Array.from(e.target.files).filter(f => f.name.toLowerCase().endsWith('.pdf'));
        if (files.length > 0) {
            showUploadPreview(files);
        } else {
            alert('Nebyly vybrány žádné PDF soubory.');
        }
    }
    this.value = ''; // Reset pro opakovaný výběr stejných souborů
});
document.getElementById('folder-input').addEventListener('change', function(e) {
    console.log('Složka vybrána, souborů:', e.target.files.length);
    if (e.target.files.length > 0) {
        const files = Array.from(e.target.files);
        console.log('Soubory:', files.map(f => f.name));
        const pdfFiles = files.filter(f => f.name.toLowerCase().endsWith('.pdf'));
        console.log('PDF souborů:', pdfFiles.length);
        if (pdfFiles.length > 0) {
            showUploadPreview(pdfFiles);
        } else {
            alert('Ve vybrané složce nebyly nalezeny žádné PDF soubory.');
        }
    }
    this.value = ''; // Reset
});

// Drop zone
const dropZone = document.getElementById('drop-zone');
dropZone.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('dragover'); });
dropZone.addEventListener('dragleave', () => { dropZone.classList.remove('dragover'); });
dropZone.addEventListener('drop', async (e) => {
    e.preventDefault();
    dropZone.classList.remove('dragover');
    
    // Zobrazit loading
    dropZone.innerHTML = '<div class="drop-zone-icon">⏳</div><div class="drop-zone-text">Načítám soubory...</div>';
    
    const allFiles = [];
    const items = e.dataTransfer.items;
    
    if (items && items.length > 0) {
        const promises = [];
        for (let i = 0; i < items.length; i++) {
            const item = items[i];
            if (item.kind === 'file') {
                const entry = item.webkitGetAsEntry ? item.webkitGetAsEntry() : null;
                if (entry) {
                    promises.push(traverseFileTree(entry, ''));
                } else {
                    const file = item.getAsFile();
                    if (file && file.name.toLowerCase().endsWith('.pdf')) {
                        allFiles.push(file);
                    }
                }
            }
        }
        
        const results = await Promise.all(promises);
        results.forEach(files => allFiles.push(...files));
    } else {
        const files = Array.from(e.dataTransfer.files).filter(f => f.name.toLowerCase().endsWith('.pdf'));
        allFiles.push(...files);
    }
    
    // Obnovit drop zone
    dropZone.innerHTML = '<div class="drop-zone-icon">📂</div><div class="drop-zone-text">Přetáhněte PDF soubory</div><div class="drop-zone-hint">nebo složky sem</div>';
    
    if (allFiles.length > 0) {
        showUploadPreview(allFiles);
    } else {
        alert('Nebyly nalezeny žádné PDF soubory.');
    }
});

// Pomocná funkce pro procházení složek - OPRAVENO pro více než 100 souborů
async function traverseFileTree(entry, path) {
    const files = [];
    
    if (entry.isFile) {
        try {
            const file = await new Promise((resolve, reject) => {
                entry.file(resolve, reject);
            });
            if (file.name.toLowerCase().endsWith('.pdf')) {
                Object.defineProperty(file, 'webkitRelativePath', { 
                    value: path + file.name,
                    writable: false 
                });
                files.push(file);
            }
        } catch (err) {
            console.error('Chyba při čtení souboru:', err);
        }
    } else if (entry.isDirectory) {
        const reader = entry.createReader();
        
        // Musíme volat readEntries opakovaně dokud nevrátí prázdné pole
        const readAllEntries = async () => {
            const allEntries = [];
            let entries;
            do {
                entries = await new Promise((resolve, reject) => {
                    reader.readEntries(resolve, reject);
                });
                allEntries.push(...entries);
            } while (entries.length > 0);
            return allEntries;
        };
        
        try {
            const entries = await readAllEntries();
            for (const subEntry of entries) {
                const subFiles = await traverseFileTree(subEntry, path + entry.name + '/');
                files.push(...subFiles);
            }
        } catch (err) {
            console.error('Chyba při čtení složky:', err);
        }
    }
    return files;
}

// Formátování velikosti
function formatFileSize(bytes) {
    if (bytes === 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
}

// Náhled před uploadem
let pendingFiles = [];

function showUploadPreview(files) {
    pendingFiles = files;
    const totalSize = files.reduce((sum, f) => sum + f.size, 0);
    
    // Spočítat složky
    const folders = new Set();
    files.forEach(f => {
        const path = f.webkitRelativePath || f.name;
        const parts = path.split('/');
        if (parts.length > 1) {
            folders.add(parts.slice(0, -1).join('/'));
        }
    });
    
    const modal = document.getElementById('upload-preview-modal');
    document.getElementById('preview-file-count').textContent = files.length;
    document.getElementById('preview-folder-count').textContent = folders.size;
    document.getElementById('preview-total-size').textContent = formatFileSize(totalSize);
    
    // Seznam souborů
    const listHtml = files.slice(0, 50).map(f => {
        const path = f.webkitRelativePath || f.name;
        return `<div class="preview-file-item">
            <span class="preview-file-name" title="${path}">${path}</span>
            <span class="preview-file-size">${formatFileSize(f.size)}</span>
        </div>`;
    }).join('');
    
    document.getElementById('preview-file-list').innerHTML = listHtml + 
        (files.length > 50 ? `<div class="preview-more">... a dalších ${files.length - 50} souborů</div>` : '');
    
    modal.classList.add('visible');
}

function hideUploadPreview() {
    document.getElementById('upload-preview-modal').classList.remove('visible');
}

function confirmUpload() {
    const filesToProcess = [...pendingFiles]; // Uložit kopii PŘED vymazáním
    pendingFiles = [];
    hideUploadPreview();
    if (filesToProcess.length > 0) {
        if (freeQuotaState && freeQuotaState.exhausted && !(freeQuotaState.paid || freeQuotaState.unlimited)) {
            showFreePaywallFromResult(freeQuotaState);
            return;
        }
        processFilesWithProgress(filesToProcess);
    }
}

// Upload s progress barem – jeden batch na kořenovou složku (dvě složky = dva tasky)
async function processFilesWithProgress(files) {
    let pdfFiles = files.filter(f => f.name.toLowerCase().endsWith('.pdf'));
    if (pdfFiles.length === 0) return;

    const user = getStoredUser();
    const tier = user && user.tier !== undefined ? user.tier : 0;
    const maxFiles = tier === 2 || tier === 3 ? 99999 : (tier === 1 ? 100 : 5);
    if (pdfFiles.length > maxFiles) {
        pdfFiles = pdfFiles.slice(0, maxFiles);
        alert('Limit licence: Free max 5, Basic max 100 souborů. Zkontrolováno prvních ' + maxFiles + '. Pro více zvolte Pro licenci.');
    }

    // Seskupit podle kořenové složky (jedna složka = jeden batch)
    const groups = {};
    for (const f of pdfFiles) {
        const path = f.webkitRelativePath || f.name || '';
        const root = path.indexOf('/') >= 0 ? path.split('/')[0] : (pdfFiles.length === 1 ? f.name : ('Upload_' + new Date().toLocaleTimeString().replace(/[:.]/g, '-')));
        if (!groups[root]) groups[root] = [];
        groups[root].push(f);
    }
    const groupKeys = Object.keys(groups);

    const progressModal = document.getElementById('upload-progress-modal');
    const progressBar = document.getElementById('upload-progress-bar');
    const progressText = document.getElementById('upload-progress-text');
    const progressFile = document.getElementById('upload-progress-file');
    progressModal.classList.add('visible');

    const authHeaders = (user && user.api_key) ? { 'Authorization': 'Bearer ' + user.api_key } : {};
    const totalPdf = pdfFiles.length;
    let globalIndex = 0;
    let limitReached = false;
    const newBatches = [];

    for (const root of groupKeys) {
        const groupFiles = groups[root];
        const batch = { id: ++batchCounter, name: root, timestamp: new Date().toLocaleTimeString().slice(0, 5), files: [], collapsed: false };

        for (let i = 0; i < groupFiles.length; i++) {
            const file = groupFiles[i];
            globalIndex++;
            const percent = Math.round((globalIndex / totalPdf) * 100);
            progressBar.style.width = percent + '%';
            progressText.textContent = globalIndex + ' / ' + totalPdf + ' (' + percent + '%)';
            progressFile.textContent = file.name;

            const formData = new FormData();
            formData.append('file', file);
            try {
                const response = await fetch('/analyze', { method: 'POST', body: formData, headers: authHeaders });
                const result = await response.json().catch(function() { return {}; });
                if (!response.ok) {
                    if (response.status === 429 && result.limit_exceeded) {
                        progressModal.classList.remove('visible');
                        showFreePaywallFromResult(result);
                        limitReached = true;
                        break;
                    }
                    batch.files.push({ path: file.webkitRelativePath || file.name, name: file.name, error: result.error || 'Chyba kontroly' });
                    continue;
                }
                if (result.quota || result.counter_message) {
                    updateFreeQuotaUI(Object.assign({}, result.quota || {}, {
                        counter_message: result.counter_message,
                        exhausted: !!(result.quota && result.quota.exhausted),
                        last_free_check: result.last_free_check
                    }));
                }
                batch.files.push({ ...result, path: file.webkitRelativePath || file.name, name: file.name });
            } catch (error) {
                batch.files.push({ path: file.webkitRelativePath || file.name, name: file.name, error: 'Chyba: ' + (error.message || 'síťová chyba') });
            }
        }
        if (batch.files.length > 0) newBatches.push(batch);
        if (limitReached) break;
    }

    progressModal.classList.remove('visible');
    newBatches.forEach(function(b) { batches.push(b); });
    if (newBatches.length > 0) {
        renderResults();
        updateFilterLists();
    }
}

// Původní processFiles pro zpětnou kompatibilitu
async function processFiles(files) {
    showUploadPreview(files);
}

// ===== DISK MODE =====
function selectDiskFolder() {
    fetch('/select_folder').then(r => r.json()).then(data => {
        if (data.path) {
            selectedDiskPath = data.path;
            document.getElementById('disk-path').textContent = data.path;
            document.getElementById('disk-count').textContent = 'Nalezeno ' + (data.pdf_count || data.count || 0) + ' PDF souborů';
            document.getElementById('disk-scan-section').classList.remove('hidden');
        }
    });
}

function scanDiskFolder() {
    if (!selectedDiskPath) return;
    
    // Zobrazit progress modal
    const progressModal = document.getElementById('disk-progress-modal');
    const progressBar = document.getElementById('disk-progress-bar');
    const progressText = document.getElementById('disk-progress-text');
    const progressFile = document.getElementById('disk-progress-file');
    
    progressBar.style.width = '0%';
    progressText.textContent = 'Připravuji...';
    progressFile.textContent = '—';
    progressModal.classList.add('visible');
    
    // SSE pro průběžný progress
    const eventSource = new EventSource('/api/scan-folder-stream?path=' + encodeURIComponent(selectedDiskPath));
    
    eventSource.onmessage = function(e) {
        const data = JSON.parse(e.data);
        
        if (data.type === 'progress') {
            const percent = Math.round((data.current / data.total) * 100);
            progressBar.style.width = percent + '%';
            progressText.textContent = data.current + ' / ' + data.total + ' (' + percent + '%)';
            progressFile.textContent = data.file;
        } else if (data.type === 'complete') {
            eventSource.close();
            progressModal.classList.remove('visible');
            
            if (data.results && data.results.length > 0) {
                const batch = { id: ++batchCounter, name: selectedDiskPath.split(/[\\\\/]/).pop(), timestamp: new Date().toLocaleTimeString().slice(0,5), files: data.results, collapsed: false };
                batches.push(batch);
                renderResults();
                updateFilterLists();
            }
        } else if (data.type === 'error') {
            eventSource.close();
            progressModal.classList.remove('visible');
            alert('Chyba: ' + data.message);
        }
    };
    
    eventSource.onerror = function() {
        eventSource.close();
        progressModal.classList.remove('visible');
        alert('Chyba při skenování složky');
    };
}

// ===== SIDEBAR FILTERS ===== (u Basic: tlačítka klikací, při kliku nejdřív checkFeatureAccess → hláška)
document.querySelectorAll('.filter-buttons').forEach(container => {
    container.querySelectorAll('.filter-btn').forEach(btn => {
        btn.addEventListener('click', function() {
            if (!hasFeature('advanced_filters')) {
                checkFeatureAccess('advanced_filters');
                return;
            }
            container.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            this.classList.add('active');
            let type = 'pdfa';
            if (container.id === 'filter-sig') type = 'sig';
            else if (container.id === 'filter-tsa') type = 'tsa';
            else if (container.id === 'filter-pdfa') type = 'pdfa';
            sidebarFilters[type] = this.dataset.value;
            renderResults();
        });
    });
});

// ===== HEADER FILTERS =====
function toggleDropdown(col, event) {
    event.stopPropagation();
    if (!hasFeature('advanced_filters')) {
        checkFeatureAccess('advanced_filters');
        return;
    }
    const dropdown = document.getElementById('dropdown-' + col);
    const wasVisible = dropdown.classList.contains('visible');
    document.querySelectorAll('.filter-dropdown').forEach(d => d.classList.remove('visible'));
    if (!wasVisible) dropdown.classList.add('visible');
}

const headerFilterColumnLabels = { pdfa: 'PDF/A', sig: 'Podpis', tsa: 'Čas. razítko', issr: 'ISSŘ', signer: 'Jméno (CN)', ckait: 'Autorizace' };
function setHeaderFilter(column, value) {
    headerFilter = { column, value };
    document.querySelectorAll('.filter-dropdown').forEach(d => d.classList.remove('visible'));
    const filterBar = document.getElementById('active-filter');
    if (column && value) {
        filterBar.classList.add('visible');
        document.getElementById('filter-column').textContent = headerFilterColumnLabels[column] || column;
        document.getElementById('filter-value').textContent = (value === '__EXCEPT_GREEN__' ? 'vše kromě zeleného' : value);
    } else {
        filterBar.classList.remove('visible');
    }
    renderResults();
}

function clearHeaderFilter() { setHeaderFilter(null, null); }

document.addEventListener('click', () => {
    document.querySelectorAll('.filter-dropdown').forEach(d => d.classList.remove('visible'));
});

// ===== FILTER LISTS =====
function updateFilterLists() {
    const allFiles = batches.flatMap(b => b.files);
    const signers = [...new Set(allFiles.map(f => f.signer).filter(s => s && s !== '—'))];
    const ckaits = [...new Set(allFiles.map(f => f.ckait).filter(c => c && c !== '—'))];
    document.getElementById('signer-list').innerHTML = signers.map(s => 
        '<button class="filter-dropdown-item" onclick="setHeaderFilter(\\'signer\\',\\'' + s + '\\')">' + s + '</button>').join('');
    document.getElementById('ckait-list').innerHTML = ckaits.map(c => 
        '<button class="filter-dropdown-item" style="font-family:monospace" onclick="setHeaderFilter(\\'ckait\\',\\'' + c + '\\')">' + c + '</button>').join('');
}

function filterSignerList() {
    const search = document.getElementById('search-signer').value.toLowerCase();
    const allFiles = batches.flatMap(b => b.files);
    const signers = [...new Set(allFiles.map(f => f.signer).filter(s => s && s !== '—' && s.toLowerCase().includes(search)))];
    document.getElementById('signer-list').innerHTML = signers.map(s => 
        '<button class="filter-dropdown-item" onclick="setHeaderFilter(\\'signer\\',\\'' + s + '\\')">' + s + '</button>').join('');
}

function filterCkaitList() {
    const search = document.getElementById('search-ckait').value;
    const allFiles = batches.flatMap(b => b.files);
    const ckaits = [...new Set(allFiles.map(f => f.ckait).filter(c => c && c !== '—' && c.includes(search)))];
    document.getElementById('ckait-list').innerHTML = ckaits.map(c => 
        '<button class="filter-dropdown-item" style="font-family:monospace" onclick="setHeaderFilter(\\'ckait\\',\\'' + c + '\\')">' + c + '</button>').join('');
}

// ===== RENDER =====
function renderResults() {
    const container = document.getElementById('results-container');
    if (batches.length === 0) {
        container.innerHTML = '<div style="padding:40px;text-align:center;color:#9ca3af;"><div style="font-size:3em;margin-bottom:16px;">📂</div><div>Nahrajte PDF soubory pro kontrolu</div></div>';
        updateStats();
        return;
    }

    let html = '';
    for (const batch of batches) {
        let filteredFiles = filterFiles(batch.files);
        filteredFiles = sortFiles(filteredFiles);
        const stats = getStats(batch.files);

        html += '<div class="batch"><div class="batch-header" onclick="toggleBatch(' + batch.id + ')">';
        html += '<div class="batch-header-left"><span class="batch-arrow' + (batch.collapsed ? ' collapsed' : '') + '">▼</span>';
        html += '<span class="batch-name">📦 ' + batch.name + '</span><span class="batch-time">— ' + batch.timestamp + '</span>';
        if (batch.source_folder) html += '<span class="batch-folder" title="' + batch.source_folder + '">📂 ' + batch.source_folder.split(/[/\\\\]/).pop() + '</span>';
        if (batch.machine_display_name) {
            const pcLabel = String(batch.machine_display_name).replace(/</g, '&lt;').replace(/"/g, '&quot;');
            html += '<span class="batch-folder" title="Zařízení: ' + pcLabel + '" style="background:#ecfdf5;color:#166534;">💻 ' + pcLabel + '</span>';
        }
        html += '</div>';
        html += '<div class="batch-header-right"><span class="batch-stat">A-3: ' + stats.pdfaOk + '✓</span>';
        html += '<span class="batch-stat">Podpis: ' + stats.sigOk + '✓</span><span class="batch-count">(' + batch.files.length + ')</span>';
        // Export – server = Excel (Pro), lokální = Excel z SheetJS
        if (batch.batch_id) {
            html += '<button class="batch-btn" onclick="event.stopPropagation();exportBatchFromServer(\\'' + batch.batch_id + '\\')">Excel</button>';
        } else {
            html += '<button class="batch-btn" onclick="event.stopPropagation();exportBatchCSV(' + batch.id + ')">Excel</button>';
        }
        html += '<button class="batch-btn delete" onclick="event.stopPropagation();deleteBatch(' + batch.id + ')">✕</button></div></div>';
        html += '<div class="batch-content' + (batch.collapsed ? '' : ' visible') + '" id="batch-content-' + batch.id + '">';

        // Vždy použij stromovou strukturu (konzistentní zobrazení i pro soubory v rootu)
        const folderTree = buildFolderTree(filteredFiles);
        html += renderFolderTree(folderTree, batch.id, 0);

        html += '</div></div>';
    }
    container.innerHTML = html;
    updateStats();
}

function filterFiles(files) {
    return files.filter(f => {
        if (sidebarFilters.pdfa === 'ok' && f.pdfaStatus !== 'OK') return false;
        if (sidebarFilters.pdfa === 'fail' && f.pdfaStatus === 'OK') return false;
        if (sidebarFilters.sig === 'ok' && f.sig !== 'OK') return false;
        if (sidebarFilters.sig === 'fail' && f.sig === 'OK') return false;
        if (sidebarFilters.tsa === 'tsa' && f.tsa !== 'TSA') return false;
        if (sidebarFilters.tsa === 'local' && f.tsa !== 'LOCAL') return false;
        if (sidebarFilters.tsa === 'none' && f.tsa !== 'NONE') return false;
        if (headerFilter.column && headerFilter.value) {
            const v = headerFilter.value;
            if (headerFilter.column === 'pdfa') {
                if (v === '__EXCEPT_GREEN__') { if (f.pdfaVersion === 3) return false; }
                else if (v === 'A3' && f.pdfaVersion !== 3) return false;
                else if (v === 'A2' && f.pdfaVersion !== 2) return false;
                else if (v === 'A1' && f.pdfaVersion !== 1) return false;
                else if (v === 'NONE' && f.pdfaVersion !== null) return false;
            }
            if (headerFilter.column === 'sig') {
                if (v === '__EXCEPT_GREEN__') { if (f.sig === 'OK') return false; }
                else if (f.sig !== v) return false;
            }
            if (headerFilter.column === 'signer' && f.signer !== headerFilter.value) return false;
            if (headerFilter.column === 'ckait' && f.ckait !== headerFilter.value) return false;
            if (headerFilter.column === 'tsa') {
                if (v === '__EXCEPT_GREEN__') { if (f.tsa === 'TSA') return false; }
                else if (f.tsa !== v) return false;
            }
            if (headerFilter.column === 'issr') {
                if (v === '__EXCEPT_GREEN__') { if (f.issr_compatible === true) return false; }
                else if (v === 'OK' && f.issr_compatible !== true) return false;
                else if (v === 'LOCKED' && f.issr_compatible !== false) return false;
            }
        }
        return true;
    });
}

function sortFiles(files) {
    const sortBy = document.getElementById('sort-select').value;
    return [...files].sort((a, b) => {
        switch (sortBy) {
            case 'name-asc': return a.name.localeCompare(b.name);
            case 'name-desc': return b.name.localeCompare(a.name);
            case 'path-asc': return a.path.localeCompare(b.path);
            case 'pdfa-desc': return (b.pdfaStatus === 'OK' ? 1 : 0) - (a.pdfaStatus === 'OK' ? 1 : 0);
            case 'pdfa-asc': return (a.pdfaStatus === 'OK' ? 1 : 0) - (b.pdfaStatus === 'OK' ? 1 : 0);
            case 'sig-desc': return (b.sig === 'OK' ? 1 : 0) - (a.sig === 'OK' ? 1 : 0);
            case 'sig-asc': return (a.sig === 'OK' ? 1 : 0) - (b.sig === 'OK' ? 1 : 0);
            default: return 0;
        }
    });
}

// Vytvoří skutečnou stromovou strukturu složek
function buildFolderTree(files) {
    const tree = { name: '__root', folders: {}, files: [], collapsed: false };

    for (const file of files) {
        const normalizedPath = file.path.replace(/\\\\/g, '/');
        const parts = normalizedPath.split('/');

        if (parts.length === 1) {
            // Soubor v rootu
            tree.files.push(file);
        } else {
            // Soubor v podsložce - projdi cestu a vytvoř strukturu
            let current = tree;
            for (let i = 0; i < parts.length - 1; i++) {
                const folderName = parts[i];
                if (!current.folders[folderName]) {
                    current.folders[folderName] = {
                        name: folderName,
                        path: parts.slice(0, i + 1).join('/'),
                        folders: {},
                        files: [],
                        collapsed: false
                    };
                }
                current = current.folders[folderName];
            }
            current.files.push(file);
        }
    }

    return tree;
}

// Rekurzivně renderuje stromovou strukturu složek
const TREE_INDENT_PX = 20;
function renderFolderTree(node, batchId, level = 0) {
    let html = '';
    const indent = level * TREE_INDENT_PX;

    // Nejprve podsložky (seřazené abecedně)
    const folderNames = Object.keys(node.folders).sort();
    for (const folderName of folderNames) {
        const folder = node.folders[folderName];
        const folderId = batchId + '-' + folder.path.replace(/[^a-z0-9]/gi, '_');
        const folderStats = getFolderStats(folder);
        const hasContent = folder.files.length > 0 || Object.keys(folder.folders).length > 0;

        if (hasContent) {
            const isCollapsed = treeCollapsedIds.has(folderId);
            html += '<div class="folder" style="margin-left:' + indent + 'px">';
            html += '<div class="folder-header" onclick="toggleTreeFolder(\\'' + folderId + '\\')">';
            html += '<span class="folder-arrow' + (isCollapsed ? ' collapsed' : '') + '" id="arrow-' + folderId + '">▼</span>';
            html += '<span class="folder-icon">📁</span>';
            html += '<span class="folder-name">' + folderName + '</span>';
            html += '<span class="folder-stats">(' + folderStats.total + ') A3:' + folderStats.pdfaOk + '✓ P:' + folderStats.sigOk + '✓</span>';
            html += '</div>';
            html += '<div class="folder-content' + (isCollapsed ? '' : ' visible') + '" id="folder-' + folderId + '">';

            // Rekurzivně renderuj podsložky
            html += renderFolderTree(folder, batchId, level + 1);

            html += '</div></div>';
        }
    }

    // Pak soubory v této složce
    for (const file of node.files) {
        html += renderFileRow(file, batchId, indent);
    }

    return html;
}

// Spočítá statistiky pro složku včetně podsložek
function getFolderStats(folder) {
    let total = folder.files.length;
    let pdfaOk = folder.files.filter(f => f.pdfaStatus === 'OK').length;
    let sigOk = folder.files.filter(f => f.sig === 'OK').length;

    for (const subFolder of Object.values(folder.folders)) {
        const subStats = getFolderStats(subFolder);
        total += subStats.total;
        pdfaOk += subStats.pdfaOk;
        sigOk += subStats.sigOk;
    }

    return { total, pdfaOk, sigOk };
}

// Renderuje řádek souboru
function renderFileRow(file, batchId, indent = 0) {
    if (file.error) {
        const errEsc = (file.error + '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        return '<div class="file-row-wrapper"><div class="file-row"><div class="file-name" style="padding-left:' + indent + 'px">' + (file.name || 'soubor') + '</div><div class="file-cell" style="grid-column: 2 / -1; color:#dc2626;">' + errEsc + '</div></div></div>';
    }
    const sigCount = file.sig_count != null ? file.sig_count : (file.signatures ? file.signatures.filter(function(s) { return s.type !== 'DOCUMENT_TIMESTAMP'; }).length : 0);
    const tsCount = file.timestamp_count != null ? file.timestamp_count : (file.signatures ? file.signatures.filter(function(s) { return s.type === 'DOCUMENT_TIMESTAMP'; }).length : 0);
    const totalEntries = (file.signatures ? file.signatures.length : 0) || (sigCount + tsCount);
    const hasMultipleSigs = totalEntries > 1;
    const fileId = 'file-' + batchId + '-' + Math.random().toString(36).substr(2, 9);

    function expandLabel() {
        if (!hasMultipleSigs) return '';
        var parts = [];
        if (sigCount > 0) parts.push(sigCount + (sigCount === 1 ? ' podpis' : ' podpisy'));
        if (tsCount > 0) parts.push(tsCount + (tsCount === 1 ? ' razítko' : ' razítka'));
        return '▶ ' + parts.join(' + ');
    }

    let html = '<div class="file-row-wrapper">';
    html += '<div class="file-row' + (hasMultipleSigs ? ' has-sigs' : '') + '" ' + (hasMultipleSigs ? 'onclick="toggleSignatures(\\'' + fileId + '\\')"' : '') + '>';
    html += '<div class="file-name" style="padding-left:' + indent + 'px" title="' + file.path + '">' + file.name + '</div>';
    html += '<div class="file-cell">' + getPdfaBadge(file) + '</div>';
    html += '<div class="file-cell">' + getSigBadge(file) + '</div>';

    if (hasMultipleSigs) {
        html += '<div class="file-cell file-signer sig-expandable">' + expandLabel() + '</div>';
    } else {
        html += '<div class="file-cell file-signer">' + (file.signer || '—') + '</div>';
    }

    html += '<div class="file-cell file-ckait">' + (hasMultipleSigs ? '—' : (file.ckait || '—')) + '</div>';
    const tsaCell = getTsaBadge(file) + (sigCount === 1 && tsCount === 0 && file.signatures && file.signatures[0] && file.signatures[0].tsa_issuer && file.signatures[0].tsa_issuer !== '—' ? '<div class="tsa-issuer-text">' + (file.signatures[0].tsa_issuer + '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;') + '</div>' : '');
    html += '<div class="file-cell">' + tsaCell + '</div>';
    html += '<div class="file-cell">' + getIssrBadge(file) + '</div></div>';

    if (file.signatures && file.signatures.length > 0) {
        html += '<div class="signatures-detail" id="' + fileId + '">';
        for (const sig of file.signatures) {
            var esc = function(s) { return (s + '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); };
            var isTs = (sig.type === 'DOCUMENT_TIMESTAMP');
            var icon = isTs ? '🕐' : '✍';
            var label = isTs ? (sig.name || ('Časové razítko dokumentu (' + (sig.tsa_issuer || '—') + ')')) : ('Podpis: ' + (sig.name || sig.signer || '—'));
            html += '<div class="signature-row">';
            html += '<div class="sig-index">' + icon + '</div>';
            html += '<div class="sig-name">' + esc(label) + '</div>';
            html += '<div class="sig-ckait">' + (isTs ? '—' : esc(formatAuthDisplay(sig))) + '</div>';
            html += '<div class="sig-podpis">' + getSigBadgeForSig(sig) + '</div>';
            html += '<div class="sig-tsa">' + getTsaBadgeForSig(sig) + (sig.tsa_issuer && sig.tsa_issuer !== '—' ? '<div class="tsa-issuer-text">' + esc(sig.tsa_issuer) + '</div>' : '') + '</div>';
            html += '<div class="sig-date">' + esc(sig.date || '—') + '</div>';
            html += '</div>';
        }
        html += '</div>';
    }
    if (file.orphan_document_timestamp || (file.warnings && file.warnings.length)) {
        var warnText = (file.warnings && file.warnings.length) ? file.warnings.join(' ') : 'Časové razítko není vloženo do podpisu.';
        html += '<div class="file-warning">⚠ ' + (warnText + '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') + '</div>';
    }

    html += '</div>';
    return html;
}

// Toggle pro stromovou složku (stav se pamatuje pro Rozbalit/Sbalit vše)
function toggleTreeFolder(folderId) {
    if (treeCollapsedIds.has(folderId)) treeCollapsedIds.delete(folderId);
    else treeCollapsedIds.add(folderId);
    const content = document.getElementById('folder-' + folderId);
    const arrow = document.getElementById('arrow-' + folderId);
    if (content && arrow) {
        content.classList.toggle('visible');
        arrow.classList.toggle('collapsed');
    }
}

// Sebere všechna folder id z jednoho stromu (pro collapseAll)
function collectFolderIdsFromTree(node, batchId, out) {
    for (const folderName of Object.keys(node.folders || {})) {
        const folder = node.folders[folderName];
        const folderId = batchId + '-' + folder.path.replace(/[^a-z0-9]/gi, '_');
        out.push(folderId);
        collectFolderIdsFromTree(folder, batchId, out);
    }
}

// Rozbalit/sbalit úroveň
function expandLevel(level) {
    // level 0 = batche, level 1 = první úroveň složek, atd.
    document.querySelectorAll('.folder').forEach(folder => {
        const depth = (folder.style.marginLeft ? parseInt(folder.style.marginLeft) / TREE_INDENT_PX : 0);
        const content = folder.querySelector('.folder-content');
        const arrow = folder.querySelector('.folder-arrow');
        if (content && arrow) {
            if (depth < level) {
                content.classList.add('visible');
                arrow.classList.remove('collapsed');
            } else {
                content.classList.remove('visible');
                arrow.classList.add('collapsed');
            }
        }
    });
}

function getStats(files) {
    return {
        total: files.length,
        pdfaOk: files.filter(f => f.pdfaStatus === 'OK').length,
        pdfaFail: files.filter(f => f.pdfaStatus !== 'OK').length,
        sigOk: files.filter(f => f.sig === 'OK').length
    };
}

function updateStats() {
    const allFiles = batches.flatMap(b => b.files);
    const stats = getStats(allFiles);
    document.getElementById('total-count').textContent = stats.total;
    document.getElementById('pdfa-ok').textContent = stats.pdfaOk;
    document.getElementById('pdfa-fail').textContent = stats.pdfaFail;
    document.getElementById('sig-ok').textContent = stats.sigOk;
}

// ===== BADGES =====
// PDF/A: zeleně A-3 / A-3b / A-3a (úroveň shody), červeně A-2, A-1, NE. Title = verze PDF (např. 1.7)
function getPdfaBadge(f) {
    const title = f.pdfVersion ? ('PDF ' + f.pdfVersion) : '';
    if (f.pdfaStatus === 'OK') {
        const label = (f.pdfaLevel && f.pdfaLevel !== 'A-3') ? f.pdfaLevel : 'A-3';
        return '<span class="badge badge-green" title="' + title + '">' + label + '</span>';
    }
    if (f.pdfaVersion === 2) return '<span class="badge badge-red" title="' + title + '">A-2</span>';
    if (f.pdfaVersion === 1) return '<span class="badge badge-red" title="' + title + '">A-1</span>';
    return '<span class="badge badge-red" title="' + title + '">NE</span>';
}
// Podpis: zeleně autorizovaná osoba (ČKAIT), červeně podpis bez autor. / žádný podpis
function getSigBadge(f) {
    if (f.sig === 'OK') return '<span class="badge badge-green">Autor. osoba</span>';
    if (f.sig === 'DAMAGED') return '<span class="badge badge-red" title="Podpis byl po razítkování změněn nebo přeuložen">Poškozený podpis</span>';
    if (f.sig === 'PARTIAL') return '<span class="badge badge-red">Podpis (ne autor.)</span>';
    return '<span class="badge badge-red">Žádný podpis</span>';
}
// Razítko: TSA = zeleně (kvalifikované) nebo oranžově (nekvalifikované), LOK / bez razítka = červeně
function getTsaBadge(f) {
    if (f.tsa === 'TSA') {
        var sigs = f.signatures || [];
        var allQualified = sigs.length > 0 && sigs.every(function(s) { return s.tsa_qualified === true; });
        return allQualified ? '<span class="badge badge-green">VČR</span>' : '<span class="badge badge-orange">Nekvalifikované</span>';
    }
    if (f.tsa === 'PARTIAL') return '<span class="badge badge-red">MIX</span>';
    if (f.tsa === 'LOCAL') return '<span class="badge badge-red">LOK</span>';
    return '<span class="badge badge-red">Bez razítka</span>';
}
function getIssrBadge(f) {
    if (f.issr_compatible === false) return '<span class="badge badge-red" title="Zamčeno (Level 1) – úřad nemůže vložit podací razítko">🔒 Zamčeno (Level 1)</span>';
    if (f.issr_compatible === true) return '<span class="badge badge-green" title="Kompatibilní s ISSŘ">✅</span>';
    return '<span class="badge" style="background:#e5e7eb;color:#6b7280;">—</span>';
}
function getTsaBadgeForSig(sig) {
    var tsa = (sig && sig.tsa) ? sig.tsa : (typeof sig === 'string' ? sig : '');
    if (tsa === 'TSA') {
        return (sig && sig.tsa_qualified === true) ? '<span class="badge badge-green">VČR</span>' : '<span class="badge badge-orange">Nekvalifikované</span>';
    }
    if (tsa === 'LOCAL') return '<span class="badge badge-red">LOK</span>';
    return '<span class="badge badge-red">Bez razítka</span>';
}
function formatAuthDisplay(sig) {
    if (!sig) return '—';
    var num = sig.ckait_number || sig.ckait || '—';
    if (!num || num === '—') return '—';
    if (/^(ČKAIT|ČKA|ČKZ)\s+\d/.test(String(num))) return String(num);
    var st = sig.signature_type || '';
    return st ? (st + ' ' + num) : String(num);
}
function getSigBadgeForSig(sig) {
    if (!sig) return '<span class="badge badge-gray">—</span>';
    if (sig.integrity_ok === false) return '<span class="badge badge-red">Poškozený podpis</span>';
    if (sig.type === 'DOCUMENT_TIMESTAMP') return '<span class="badge badge-orange">Razítko dokumentu</span>';
    var signer = sig.signer || sig.name || '—';
    var ckait = formatAuthDisplay(sig);
    if (signer !== '—' && ckait !== '—') return '<span class="badge badge-green">Autor. osoba</span>';
    return '<span class="badge badge-red">Podpis (ne autor.)</span>';
}

// ===== SIGNATURES EXPAND =====
function toggleSignatures(fileId) {
    const detail = document.getElementById(fileId);
    if (detail) {
        detail.classList.toggle('visible');
        // Změň šipku
        const row = detail.previousElementSibling;
        if (row) {
            const sigCell = row.querySelector('.sig-expandable');
            if (sigCell) {
                if (detail.classList.contains('visible')) {
                    sigCell.innerHTML = sigCell.innerHTML.replace('▶', '▼');
                } else {
                    sigCell.innerHTML = sigCell.innerHTML.replace('▼', '▶');
                }
            }
        }
    }
}

// ===== EXPAND/COLLAPSE =====
function toggleBatch(id) {
    const batch = batches.find(b => b.id === id);
    if (batch) { batch.collapsed = !batch.collapsed; renderResults(); }
}
function toggleFolder(folderId) {
    if (treeCollapsedIds.has(folderId)) treeCollapsedIds.delete(folderId);
    else treeCollapsedIds.add(folderId);
    const content = document.getElementById('folder-' + folderId);
    const arrow = document.getElementById('arrow-' + folderId);
    if (content && arrow) { content.classList.toggle('visible'); arrow.classList.toggle('collapsed'); }
}
function expandAll() {
    treeCollapsedIds.clear();
    batches.forEach(b => b.collapsed = false);
    renderResults();
}
function collapseAll() {
    const allIds = [];
    for (const batch of batches) {
        const filtered = filterFiles(batch.files);
        const folderTree = buildFolderTree(filtered);
        collectFolderIdsFromTree(folderTree, batch.id, allIds);
    }
    treeCollapsedIds = new Set(allIds);
    batches.forEach(b => b.collapsed = true);
    renderResults();
}

// ===== BATCH OPS =====
async function deleteBatch(id) {
    const batch = batches.find(b => b.id === id);
    if (!batch) return;

    if (batch.batch_id && !batch.batch_id.startsWith('legacy_')) {
        if (!confirm('Smazat dávku "' + batch.name + '" i ze serveru?')) return;
        const user = getStoredUser();
        if (!user || !user.api_key) {
            alert('Pro mazání ze serveru se přihlaste.');
            return;
        }
        try {
            const resp = await fetch('/api/batch/' + batch.batch_id, {
                method: 'DELETE',
                headers: { 'Authorization': 'Bearer ' + user.api_key }
            });
            if (!resp.ok) {
                const d = await resp.json().catch(() => ({}));
                alert(d.error || 'Mazání se nezdařilo.');
                return;
            }
        } catch (e) { console.error('Chyba mazání ze serveru:', e); return; }
    }

    batches = batches.filter(b => b.id !== id);
    renderResults();
    updateFilterLists();
}
function clearAll() {
    if (confirm('Vymazat lokální zobrazení?')) {
        batches = [];
        renderResults();
        updateFilterLists();
    }
}

async function deleteAllBatches() {
    const user = getStoredUser();
    if (!user || !user.api_key) {
        alert('Pro mazání dat se přihlaste. Smažou se pouze vaše kontroly.');
        return;
    }
    if (!confirm('Opravdu smazat VAŠE data ze serveru?\\n\\nSmažou se pouze vaše kontroly (nikoli data jiných uživatelů).')) return;

    try {
        const resp = await fetch('/api/all-data', {
            method: 'DELETE',
            headers: { 'Authorization': 'Bearer ' + user.api_key }
        });
        const data = await resp.json();

        if (resp.ok) {
            alert('Vaše data byla smazána ze serveru');
            batches = [];
            renderResults();
            updateFilterLists();
            // Reset statistik
            document.getElementById('agent-total').textContent = '0';
            document.getElementById('agent-pdfa-ok').textContent = '0';
        } else {
            alert('Chyba při mazání: ' + (data.error || 'Neznámá chyba'));
        }
    } catch (e) {
        console.error(e);
        alert('Chyba při mazání dat');
    }
}

// Stahování s Authorization (API vyžaduje přihlášení)
async function fetchWithAuthAndDownload(url, defaultFilename) {
    const user = getStoredUser();
    if (!user || !user.api_key) {
        alert('Pro export se přihlaste.');
        return;
    }
    const resp = await fetch(url, { headers: { 'Authorization': 'Bearer ' + user.api_key } });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        alert(err.error || 'Export se nezdařil.');
        return;
    }
    const blob = await resp.blob();
    const disp = resp.headers.get('Content-Disposition');
    const filename = (disp && disp.match(/filename=(.+)/)) ? disp.match(/filename=(.+)/)[1].trim().replace(/\"/g,'') : defaultFilename;
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a'); a.href = blobUrl; a.download = filename; a.click();
    setTimeout(function() { URL.revokeObjectURL(blobUrl); }, 100);
}

// ===== EXCEL EXPORT (Pro+) =====
function exportBatchCSV(id) {
    // Lokální batch – stažení jako Excel (.xlsx) z paměti prohlížeče (SheetJS)
    const b = batches.find(b => b.id === id);
    if (b) downloadLocalExcel(b.files, b.name);
}
function downloadLocalExcel(files, batchName) {
    if (typeof XLSX === 'undefined') {
        alert('Chyba: knihovna pro Excel export se nenačetla. Zkuste obnovit stránku.');
        return;
    }
    const pdfaCol = f => (f.pdfaLevel || (f.pdfaVersion ? 'A-' + f.pdfaVersion : '') || 'NE');
    const pdfVerCol = f => (f.pdfVersion || '');

    // Data: hlavička + řádky
    const header = ['Složka', 'Soubor', 'PDF/A', 'PDF verze', 'Podpis', 'Jméno (CN)', 'Autorizace', 'Čas. razítko', 'ISSŘ'];
    const issrCol = f => (f.issr_compatible === false ? 'Zamčeno (Level 1)' : (f.issr_compatible === true ? 'OK' : '—'));
    const rows = files.map(f => [
        f.path || '.',
        f.name || '',
        pdfaCol(f),
        pdfVerCol(f),
        f.sig || '—',
        f.signer || '—',
        f.ckait || '—',
        f.tsa || '—',
        issrCol(f)
    ]);

    const wsData = [header, ...rows];
    const ws = XLSX.utils.aoa_to_sheet(wsData);

    // Šířky sloupců (automaticky podle obsahu)
    const colWidths = header.map((h, i) => {
        let max = h.length;
        rows.forEach(r => { if (r[i] && String(r[i]).length > max) max = String(r[i]).length; });
        return { wch: Math.min(max + 2, 50) };
    });
    ws['!cols'] = colWidths;

    // Autofiltr na hlavičku
    ws['!autofilter'] = { ref: XLSX.utils.encode_range({ s: {r:0, c:0}, e: {r: rows.length, c: header.length - 1} }) };

    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, 'PDF Check');

    // Stáhnout jako .xlsx
    const safeName = (batchName || 'export').replace(/[^a-zA-Z0-9_\\-]/g, '_');
    XLSX.writeFile(wb, safeName + '.xlsx');
}

// ===== MODAL =====
function showInfoModal() { document.getElementById('info-modal').classList.add('visible'); }
function hideInfoModal() { document.getElementById('info-modal').classList.remove('visible'); }
function showHelpModal() { document.getElementById('help-modal').classList.add('visible'); }
function hideHelpModal() { document.getElementById('help-modal').classList.remove('visible'); }
function setInfoTab(tabId, btn) { /* Tabs nahrazeny dynamickým obsahem z CMS */ }

async function loadSiteSettings() {
    try {
        var r = await fetch('/api/settings');
        if (!r.ok) return;
        var data = await r.json();
        var infoEl = document.getElementById('info-card-content');
        var helpEl = document.getElementById('help-card-content');
        if (infoEl && data.info_card_content !== undefined) infoEl.innerHTML = data.info_card_content || '<p>Obsah není k dispozici.</p>';
        if (helpEl && data.help_card_content !== undefined) helpEl.innerHTML = data.help_card_content || '<p>Obsah není k dispozici.</p>';
    } catch (e) { console.warn('loadSiteSettings:', e); }
}
// Listenery pro modaly se registrují v DOMContentLoaded (až je DOM připraven)

// ===== AGENT MODE - NAČÍTÁNÍ Z API (v40 - batch podpora) =====
function clearResultsView() {
    batches = [];
    const container = document.getElementById('results-container');
    if (container) {
        container.innerHTML = '<div style="padding:40px;text-align:center;color:#6b7280;"><div style="font-size:2em;margin-bottom:16px;">🔄</div><div>Po přihlášení / odhlášení jsou data vymazána.</div><div style="font-size:0.85em;margin-top:8px;">Klikněte na „Načíst výsledky“ pro zobrazení pouze vašich kontrol.</div></div>';
    }
    const statsDiv = document.getElementById('agent-stats');
    if (statsDiv) statsDiv.style.display = 'none';
    const onlyYourLabel = document.getElementById('only-your-checks-label');
    if (onlyYourLabel) onlyYourLabel.style.display = 'none';
}

async function loadAgentResults() {
    try {
        document.getElementById('results-container').innerHTML = '<div style="padding:40px;text-align:center;color:#1e5a8a;"><div style="font-size:2em;margin-bottom:16px;">⏳</div><div>Načítám data z agenta...</div></div>';

        const user = getStoredUser();
        const headers = {};
        if (user && user.api_key) {
            headers['Authorization'] = 'Bearer ' + user.api_key;
        }
        const response = await fetch('/api/agent/results', { headers });
        var data;
        try {
            data = await response.json();
        } catch (parseErr) {
            console.error('Parse response error:', parseErr);
            document.getElementById('results-container').innerHTML = '<div style="padding:40px;text-align:center;color:#dc2626;">Chyba odpovědi serveru. Zkuste obnovit stránku.</div>';
            return;
        }

        if (data.error) {
            document.getElementById('results-container').innerHTML = '<div style="padding:40px;text-align:center;color:#dc2626;"><div style="font-size:2em;margin-bottom:16px;">❌</div><div>' + data.error + '</div></div>';
            return;
        }

        // Aktualizuj licenci podle odpovědi serveru (tier a features z API)
        if (data.license) {
            licenseState.tier = data.license.tier !== undefined ? data.license.tier : 0;
            licenseState.tierName = data.license.tier_name || 'Free';
            if (Array.isArray(data.license.features)) licenseState.features = data.license.features;
            licenseState.daily_files_used = data.license.daily_files_used || 0;
            licenseState.daily_files_limit = data.license.daily_files_limit != null ? data.license.daily_files_limit : null;
            licenseState.daily_files_remaining = data.license.daily_files_remaining != null ? data.license.daily_files_remaining : null;
            updateLicenseBadge();
            updateDailyQuotaDisplay();
            updateFeatureLocks();
            window._pendingDeviceLicense = data.license;
        }

        // Zobraz statistiky
        const statsDiv = document.getElementById('agent-stats');
        statsDiv.style.display = 'block';
        document.getElementById('agent-total').textContent = data.stats.total_checks;
        document.getElementById('agent-pdfa-ok').textContent = data.stats.pdf_a3_count;

        // NOVÉ v40: API vrací data.batches (seskupené podle batch_id)
        if (data.batches && data.batches.length > 0) {
            allAgentBatches = data.batches.map((batch, i) => {
                // Název dávky = název kontrolované složky (source_folder), ne generický „PDF Check“
                const sourceFolder = batch.source_folder || '';
                const folderNameForTitle = sourceFolder ? sourceFolder.replace(/\\\\/g, '/').split('/').filter(Boolean).pop() : '';
                const batchDisplayName = folderNameForTitle || batch.batch_name || ('Kontrola ' + (batch.created_at || ''));

                // Převeď výsledky z batche do formátu pro renderování (se stromovou strukturou)
                const files = (batch.results || []).map(r => {
                    const parsed = r.parsed_results || {};
                    const pdfFormat = parsed.results?.pdf_format || {};
                    const signatures = parsed.results?.signatures || [];

                    // Cesta pro strom: pouze folder_path z API (bez náhrady za source_folder – každá složka zvlášť)
                    let folderPath = (r.folder_path || '').trim().replace(/\\\\/g, '/') || '.';
                    const filePath = (folderPath && folderPath !== '.') ? (folderPath + '/' + r.file_name) : r.file_name;

                    const isCompatible = r.parsed_results?.results?.issr_compatible ?? r.results?.issr_compatible ?? r.parsed_results?.display?.issr_compatible ?? r.display?.issr_compatible ?? true;
                    const damaged = signatures.some(s => s.integrity_ok === false);
                    const warnList = parsed.results?.warnings || parsed.display?.warnings || [];
                    return {
                        name: r.file_name,
                        path: filePath,
                        pdfaVersion: pdfFormat.is_pdf_a3 ? 3 : (pdfFormat.exact_version?.includes('2') ? 2 : (pdfFormat.exact_version?.includes('1') ? 1 : null)),
                        pdfaStatus: pdfFormat.is_pdf_a3 ? 'OK' : 'FAIL',
                        sig: damaged ? 'DAMAGED' : (signatures.length > 0 ? (signatures.every(s => s.valid !== false) ? 'OK' : 'PARTIAL') : 'FAIL'),
                        warnings: warnList,
                        orphan_document_timestamp: !!(parsed.results?.orphan_document_timestamp || parsed.display?.orphan_document_timestamp),
                        signer: signatures.map(s => s.name).filter(n => n && n !== '—').join(', ') || '—',
                        ckait: signatures.map(s => formatAuthDisplay(s)).filter(n => n && n !== '—').join(', ') || '—',
                        tsa: signatures.some(s => s.timestamp_valid) ? 'TSA' : (signatures.length > 0 ? 'LOCAL' : 'NONE'),
                        issr_compatible: isCompatible,
                        sig_count: signatures.length,
                        signatures: signatures.map((s, idx) => ({
                            index: idx + 1,
                            type: s.type || 'SIGNATURE',
                            signer: s.name || s.signer || '—',
                            name: s.name || s.signer || '—',
                            ckait: formatAuthDisplay(s),
                            ckait_number: s.ckait_number || '—',
                            signature_type: s.signature_type || null,
                            tsa: s.timestamp_valid ? 'TSA' : 'LOCAL',
                            integrity_ok: s.integrity_ok,
                            date: s.date || '—',
                            tsa_issuer: s.tsa_issuer || '—',
                            tsa_qualified: s.tsa_qualified === true
                        }))
                    };
                });

                const timestamp = batch.created_at ? batch.created_at.split(' ')[0] : '';

                return {
                    id: i + 1,
                    batch_id: batch.batch_id,
                    name: batchDisplayName,
                    timestamp: timestamp,
                    source_folder: batch.source_folder,
                    machine_id: batch.machine_id || '',
                    machine_display_name: batch.machine_display_name || batch.machine_name || '',
                    files: files,
                    collapsed: i > 0
                };
            });

            updateDeviceFilterUI(window._pendingDeviceLicense || data.license);
            applyDeviceFilterAndRender();
            updateFilterLists();
            const onlyYourLabel = document.getElementById('only-your-checks-label');
            if (onlyYourLabel) onlyYourLabel.style.display = 'block';
        } else {
            allAgentBatches = [];
            batches = [];
            updateDeviceFilterUI(window._pendingDeviceLicense || data.license);
            const user = getStoredUser();
            const msg = user
                ? '<div style="padding:40px;text-align:center;color:#9ca3af;"><div style="font-size:3em;margin-bottom:16px;">📭</div><div>Zatím žádné výsledky z agenta</div><div style="font-size:0.85em;margin-top:8px;">Spusťte desktop agenta a zkontrolujte nějaké PDF soubory. Zobrazují se pouze vaše kontroly.</div></div>'
                : '<div style="padding:40px;text-align:center;color:#6b7280;"><div style="font-size:3em;margin-bottom:16px;">🔐</div><div>Pro zobrazení výsledků se přihlaste</div><div style="font-size:0.85em;margin-top:8px;">Pod přihlašovacím jménem uvidíte pouze své kontroly a historii. Žádná data jiných uživatelů.</div></div>';
            document.getElementById('results-container').innerHTML = msg;
            const onlyYourLabel = document.getElementById('only-your-checks-label');
            if (onlyYourLabel) onlyYourLabel.style.display = 'none';
        }

    } catch (error) {
        console.error('Chyba při načítání:', error);
        document.getElementById('results-container').innerHTML = '<div style="padding:40px;text-align:center;color:#dc2626;"><div style="font-size:2em;margin-bottom:16px;">❌</div><div>Chyba při načítání dat: ' + error.message + '</div></div>';
    }
}

function updateDeviceFilterUI(license) {
    const wrap = document.getElementById('device-filter-wrap');
    const sel = document.getElementById('device-filter-select');
    if (!wrap || !sel) return;
    const maxDev = license && license.max_devices != null ? Number(license.max_devices) : 1;
    const devices = (license && Array.isArray(license.devices)) ? license.devices : [];
    if (!(maxDev > 1)) {
        wrap.style.display = 'none';
        deviceFilterId = '';
        return;
    }
    wrap.style.display = 'block';
    const prev = deviceFilterId;
    let opts = '<option value="">Všechna zařízení</option>';
    devices.forEach(function(d) {
        const id = d.machine_id || '';
        const label = (d.machine_name || id || 'PC').replace(/</g, '&lt;');
        opts += '<option value="' + String(id).replace(/"/g, '&quot;') + '">' + label + '</option>';
    });
    // Dávky s PC, které ještě nejsou v user_devices (např. po smazání slotu) – doplň z dat
    const known = {};
    devices.forEach(function(d) { known[d.machine_id] = true; });
    (allAgentBatches || []).forEach(function(b) {
        if (b.machine_id && !known[b.machine_id]) {
            known[b.machine_id] = true;
            const label = (b.machine_display_name || b.machine_id).replace(/</g, '&lt;');
            opts += '<option value="' + String(b.machine_id).replace(/"/g, '&quot;') + '">' + label + '</option>';
        }
    });
    sel.innerHTML = opts;
    if (prev && known[prev]) {
        sel.value = prev;
        deviceFilterId = prev;
    } else {
        sel.value = '';
        deviceFilterId = '';
    }
}

function onDeviceFilterChange() {
    const sel = document.getElementById('device-filter-select');
    deviceFilterId = sel ? (sel.value || '') : '';
    applyDeviceFilterAndRender();
    updateFilterLists();
}

function applyDeviceFilterAndRender() {
    if (!allAgentBatches || allAgentBatches.length === 0) {
        batches = [];
        renderResults();
        return;
    }
    if (!deviceFilterId) {
        batches = allAgentBatches.slice();
    } else {
        batches = allAgentBatches.filter(function(b) { return (b.machine_id || '') === deviceFilterId; });
    }
    renderResults();
}

// Export batch ze serveru (Excel) – vyžaduje přihlášení a Pro
async function exportBatchFromServer(batchId) {
    if (!checkFeatureAccess('export_excel')) return;
    if (!batchId || batchId.startsWith('legacy_')) {
        const batch = batches.find(b => b.batch_id === batchId || b.id === parseInt(batchId));
        if (batch) exportBatchCSV(batch.id);
        return;
    }
    await fetchWithAuthAndDownload('/api/agent/batch/' + batchId + '/export?format=xlsx', 'batch.xlsx');
}

// =============================================================================
// LICENSE & FEATURE MANAGEMENT (v41)
// =============================================================================

// Přihlášení uživatele: ukládá se do localStorage prohlížeče (klíč pdfcheck_user).
// Žádná MAC adresa – jen údaje v tomto prohlížeči na tomto PC. Jiný prohlížeč / jiný PC = znovu přihlásit.
const USER_STORAGE_KEY = 'pdfcheck_user';
function getStoredUser() {
    try {
        const s = localStorage.getItem(USER_STORAGE_KEY);
        return s ? JSON.parse(s) : null;
    } catch (e) { return null; }
}
function setStoredUser(obj) { localStorage.setItem(USER_STORAGE_KEY, JSON.stringify(obj)); }
function clearStoredUser() { localStorage.removeItem(USER_STORAGE_KEY); }

function showLoginModal() {
    document.getElementById('login-modal').classList.add('visible');
    setTimeout(function() {
        const el = document.getElementById('login-email');
        if (el) { el.focus(); }
    }, 100);
}
function hideLoginModal() {
    document.getElementById('login-modal').classList.remove('visible');
}

function updateLoggedInUI() {
    const u = getStoredUser();
    const area = document.getElementById('logged-in-area');
    const headerLoginBtn = document.getElementById('header-login-btn');
    const agentLoginMsg = document.getElementById('agent-login-required-msg');
    const agentModeContent = document.getElementById('agent-mode-content');
    if (u) {
        if (area) {
            area.style.display = 'flex';
            const disp = document.getElementById('logged-in-display');
            if (disp) disp.textContent = (u.email || u.user_name || 'Účet');
        }
        if (headerLoginBtn) headerLoginBtn.style.display = 'none';
        if (agentLoginMsg) agentLoginMsg.style.display = 'none';
        if (agentModeContent) agentModeContent.style.display = 'block';
        licenseState.tier = u.tier !== undefined ? u.tier : 0;
        licenseState.tierName = u.tier_name || 'Free';
    } else {
        if (area) area.style.display = 'none';
        if (headerLoginBtn) headerLoginBtn.style.display = 'inline-block';
        if (agentLoginMsg) agentLoginMsg.style.display = 'block';
        if (agentModeContent) agentModeContent.style.display = 'none';
        licenseState.tier = 0;
        licenseState.tierName = 'Free';
    }
    updateLicenseBadge();
    updateFeatureLocks();
}

async function doLogin() {
    const emailEl = document.getElementById('login-email');
    const passEl = document.getElementById('login-password');
    const email = (emailEl && emailEl.value) ? emailEl.value.trim() : '';
    const password = passEl ? passEl.value : '';
    if (!email || !password) {
        alert('Zadejte e-mail a heslo');
        return;
    }
    try {
        const resp = await fetch('/api/auth/user-login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email: email, password: password })
        });
        var data;
        try {
            data = await resp.json();
        } catch (e) {
            alert('Chyba odpovědi serveru. Zkuste znovu.');
            return;
        }
        if (data.success) {
            setStoredUser({
                api_key: data.api_key,
                email: data.email,
                user_name: data.user_name,
                tier: data.tier !== undefined ? data.tier : 0,
                tier_name: data.tier_name || 'Free'
            });
            hideLoginModal();
            clearResultsView();
            updateLoggedInUI();
            if (passEl) passEl.value = '';
            loadAgentResults();
        } else {
            alert(data.error || 'Přihlášení se nezdařilo');
        }
    } catch (e) {
        alert('Chyba: ' + e.message);
    }
}

function doLogout() {
    clearStoredUser();
    clearResultsView();
    updateLoggedInUI();
    setMode('local');
    // Smazat i server-side session (portal_user), aby se po F5 neobnovilo přihlášení
    fetch('/app/logout', { method: 'POST' }).catch(function(){});
}

// Aktuální stav licence (default: FREE)
let licenseState = {
    tier: 0,
    tierName: 'Free',
    features: ['pdf_check', 'signature_check'],
    limits: { max_files_per_batch: 5, rate_limit_per_hour: 3 },
    daily_files_used: 0,
    daily_files_limit: null,
    daily_files_remaining: null,
    isValid: true
};

// Tier konfigurace pro UI (Trial/Free, Basic, Pro, Unlimited/God)
const TIER_CONFIG = {
    0: { name: 'Trial', icon: '🆓', class: 'free' },
    1: { name: 'Basic', icon: '⭐', class: 'basic' },
    2: { name: 'Pro', icon: '💎', class: 'pro' },
    3: { name: 'Unlimited', icon: '🏢', class: 'enterprise' }
};

// Feature requirements:
//   Trial/Free (0) = export Excel + filtry ODEMČENÉ (demo, aby viděl co získá)
//   Basic (1) = export + filtry ZAMČENÉ (motivace k upgradu na Pro)
//   Pro (2+) = vše odemčené
const FEATURE_REQUIREMENTS = {
    'export_excel': 2,      // Excel ze serveru jen Pro+
    'batch_upload': 1,      // Basic+
    'tree_structure': 'trial_and_pro',  // Trial + Pro (ne Basic)
    'tsa_filter': 'trial_and_pro',      // Trial + Pro (ne Basic)
    'advanced_filters': 'trial_and_pro', // Trial + Pro (ne Basic)
    'export_all': 2         // Pro+
};

function updateLicenseBadge() {
    const badge = document.getElementById('license-badge');
    const tierName = document.getElementById('license-tier-name');
    const config = TIER_CONFIG[licenseState.tier] || TIER_CONFIG[0];

    // Odstraň staré třídy
    badge.className = 'license-badge ' + config.class;

    // Aktualizuj obsah (název ze serveru má přednost)
    badge.querySelector('.license-badge-icon').textContent = config.icon;
    tierName.textContent = licenseState.tierName || config.name;
}

function updateDailyQuotaDisplay() {
    const el = document.getElementById('daily-quota-display');
    if (!el) return;
    const limit = licenseState.daily_files_limit;
    const used = licenseState.daily_files_used || 0;
    if (limit == null) {
        el.style.display = 'none';
    } else if (limit < 0) {
        el.textContent = 'Denní kvóta: neomezeno';
        el.style.display = '';
    } else {
        el.textContent = 'Dnes: ' + used + ' / ' + limit + ' souborů';
        el.style.display = '';
        el.title = (limit - used <= 0) ? 'Denní kvóta vyčerpána. Limit bude obnoven do půlnoci.' : '';
    }
}

function hasFeature(featureName) {
    // Pokud je feature v seznamu dostupných features ze serveru
    if (licenseState.features && licenseState.features.includes(featureName)) {
        return true;
    }

    // Zkontroluj podle tier requirements
    const req = FEATURE_REQUIREMENTS[featureName];
    if (req === undefined) return true; // Neomezená funkce

    // Speciální pravidlo: 'trial_and_pro' = odemčeno pro Trial/Free (0) a Pro+ (2+), zamčeno pro Basic (1)
    if (req === 'trial_and_pro') {
        return licenseState.tier === 0 || licenseState.tier >= 2;
    }

    // Standardní: číslo = minimální tier
    return licenseState.tier >= req;
}

function checkFeatureAccess(featureName) {
    if (hasFeature(featureName)) {
        return true;
    }

    // Zobraz upgrade hint
    const requiredTier = FEATURE_REQUIREMENTS[featureName];
    const config = TIER_CONFIG[requiredTier] || TIER_CONFIG[1];
    alert('Tato funkce vyžaduje ' + config.name + ' licenci nebo vyšší.\\n\\nUpgradujte pro odemčení všech funkcí.');
    return false;
}

function updateFeatureLocks() {
    // Export All – jen Pro+
    const exportAllBtn = document.getElementById('btn-export-all');
    if (exportAllBtn) {
        if (!hasFeature('export_all')) exportAllBtn.classList.add('feature-locked');
        else exportAllBtn.classList.remove('feature-locked');
    }
    // Filtry – odemčené pro Trial (0) a Pro+ (2+), zamčené pro Basic (1)
    const filterSections = document.querySelectorAll('.filter-section');
    const hasFilters = hasFeature('advanced_filters');
    filterSections.forEach(el => {
        el.classList.remove('feature-locked', 'filter-section-locked');
        if (!hasFilters) el.classList.add('filter-section-locked');
    });
    const tableHeaderFilters = document.getElementById('table-header-filters');
    if (tableHeaderFilters) {
        if (!hasFilters) tableHeaderFilters.classList.add('feature-locked');
        else tableHeaderFilters.classList.remove('feature-locked');
    }
}

// Export – zelené tlačítko exportuje VŠECHNY uložené tasky (export-all)
function exportExcel() {
    if (batches.length === 0) {
        alert('Nejsou žádná data k exportu.');
        return;
    }
    if (licenseState.tier === 1 && !hasFeature('export_excel')) {
        checkFeatureAccess('export_excel');
        return;
    }
    // Pro+ → export všech batchů na serveru
    if (hasFeature('export_excel') || hasFeature('export_all')) {
        fetchWithAuthAndDownload('/api/agent/export-all', 'export_vse.xlsx');
        return;
    }
    // Trial: lokální Excel z prvního batch (SheetJS)
    exportBatchCSV(batches[0].id);
}

// Export všech dat (Pro+) – jen vaše data
function exportAllExcel() {
    if (!checkFeatureAccess('export_all')) return;
    fetchWithAuthAndDownload('/api/agent/export-all', 'export_vse.xlsx');
}

// Automaticky načíst data při startu: bez přihlášení defaultně Serverová/Cloudová (free trial), s přihlášením Z Agenta
document.addEventListener('DOMContentLoaded', function() {
    try {
        loadSiteSettings();
        var im = document.getElementById('info-modal');
        if (im) im.addEventListener('click', function(e) { if (e.target === this) hideInfoModal(); });
        var hm = document.getElementById('help-modal');
        if (hm) hm.addEventListener('click', function(e) { if (e.target === this) hideHelpModal(); });
        var lm = document.getElementById('login-modal');
        if (lm) lm.addEventListener('click', function(e) { if (e.target === this) hideLoginModal(); });
        updateLoggedInUI();
        if (typeof refreshFreeQuota === 'function') refreshFreeQuota();
        // Jednorázový přihlašovací odkaz z agenta (?login_token=xxx) – automatické přihlášení
        var params = new URLSearchParams(window.location.search);
        var loginToken = params.get('login_token');
        if (loginToken) {
            history.replaceState(null, '', window.location.pathname || '/');
            (async function() {
                try {
                    var resp = await fetch('/api/auth/session-from-token?token=' + encodeURIComponent(loginToken));
                    var data = await resp.json().catch(function() { return {}; });
                    if (data.success) {
                        setStoredUser({
                            api_key: data.api_key,
                            email: data.email,
                            user_name: data.user_name,
                            tier: data.tier !== undefined ? data.tier : 0,
                            tier_name: data.tier_name || 'Free'
                        });
                        updateLoggedInUI();
                        setMode('agent');
                        loadAgentResults();
                    } else {
                        if (data.error && resp.status !== 401) {
                            alert(data.error || 'Přihlášení z odkazu se nezdařilo.');
                        }
                    }
                } catch (e) {
                    console.error('login_token error:', e);
                }
            })();
            return;
        }
        var user = getStoredUser();
        if (user) {
            setMode('agent');
            loadAgentResults();
        } else {
            setMode('local');
        }
        var testEl = document.getElementById('script-ok-test');
        if (testEl) testEl.textContent = 'Script OK';
    } catch (e) {
        console.error('Startup error:', e);
        if (window.onerror) window.onerror(e.message, e.filename, e.lineno, e.colno, e);
    }
});
</script>
{% if bootstrap_user %}
<script>
(function(){
  var u = {{ bootstrap_user | tojson }};
  if (u && u.api_key) {
    setStoredUser({ api_key: u.api_key, email: u.email || '', user_name: u.user_name || '', tier_name: u.tier_name || 'Free', tier: (u.tier !== undefined ? u.tier : 0) });
    setMode('agent');
    loadAgentResults();
  }
})();
</script>
{% endif %}
    <div id="cookie-bar-app" class="cookie-bar-app" style="display:none;">
        <p>Používáme pouze technické cookies. <a href="/gdpr" style="color:#93c5fd;">Více v GDPR</a>.</p>
        <button type="button" id="cookie-bar-app-btn" style="flex-shrink:0;padding:6px 14px;border-radius:6px;border:none;background:#1e5a8a;color:white;cursor:pointer;font-size:0.9em;">Rozumím</button>
    </div>
    <style>.cookie-bar-app{position:fixed;bottom:0;left:0;right:0;background:#1f2937;color:#e5e7eb;padding:10px 16px;display:flex;align-items:center;justify-content:center;gap:12px;flex-wrap:wrap;z-index:9999;font-size:0.8em;box-shadow:0 -2px 8px rgba(0,0,0,0.2);}.cookie-bar-app a{color:#93c5fd;}</style>
    <script>(function(){if(localStorage.getItem("cookie_consent")==="1")return;var b=document.getElementById("cookie-bar-app");if(b)b.style.display="flex";var btn=document.getElementById("cookie-bar-app-btn");if(btn)btn.onclick=function(){localStorage.setItem("cookie_consent","1");b.style.display="none";};})();</script>
</body>
</html>
'''

# =============================================================================
# BACKEND - ANALÝZA PDF (z v25)
# =============================================================================

def check_pdfa_version(content):
    """Zjistí verzi PDF/A, verzi PDF (např. 1.7) a úroveň shody (3a, 3b, 3u, 3y).
    Vrací (part, status, pdf_version, conformance).
    pdf_version = např. '1.7', conformance = 'a'|'b'|'u'|'y'|'' (prázdné pokud neznámé).
    """
    pdf_version = ''
    conformance = ''
    try:
        # Verze PDF z hlavičky: %PDF-1.7 nebo %PDF-1.6
        pdf_header = re.search(rb'%PDF-(\d+\.\d+)', content[:100])
        if pdf_header:
            pdf_version = pdf_header.group(1).decode('ascii')
    except Exception:
        pass

    try:
        # Úroveň shody PDF/A z XMP: pdfaid:conformance="B" nebo conformance='A'
        conf_match = re.search(rb"pdfaid:conformance=['\"]?([ABUYabuy])['\"]?", content, re.IGNORECASE)
        if conf_match:
            conformance = conf_match.group(1).decode('ascii').lower()
        # Nebo z textu: PDF/A-3b, PDF/A-3a, PDF/A-3u, PDF/A-3y
        if not conformance:
            for level in [b'PDF/A-3y', b'PDF/A-3u', b'PDF/A-3b', b'PDF/A-3a']:
                if level in content:
                    conformance = level.decode('ascii')[-1].lower()  # y, u, b, a
                    break
    except Exception:
        pass

    try:
        # Část PDF/A (1, 2, 3) – XMP nebo text
        patterns = [
            (rb"pdfaid:part=['\"]?3", 3),
            (rb'pdfaid:part>3<', 3),
            (rb"pdfaid:part=['\"]?2", 2),
            (rb'pdfaid:part>2<', 2),
            (rb"pdfaid:part=['\"]?1", 1),
            (rb'pdfaid:part>1<', 1),
        ]
        for pattern, version in patterns:
            if re.search(pattern, content, re.IGNORECASE):
                status = 'OK' if version == 3 else 'FAIL'
                return version, status, pdf_version, conformance
        if b'PDF/A-3' in content:
            return 3, 'OK', pdf_version, conformance
        if b'PDF/A-2' in content:
            return 2, 'FAIL', pdf_version, conformance
        if b'PDF/A-1' in content:
            return 1, 'FAIL', pdf_version, conformance
        return None, 'FAIL', pdf_version, conformance
    except Exception:
        return None, 'FAIL', pdf_version, conformance


def _extract_tsa_issuer_from_pkcs7(pkcs7, tsa_oid):
    """Z PKCS7 (obsahující RFC3161 timestamp) vybere první CN za TSTInfo OID jako jméno TSA. Vrací řetězec nebo '—'.
    Pro TSA issuer se nepoužívá filtr ca_keywords – chceme zobrazit přesně název TSA (např. PostSignum TSA 4)."""
    try:
        idx = pkcs7.find(tsa_oid)
        if idx < 0:
            return '—'
        tail_hex = pkcs7[idx:].hex()
        found = []
        for typ in ['0c', '13', '1e']:
            for length in range(5, 80):
                hex_len = format(length, '02x')
                pattern = f'0603550403{typ}{hex_len}([0-9a-f]{{{length*2}}})'
                for m in re.finditer(pattern, tail_hex, re.I):
                    try:
                        raw = bytes.fromhex(m.group(1))
                        cn = raw.decode('utf-16-be', errors='ignore') if typ == '1e' else raw.decode('utf-8', errors='ignore')
                        if len(cn) > 2:
                            found.append((m.start(), cn))
                    except Exception:
                        pass
        if found:
            found.sort(key=lambda x: x[0])
            return found[0][1].strip() or '—'
    except Exception:
        pass
    return '—'


CA_KEYWORDS = [
    'postsignum', 'root', 'qca', 'tsa', 'tsu', 'ocsp', 'acaeid',
    'qualified ca', 'i.ca', 'eidentity', 'issř', 'aca ', 'certificate'
]


def _decode_asn1_string(typ, hex_val):
    raw = bytes.fromhex(hex_val)
    if typ == '1e':
        return raw.decode('utf-16-be', errors='ignore')
    return raw.decode('utf-8', errors='ignore')


def _extract_oid_strings(pkcs7_hex, oid_hex, allow_othername_wrap=False):
    """Najde řetězce za OID (UTF8/Printable/BMP, vč. long-form délky 0x81).

    allow_othername_wrap: u SAN OtherName (např. description 2.5.4.13) může být
    mezi OID a řetězcem kontextový wrapper a0XX.
    """
    found = []
    wrap = r'(?:a0[0-9a-f]{2})?' if allow_othername_wrap else ''
    for typ in ('0c', '13', '1e'):
        for m in re.finditer(oid_hex + wrap + typ + r'81([0-9a-f]{2})', pkcs7_hex, re.I):
            length = int(m.group(1), 16)
            start = m.end()
            data = pkcs7_hex[start:start + length * 2]
            if len(data) != length * 2:
                continue
            try:
                found.append((m.start(), _decode_asn1_string(typ, data)))
            except Exception:
                pass
        for length in range(1, 200):
            hex_len = format(length, '02x')
            pat = oid_hex + wrap + typ + hex_len + f'([0-9a-f]{{{length * 2}}})'
            for m in re.finditer(pat, pkcs7_hex, re.I):
                try:
                    found.append((m.start(), _decode_asn1_string(typ, m.group(1))))
                except Exception:
                    pass
    found.sort(key=lambda x: x[0])
    out, seen = [], set()
    for pos, t in found:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _parse_auth_from_description(text):
    """Z SAN description: číslo autorizace, rozsah, typ textu."""
    if not text:
        return None, None, None
    num = None
    m = re.search(r'č[ií]slo\s+autorizace:\s*(\d{4,7})', text, re.I)
    if m:
        num = m.group(1)
    scope = None
    m2 = re.search(r'rozsah\s+autorizace:\s*([a-z0-9]+)', text, re.I)
    if m2:
        scope = m2.group(1)
    auth_type = None
    m3 = re.match(r'\s*([^,]+)', text)
    if m3:
        auth_type = m3.group(1).strip() or None
    return num, scope, auth_type


def _fold_czech(s):
    return (
        (s or '').lower()
        .replace('ě', 'e').replace('š', 's').replace('č', 'c').replace('ř', 'r')
        .replace('ž', 'z').replace('ý', 'y').replace('á', 'a').replace('í', 'i')
        .replace('é', 'e').replace('ú', 'u').replace('ů', 'u')
    )


def _infer_chamber_type(org_texts, san_texts, number):
    """ČKA / ČKAIT / ČKZ z O a SAN; délka čísla jen fallback."""
    blob = _fold_czech(' '.join([*(org_texts or []), *(san_texts or [])]))
    if any(k in blob for k in ('zememer', 'ckz', 'komora zememer')):
        return 'ČKZ'
    if 'architekt' in blob or 'komora architekt' in blob:
        return 'ČKA'
    if 'ckait' in blob:
        return 'ČKAIT'
    if 'autorizovany inzenyr' in blob and 'zememer' not in blob:
        return 'ČKAIT'
    if number and re.match(r'^\d{4,7}$', number):
        return 'ČKAIT' if len(number) >= 6 else 'ČKA'
    return None


def format_authorization_display(signature_type, ckait_number):
    """Složí text sloupce Autorizace, např. 'ČKZ 2920'."""
    num = (ckait_number or '').strip()
    if not num or num == '—':
        return '—'
    st = (signature_type or '').strip()
    if st:
        return f'{st} {num}'
    return num


def _parse_verification_number(location_text):
    if not location_text:
        return '—'
    m = re.search(r'č[ií]slo\s+ov[eě][rř]en[ií]:\s*([\d./]+)', str(location_text), re.I)
    if m:
        return m.group(1).strip()
    return '—'


def _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=None):
    """Vyplní signer, ckait, tsa, signature_type, ckait_source, auth_scope z PKCS7."""
    if not pkcs7 or len(pkcs7) < 50:
        return
    try:
        pkcs7_hex = pkcs7.hex()
        tsa_oid = bytes.fromhex('060b2a864886f70d010910020e')
        if tsa_oid in pkcs7:
            sig_info['tsa'] = 'TSA'
            sig_info['timestamp_valid'] = True
            sig_info['tsa_issuer'] = _extract_tsa_issuer_from_pkcs7(pkcs7, tsa_oid)
        elif m_date:
            sig_info['tsa'] = 'LOCAL'
            sig_info['timestamp_valid'] = False

        sig_info.setdefault('ckait_source', None)
        sig_info.setdefault('auth_scope', None)
        sig_info.setdefault('verification_number', sig_info.get('verification_number', '—'))

        for length in (7, 6, 5, 4):
            if sig_info.get('ckait', '—') != '—':
                break
            hex_len = format(length, '02x')
            ou_pattern = f'060355040b(?:0c|13){hex_len}([0-9a-f]{{{length * 2}}})'
            ou_match = re.search(ou_pattern, pkcs7_hex, re.I)
            if ou_match:
                try:
                    value = bytes.fromhex(ou_match.group(1)).decode('utf-8', errors='ignore')
                    if re.match(rf'^\d{{{length}}}$', value):
                        sig_info['ckait'] = value
                        sig_info['ckait_source'] = 'subject_ou'
                except Exception:
                    pass

        org_texts = _extract_oid_strings(pkcs7_hex, '060355040a')
        san_descs = _extract_oid_strings(pkcs7_hex, '060355040d', allow_othername_wrap=True)
        san_auth_texts = []
        for desc in san_descs:
            if 'autoriz' in desc.lower() or 'cislo autorizace' in _fold_czech(desc):
                san_auth_texts.append(desc)
                num, scope, auth_type = _parse_auth_from_description(desc)
                if sig_info.get('ckait', '—') == '—' and num:
                    sig_info['ckait'] = num
                    sig_info['ckait_source'] = 'san_description'
                if scope and not sig_info.get('auth_scope'):
                    sig_info['auth_scope'] = scope
                if auth_type and not sig_info.get('auth_type'):
                    sig_info['auth_type'] = auth_type

        chamber = _infer_chamber_type(org_texts, san_auth_texts or san_descs, sig_info.get('ckait'))
        if chamber:
            sig_info['signature_type'] = chamber

        found_cns = []
        for typ in ['0c', '13', '1e']:
            for length in range(5, 80):
                hex_len = format(length, '02x')
                pattern = f'0603550403{typ}{hex_len}([0-9a-f]{{{length * 2}}})'
                for cn_match in re.finditer(pattern, pkcs7_hex, re.I):
                    try:
                        raw_bytes = bytes.fromhex(cn_match.group(1))
                        cn = raw_bytes.decode('utf-16-be', errors='ignore') if typ == '1e' else raw_bytes.decode('utf-8', errors='ignore')
                        if len(cn) > 3:
                            is_ca = any(kw in cn.lower() for kw in CA_KEYWORDS)
                            has_space = ' ' in cn
                            found_cns.append({'name': cn, 'is_ca': is_ca, 'has_space': has_space, 'position': cn_match.start()})
                    except Exception:
                        pass
        best_cn = None
        for cn_info in sorted(found_cns, key=lambda x: (x['is_ca'], not x['has_space'], x['position'])):
            if not cn_info['is_ca']:
                best_cn = cn_info['name']
                break
        if best_cn:
            sig_info['signer'] = best_cn
        if sig_info.get('type') == 'DOCUMENT_TIMESTAMP':
            sig_info['valid'] = (sig_info.get('tsa_issuer', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        else:
            sig_info['valid'] = (sig_info.get('signer', '—') != '—' and sig_info.get('ckait', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
    except Exception:
        pass


def extract_signatures_via_reader(reader):
    """
    Extrahuje všechny podpisy ze struktury PDF (pypdf). Nezávisí na velikosti souboru – čte jen relevantní objekty.
    Vrací seznam dictů ve stejném formátu jako extract_all_signatures.
    """
    signatures = []
    try:
        catalog = getattr(reader, 'trailer', None) and reader.trailer.get('/Root') or getattr(reader, 'root_object', None)
        if catalog is None:
            return signatures
        catalog = _resolve_obj(catalog, reader)
        if not catalog or '/AcroForm' not in catalog:
            return signatures
        acro = _resolve_obj(catalog['/AcroForm'], reader)
        if not acro or '/Fields' not in acro:
            return signatures
        fields = acro.get('/Fields') or []
        idx = 0
        for f_ref in fields:
            f = _resolve_obj(f_ref, reader)
            if not f:
                continue
            ft = f.get('/FT')
            if ft is not None and str(ft) != '/Sig':
                continue
            v = f.get('/V')
            if v is None:
                continue
            v_dict = _resolve_obj(v, reader)
            if not v_dict:
                continue
            idx += 1
            sig_info = {
                'index': idx,
                'signer': '—',
                'ckait': '—',
                'tsa': 'NONE',
                'tsa_issuer': '—',
                'date': '—',
                'valid': False,
                'signature_type': None,
                'ckait_source': None,
                'auth_scope': None,
                'verification_number': '—',
                'type': 'SIGNATURE',
                'timestamp_valid': False,
                'certificate_valid': False,
            }
            subfilter = v_dict.get('/SubFilter')
            if subfilter is not None:
                subfilter = str(subfilter).strip()
                if subfilter == 'ETSI.RFC3161':
                    sig_info['type'] = 'DOCUMENT_TIMESTAMP'
                elif subfilter in ('adbe.pkcs7.detached', 'ETSI.CAdES.detached'):
                    sig_info['type'] = 'SIGNATURE'
            m = v_dict.get('/M')
            if m is not None:
                m_str = str(m)
                d_match = re.search(r'D:(\d{14})', m_str)
                if d_match:
                    d = d_match.group(1)
                    sig_info['date'] = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"
            loc = v_dict.get('/Location')
            if loc is not None:
                sig_info['verification_number'] = _parse_verification_number(loc)
            contents_obj = v_dict.get('/Contents')
            if contents_obj is not None:
                pkcs7 = None
                if hasattr(contents_obj, 'get_object'):
                    pkcs7 = contents_obj.get_object()
                elif hasattr(contents_obj, 'original_bytes'):
                    pkcs7 = contents_obj.original_bytes
                if isinstance(pkcs7, (bytes, bytearray)):
                    pkcs7 = bytes(pkcs7)
                    _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date'))
                elif isinstance(contents_obj, (str, bytes)):
                    raw = contents_obj if isinstance(contents_obj, bytes) else contents_obj.encode('latin-1')
                    if len(raw) > 10 and raw[:2] != b'30':
                        try:
                            pkcs7 = bytes.fromhex(raw.decode('ascii', errors='ignore'))
                            _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date'))
                        except Exception:
                            pass
            signatures.append(sig_info)
    except Exception:
        pass
    return signatures


def extract_all_signatures(content):
    """
    Extrahuje VŠECHNY podpisy z PDF.

    STRATEGIE (robustní – synchronizováno s desktop agentem):
    1. PRIMÁRNĚ čte jméno z CN v PKCS7 certifikátu (vždy obsahuje správné jméno)
    2. FALLBACK na /Name pouze pokud CN nenajde platné jméno
    3. Filtruje systémové hodnoty (CA, TSA, OCSP, atd.) a CAD software junk
    4. Podporuje BMPString (UTF-16BE) certifikáty ze starších CA
    """
    signatures = []

    byteranges = list(re.finditer(rb'/ByteRange\s*\[([^\]]+)\]', content))

    CA_KEYWORDS = [
        'postsignum', 'root', 'qca', 'tsa', 'tsu', 'ocsp', 'acaeid',
        'qualified ca', 'i.ca', 'eidentity', 'issř', 'aca ', 'certificate'
    ]

    BAD_NAME_VALUES = [
        'cfg_0', 'default', 'auto', 'a_patt', 'not specified', 'format',
        'x_shbd', '_vykres', 'is_slaboproud', 'ep_x_legenda'
    ]

    for i, br in enumerate(byteranges):
        sig_info = {
            'index': i + 1,
            'signer': '—',
            'ckait': '—',
            'tsa': 'NONE',
            'tsa_issuer': '—',
            'date': '—',
            'valid': False,
            'signature_type': None,
            'ckait_source': None,
            'auth_scope': None,
            'verification_number': '—',
            'timestamp_valid': False,
            'type': 'SIGNATURE',  # DOCUMENT_TIMESTAMP | SIGNATURE
        }

        br_pos = br.start()
        search_start = max(0, br_pos - 25000)
        search_end = min(len(content), br_pos + 50000)
        search_area = content[search_start:search_end]
        prev_end = byteranges[i - 1].end() if i > 0 else 0
        subfilter_window = content[prev_end:min(len(content), br_pos + 500)]

        # /SubFilter – rozlišení Document Timestamp vs. Digitální podpis (neovlivňuje FAIL u razítka)
        subfilter_match = re.search(rb'/SubFilter\s*/([^\s\[\]<>()/]+)', subfilter_window)
        if subfilter_match:
            subfilter_val = subfilter_match.group(1).decode('ascii', errors='ignore').strip()
            if subfilter_val == 'ETSI.RFC3161':
                sig_info['type'] = 'DOCUMENT_TIMESTAMP'
            elif subfilter_val in ('adbe.pkcs7.detached', 'ETSI.CAdES.detached'):
                sig_info['type'] = 'SIGNATURE'

        # /M (datum)
        m_match = re.search(rb'/M\s*\(D:(\d{14})', search_area)
        if m_match:
            d = m_match.group(1).decode('ascii')
            sig_info['date'] = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"

        # /Contents<hex> - PKCS7 data – PRIMÁRNÍ ZDROJ PRO JMÉNO
        contents_match = re.search(rb'/Contents\s*<([0-9a-fA-F]+)>', search_area)
        if contents_match:
            try:
                hex_data = contents_match.group(1).decode('ascii')
                pkcs7 = bytes.fromhex(hex_data)
                loc_match = re.search(rb'/Location\s*\(([^)]*)\)', search_area)
                if loc_match:
                    try:
                        loc_raw = loc_match.group(1)
                        loc_txt = loc_raw.decode('utf-8', errors='ignore')
                        if not loc_txt or '\x00' in loc_txt[:4]:
                            loc_txt = loc_raw.decode('latin-1', errors='ignore')
                        sig_info['verification_number'] = _parse_verification_number(loc_txt)
                    except Exception:
                        pass
                _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date') if m_match else None)
            except Exception:
                pass

        # FALLBACK: /Name (pokud CN nenašel nic)
        if sig_info['signer'] == '—':
            all_names = list(re.finditer(rb'/Name\s*\(([^)]*)\)', search_area))
            best_name = None
            best_score = -100
            for name_match in all_names:
                raw_name = name_match.group(1)
                if raw_name.startswith(b'\xfe\xff'):
                    decoded = raw_name[2:].decode('utf-16-be', errors='ignore')
                    is_utf16 = True
                elif b'\x00' in raw_name[:10]:
                    decoded = raw_name.decode('utf-16-be', errors='ignore')
                    is_utf16 = True
                else:
                    decoded = None
                    for enc in ['utf-8', 'windows-1250', 'latin-1']:
                        try:
                            decoded = raw_name.decode(enc)
                            break
                        except Exception:
                            continue
                    is_utf16 = False
                if not decoded:
                    continue
                decoded = decoded.replace('\n', '').replace('\r', '').strip()
                if decoded.lower() in BAD_NAME_VALUES or len(decoded) < 4:
                    continue
                if '|' in decoded or decoded.startswith('ref_') or decoded.isdigit():
                    continue
                score = 0
                if is_utf16:
                    score += 20
                if ' ' in decoded:
                    score += 15
                if re.match(r'^(Ing\.|Mgr\.|Bc\.|Dr\.|akad\.|arch\.|MUDr\.|JUDr\.)', decoded):
                    score += 10
                score += min(len(decoded), 30) / 5
                score -= abs(name_match.start()) / 10000
                if score > best_score:
                    best_score = score
                    best_name = decoded
            if best_name:
                sig_info['signer'] = best_name

        # Validace: DOCUMENT_TIMESTAMP = platné, pokud máme TSA issuer; SIGNATURE = jméno + číslo autorizace
        if sig_info['type'] == 'DOCUMENT_TIMESTAMP':
            sig_info['valid'] = (sig_info.get('tsa_issuer', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        else:
            sig_info['valid'] = (sig_info['signer'] != '—' and sig_info['ckait'] != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        signatures.append(sig_info)

    return signatures

def check_signature_data(content):
    """Extrahuje informace o podpisech. Dokument je podepsaný, pokud má alespoň jeden objekt typu SIGNATURE s platnými daty."""
    result = {
        'has_signature': False,
        'signer_name': '—',
        'ckait_number': '—',
        'signatures': [],
        'sig_count': 0
    }
    try:
        if b'/Type /Sig' not in content and b'/Type/Sig' not in content:
            return result
        signatures = extract_all_signatures(content)
        result['signatures'] = signatures
        result['sig_count'] = len(signatures)
        # Jen objekty typu SIGNATURE rozhodují o „podepsanosti“; DOCUMENT_TIMESTAMP nikdy nezpůsobí FAIL
        signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
        result['has_signature'] = any(s.get('valid') for s in signature_objs)
        signers = list(dict.fromkeys([s['signer'] for s in signature_objs if s['signer'] != '—']))
        ckaits = list(dict.fromkeys([s['ckait'] for s in signature_objs if s['ckait'] != '—']))
        result['signer_name'] = ', '.join(signers) if signers else '—'
        result['ckait_number'] = ', '.join(ckaits) if ckaits else '—'
        return result
    except:
        return result

def check_timestamp(content):
    """Kontrola časového razítka - TSA vs lokální vs žádné (pro všechny podpisy)"""
    try:
        if b'/Type /Sig' not in content and b'/Type/Sig' not in content:
            return 'NONE'
        
        signatures = extract_all_signatures(content)
        
        if not signatures:
            return 'NONE'
        
        tsas = [s['tsa'] for s in signatures]
        
        # Souhrn: TSA pokud všechny mají TSA, PARTIAL pokud některé, LOCAL/NONE jinak
        if all(t == 'TSA' for t in tsas):
            return 'TSA'
        elif any(t == 'TSA' for t in tsas):
            return 'PARTIAL'  # Některé mají TSA, některé ne
        elif any(t == 'LOCAL' for t in tsas):
            return 'LOCAL'
        else:
            return 'NONE'
    except:
        return 'NONE'


def _resolve_obj(obj, reader):
    """Rozbalí indirect reference na reálný objekt (pypdf)."""
    if obj is None:
        return None
    try:
        if hasattr(obj, 'get_object'):
            return obj.get_object()
        if hasattr(reader, 'get_object') and hasattr(obj, 'indirect_reference'):
            return reader.get_object(obj.indirect_reference)
    except Exception:
        pass
    return obj


def is_pdf_locked_for_issr(reader):
    """
    Hloubková inspekce: zjistí, zda je PDF zamčeno pro ISSŘ (DocMDP Level 1).
    Kontroluje: 1) /Root/Perms/DocMDP, 2) /AcroForm/Fields /Sig: /Lock a /V -> /Reference -> /TransformParams.
    """
    try:
        catalog = reader.trailer.get("/Root") or getattr(reader, "root_object", None)
        if catalog is None:
            return False
        catalog = _resolve_obj(catalog, reader)
        if not catalog:
            return False

        # 1) Root check: /Perms/DocMDP – některá PDF definují zámek jen zde
        if "/Perms" in catalog:
            perms = _resolve_obj(catalog["/Perms"], reader)
            if perms and "/DocMDP" in perms:
                docmdp_ref = _resolve_obj(perms["/DocMDP"], reader)
                if docmdp_ref is not None:
                    # DocMDP ref může být signature reference s /TransformParams
                    params = docmdp_ref.get("/TransformParams")
                    if params is not None:
                        params = _resolve_obj(params, reader)
                        try:
                            if params is not None and params.get("/P") is not None and int(params.get("/P")) == 1:
                                return True
                        except (TypeError, ValueError):
                            pass
                    # nebo přímo /P na objektu
                    try:
                        if docmdp_ref.get("/P") is not None and int(docmdp_ref.get("/P")) == 1:
                            return True
                    except (TypeError, ValueError):
                        pass

        if "/AcroForm" not in catalog:
            return False
        acro = catalog["/AcroForm"]
        acro = _resolve_obj(acro, reader)
        if not acro or "/Fields" not in acro:
            return False
        fields = acro["/Fields"] or []
        for f_ref in fields:
            f = _resolve_obj(f_ref, reader)
            ft = f.get("/FT")
            if not f or (str(ft) if ft is not None else "") != "/Sig":
                continue
            lock = f.get("/Lock")
            if lock is not None:
                lock = _resolve_obj(lock, reader)
                try:
                    if lock is not None and lock.get("/P") is not None and int(lock.get("/P")) == 1:
                        return True
                except (TypeError, ValueError):
                    pass
            v = f.get("/V")
            if v is None:
                continue
            v_dict = _resolve_obj(v, reader)
            if not v_dict or "/Reference" not in v_dict:
                continue
            refs = v_dict.get("/Reference") or []
            for r_ref in refs:
                r_obj = _resolve_obj(r_ref, reader)
                if not r_obj:
                    continue
                tp = r_obj.get("/TransformParams")
                if tp is None:
                    continue
                params = _resolve_obj(tp, reader)
                try:
                    if params is not None and params.get("/P") is not None and int(params.get("/P")) == 1:
                        return True
                except (TypeError, ValueError):
                    pass
        return False
    except Exception:
        return False


def detect_docmdp_lock_via_reader(reader):
    """Detekce DocMDP přes strukturu PDF. Vrací {'locked': bool, 'level': int|None}."""
    try:
        if is_pdf_locked_for_issr(reader):
            return {'locked': True, 'level': 1}
        return {'locked': False, 'level': None}
    except Exception:
        return {'locked': False, 'level': None}


def detect_docmdp_lock(content):
    """
    Byte-scan fallback: prohledá min. 10 kB od každého výskytu /DocMDP.
    Vrací {'locked': bool, 'level': int|None}. Level 1 = nekompatibilní s ISSŘ.
    """
    try:
        if not content or b'/DocMDP' not in content:
            return {'locked': False, 'level': None}
        window_size = 10 * 1024  # 10 kB od každého /DocMDP
        start = 0
        while True:
            idx = content.find(b'/DocMDP', start)
            if idx < 0:
                break
            window = content[idx:idx + window_size]
            m1 = re.search(rb'/P\s+1(?:\s|>|\))', window)
            m2 = re.search(rb'/P\s+2(?:\s|>|\))', window)
            m3 = re.search(rb'/P\s+3(?:\s|>|\))', window)
            if m1 and (not m2 or m1.start() < m2.start()) and (not m3 or m1.start() < m3.start()):
                return {'locked': True, 'level': 1}
            if m2:
                return {'locked': False, 'level': 2}
            if m3:
                return {'locked': False, 'level': 3}
            start = idx + 1
        return {'locked': False, 'level': None}
    except Exception:
        return {'locked': False, 'level': None}


def analyze_pdf(content):
    """Kompletní analýza. Status podpisu vychází pouze z objektů typu SIGNATURE (ne z DOCUMENT_TIMESTAMP)."""
    pdfa_version, pdfa_status, pdf_version, pdfa_conformance = check_pdfa_version(content)
    sig_data = check_signature_data(content)
    tsa = check_timestamp(content)
    signature_objs = [s for s in sig_data.get('signatures', []) if s.get('type') == 'SIGNATURE']
    if sig_data['has_signature'] and signature_objs:
        all_have_ckait = all(s['ckait'] != '—' for s in signature_objs)
        all_have_name = all(s['signer'] != '—' for s in signature_objs)
        sig_status = 'OK' if (all_have_ckait and all_have_name) else 'PARTIAL'
    elif sig_data['has_signature']:
        sig_status = 'PARTIAL'
    else:
        sig_status = 'FAIL'
    
    # Úroveň shody jako text: A-3b, A-3a, A-3, atd.
    pdfa_level = ''
    if pdfa_version == 3 and pdfa_conformance:
        pdfa_level = f'A-3{pdfa_conformance}'
    elif pdfa_version:
        pdfa_level = f'A-{pdfa_version}'
    docmdp = detect_docmdp_lock(content)
    return {
        'pdfaVersion': pdfa_version,
        'pdfaStatus': pdfa_status,
        'pdfVersion': pdf_version or None,
        'pdfaConformance': pdfa_conformance or None,
        'pdfaLevel': pdfa_level or None,
        'sig': sig_status,
        'signer': sig_data['signer_name'],
        'ckait': (
            ', '.join(dict.fromkeys([
                format_authorization_display(s.get('signature_type'), s.get('ckait'))
                for s in signature_objs if s.get('ckait', '—') != '—'
            ])) or '—'
        ),
        'tsa': tsa,
        'sig_count': sig_data.get('sig_count', 0),
        'signatures': sig_data.get('signatures', []),
        'docmdp_level': docmdp['level'],
        'issr_compatible': not docmdp['locked'],
    }


def _enrich_signatures_tsa_qualified(result):
    """Doplní u každého podpisu tsa_qualified a zobrazovací jméno (Podpis vs. Časové razítko dokumentu)."""
    if not result or not isinstance(result.get('signatures'), list):
        return
    for sig in result['signatures']:
        tsa_issuer = sig.get('tsa_issuer') or '—'
        sig['tsa_qualified'] = is_tsa_issuer_qualified(tsa_issuer) if tsa_issuer and tsa_issuer != '—' else False
        # Zobrazovací jméno pro dashboard: razítko vs. podpis
        if sig.get('type') == 'DOCUMENT_TIMESTAMP':
            sig['name'] = 'Časové razítko dokumentu (' + (tsa_issuer if tsa_issuer != '—' else '—') + ')'
        else:
            sig['name'] = sig.get('signer', '—')


def _get_pdfa_details(content):
    """Doplňková web metadata: verze PDF a úroveň PDF/A."""
    pdf_version = ''
    conformance = ''
    try:
        pdf_header = re.search(rb'%PDF-(\d+\.\d+)', content[:100])
        if pdf_header:
            pdf_version = pdf_header.group(1).decode('ascii')
    except Exception:
        pass
    try:
        conf_match = re.search(rb"pdfaid:conformance=['\"]?([ABUYabuy])['\"]?", content, re.IGNORECASE)
        if conf_match:
            conformance = conf_match.group(1).decode('ascii').lower()
        if not conformance:
            for level in (b'PDF/A-3y', b'PDF/A-3u', b'PDF/A-3b', b'PDF/A-3a'):
                if level in content:
                    conformance = level.decode('ascii')[-1].lower()
                    break
    except Exception:
        pass
    try:
        pdfa_info = check_pdfa_version(content)
        if isinstance(pdfa_info, tuple) and pdfa_info:
            part = pdfa_info[0]
        else:
            part = None
    except Exception:
        part = None
    if part == 3 and conformance:
        pdfa_level = f'A-3{conformance}'
    elif part:
        pdfa_level = f'A-{part}'
    else:
        pdfa_level = None
    return {
        'pdfVersion': pdf_version or None,
        'pdfaConformance': conformance or None,
        'pdfaLevel': pdfa_level,
    }


def _flatten_shared_result(wrapped, content, fallback_name='upload.pdf'):
    """Převede wrapped výstup sdíleného engine na plochý tvar očekávaný web UI."""
    if not isinstance(wrapped, dict) or not wrapped.get('success'):
        return {
            'name': fallback_name,
            'pdfaVersion': None,
            'pdfaStatus': 'FAIL',
            'pdfVersion': None,
            'pdfaConformance': None,
            'pdfaLevel': None,
            'sig': 'FAIL',
            'signer': '—',
            'ckait': '—',
            'tsa': 'NONE',
            'issr_compatible': True,
            'error': (wrapped or {}).get('error', 'Analyzer error')
        }
    details = _get_pdfa_details(content)
    results = wrapped.get('results', {})
    signatures = (results.get('signatures') or []) if isinstance(results, dict) else []
    signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
    signer = ', '.join(dict.fromkeys([s.get('signer', '—') for s in signature_objs if s.get('signer', '—') != '—'])) or '—'
    ckait = ', '.join(dict.fromkeys([
        format_authorization_display(s.get('signature_type'), s.get('ckait_number') or s.get('ckait'))
        for s in signature_objs
        if (s.get('ckait_number') or s.get('ckait') or '—') != '—'
    ])) or '—'
    damaged = any(s.get('integrity_ok') is False for s in signature_objs)
    if damaged:
        sig = 'DAMAGED'
    elif signature_objs:
        sig = 'OK' if all(
            s.get('signer', '—') != '—' and (s.get('ckait_number') or s.get('ckait') or '—') != '—'
            for s in signature_objs
        ) else 'PARTIAL'
    else:
        sig = 'PARTIAL' if signatures else 'FAIL'
    timestamp_objs = [s for s in signatures if s.get('type') == 'DOCUMENT_TIMESTAMP']
    if signature_objs:
        if all(s.get('timestamp_valid') for s in signature_objs):
            tsa = 'TSA'
        elif any(s.get('timestamp_valid') for s in signature_objs):
            tsa = 'PARTIAL'
        elif any((s.get('date') or '—') != '—' for s in signature_objs):
            tsa = 'LOCAL'
        else:
            tsa = 'NONE'
    else:
        tsa = 'NONE'
    orphan_ts = bool(results.get('orphan_document_timestamp')) if isinstance(results, dict) else False
    warnings = list(results.get('warnings') or []) if isinstance(results, dict) else []
    out_signatures = []
    for i, s in enumerate(signatures, 1):
        sig_type = s.get('type', 'SIGNATURE')
        tsa_issuer = s.get('tsa_issuer', '—')
        out_signatures.append({
            'index': s.get('index', i),
            'type': sig_type,
            'valid': s.get('valid', False),
            'signature_type': s.get('signature_type'),
            'ckait_source': s.get('ckait_source'),
            'verification_number': s.get('verification_number', '—'),
            'auth_scope': s.get('auth_scope'),
            'signer': s.get('signer', '—'),
            'ckait': format_authorization_display(s.get('signature_type'), s.get('ckait_number') or s.get('ckait')),
            'ckait_number': s.get('ckait_number') or s.get('ckait') or '—',
            'date': s.get('date', '—'),
            'tsa': 'TSA' if s.get('timestamp_valid') else ('LOCAL' if (s.get('date') or '—') != '—' else 'NONE'),
            'tsa_issuer': tsa_issuer,
            'timestamp_valid': s.get('timestamp_valid', False),
            'integrity_ok': s.get('integrity_ok'),
            'certificate_valid': s.get('certificate_valid', False),
            'tsa_qualified': is_tsa_issuer_qualified(tsa_issuer) if tsa_issuer and tsa_issuer != '—' else False,
            'name': ('Časové razítko dokumentu (' + (tsa_issuer if tsa_issuer != '—' else '—') + ')') if sig_type == 'DOCUMENT_TIMESTAMP' else s.get('signer', '—')
        })
    # pdfaVersion převzít z exact_version, pokud existuje
    exact_version = ((results.get('pdf_format') or {}).get('exact_version') or '') if isinstance(results, dict) else ''
    m = re.search(r'PDF/A-(\d)', str(exact_version))
    pdfa_version = int(m.group(1)) if m else None
    return {
        'name': wrapped.get('file_name', fallback_name),
        'pdfaVersion': pdfa_version,
        'pdfaStatus': 'OK' if pdfa_version == 3 else 'FAIL',
        'pdfVersion': details.get('pdfVersion'),
        'pdfaConformance': details.get('pdfaConformance'),
        'pdfaLevel': details.get('pdfaLevel'),
        'sig': sig,
        'signer': signer,
        'ckait': ckait,
        'tsa': tsa,
        'sig_count': len(signature_objs),
        'timestamp_count': len(timestamp_objs),
        'signatures': out_signatures,
        'orphan_document_timestamp': orphan_ts,
        'warnings': warnings,
        'docmdp_level': results.get('docmdp_level'),
        'issr_compatible': results.get('issr_compatible', True),
    }


def analyze_pdf_from_content(content):
    """Analýza PDF z bajtů přes sdílený desktop engine + web adaptér."""
    try:
        import tempfile
        from desktop_agent import pdf_checker as shared_engine
        try:
            from desktop_agent.tsa_registry import is_tsa_issuer_qualified as _q
            shared_engine.is_tsa_issuer_qualified = _q
        except Exception:
            pass
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            wrapped = shared_engine.analyze_pdf_file(tmp_path)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return _flatten_shared_result(wrapped, content, fallback_name='upload.pdf')
    except Exception as e:
        return {'name': 'upload.pdf', 'pdfaVersion': None, 'pdfaStatus': 'FAIL', 'pdfVersion': None, 'pdfaConformance': None, 'pdfaLevel': None, 'sig': 'FAIL', 'signer': '—', 'ckait': '—', 'tsa': 'NONE', 'issr_compatible': True, 'error': str(e)}


def analyze_pdf_file(filepath):
    """Analýza souboru z disku přes sdílený desktop engine + web adaptér."""
    try:
        from desktop_agent import pdf_checker as shared_engine
        try:
            from desktop_agent.tsa_registry import is_tsa_issuer_qualified as _q
            shared_engine.is_tsa_issuer_qualified = _q
        except Exception:
            pass
        wrapped = shared_engine.analyze_pdf_file(filepath)
        with open(filepath, 'rb') as f:
            content = f.read()
        out = _flatten_shared_result(wrapped, content, fallback_name=os.path.basename(filepath))
        out['name'] = os.path.basename(filepath)
        return out
    except Exception as e:
        return {'name': os.path.basename(filepath), 'pdfaVersion': None, 'pdfaStatus': 'FAIL', 'pdfVersion': None, 'pdfaConformance': None, 'pdfaLevel': None, 'sig': 'FAIL', 'signer': '—', 'ckait': '—', 'tsa': 'NONE', 'issr_compatible': True, 'error': str(e)}

def count_pdfs_in_folder(folder_path):
    """Spočítá PDF"""
    count = 0
    for root, dirs, files in os.walk(folder_path):
        count += sum(1 for f in files if f.lower().endswith('.pdf'))
    return count

# =============================================================================
# FLASK ROUTES
# =============================================================================

@app.route('/')
def index():
    """Landing page DokuCheck – produkce: landing_preview (varianta H). Texty a promo z global_settings. FAQ dynamicky z tabulky faq."""
    db = Database()
    try:
        db.log_page_visit(request.remote_addr or request.headers.get('X-Forwarded-For', ''), '/')
    except Exception:
        pass
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    settings['preview_variant'] = 'h'
    settings['show_variant_switcher'] = False
    return render_template('landing_preview.html', **settings)


def _landing_nahled_settings():
    """Stejná data jako pro produkční ``/`` (settings + FAQ)."""
    db = Database()
    st = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        st['faq_list'] = db.get_all_faq()
    except Exception:
        st['faq_list'] = []
    return st


@app.route('/nahled')
def landing_nahled_hub():
    """Přehled variant hlavní stránky pro výběr před změnou produkční šablony."""
    return render_template(
        'landing_nahled_hub.html',
        web_version=WEB_VERSION,
        web_build=WEB_BUILD,
    )


@app.route('/nahled/varianta-a')
def landing_nahled_varianta_a():
    """Varianta A: současný redesign (landing_v3.html)."""
    return render_template('landing_v3.html', **_landing_nahled_settings())


@app.route('/nahled/varianta-b')
def landing_nahled_varianta_b():
    """Varianta B: klasický vzhled (landing_v3_backup.html)."""
    return render_template('landing_v3_backup.html', **_landing_nahled_settings())


@app.route('/nahled/varianta-c')
def landing_nahled_varianta_c():
    """Varianta C: náhled draft (landing_v3_draft.html)."""
    return render_template('landing_v3_draft.html', **_landing_nahled_settings())


@app.route('/landing-draft')
def landing_draft():
    """Náhled landingu podle designového promptu (hero, navbar, ceník). Ostrý web zůstává na ``/``."""
    db = Database()
    try:
        db.log_page_visit(request.remote_addr or request.headers.get('X-Forwarded-For', ''), '/landing-draft')
    except Exception:
        pass
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    return render_template('landing_v3_draft.html', **settings)


@app.route('/landing-preview')
def landing_preview():
    """Náhled 5 vizuálních variant landingu (A–E). Pouze pro výběr vzhledu, stejná data jako landing."""
    db = Database()
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    v = request.args.get('v', 'a').lower()
    if v not in 'abcdefghijklmnop':
        v = 'a'
    settings['preview_variant'] = v
    return render_template('landing_preview.html', **settings)


@app.route('/design-a')
def design_a():
    """Landing page – design varianta A (Gradient Glass)."""
    db = Database()
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    return render_template('landing_design_a.html', **settings)


@app.route('/design-b')
def design_b():
    """Landing page – design varianta B (Clean Minimal)."""
    db = Database()
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    return render_template('landing_design_b.html', **settings)


@app.route('/design-c')
def design_c():
    """Landing page – design varianta C (Bold Cards)."""
    db = Database()
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    try:
        settings['faq_list'] = db.get_all_faq()
    except Exception:
        settings['faq_list'] = []
    return render_template('landing_design_c.html', **settings)


@app.route('/vop')
def vop():
    """Všeobecné obchodní podmínky. Obsah z global_settings (legal_vop_html) nebo výchozí šablona."""
    db = Database()
    custom_content = db.get_global_setting('legal_vop_html', '') or ''
    return render_template('vop.html', custom_content=custom_content)


@app.route('/gdpr')
def gdpr():
    """Ochrana osobních údajů (GDPR). Obsah z global_settings (legal_gdpr_html) nebo výchozí šablona."""
    db = Database()
    custom_content = db.get_global_setting('legal_gdpr_html', '') or ''
    return render_template('gdpr.html', custom_content=custom_content)


# ========== TESTOVACÍ LANDING PAGE (sandbox designu – bez zásahu do produkce) ==========
@app.route('/lp/v1')
def lp_v1():
    """Vizuální prototyp landing V1 – minimal clean."""
    return render_template('lp_v1.html', lp_version=1)


@app.route('/lp/v2')
def lp_v2():
    """Vizuální prototyp landing V2 – vizuálně bohatší."""
    return render_template('lp_v2.html', lp_version=2)


@app.route('/lp/v3')
def lp_v3():
    """Vizuální prototyp landing V3 – tech / dashboard style."""
    return render_template('lp_v3.html', lp_version=3)


@app.route('/auth/from-agent-token')
def auth_from_agent_token():
    """
    Přihlášení z Agenta: jednorázový token z URL přihlásí uživatele (session)
    a přesměruje do webové aplikace (/app) – kontrola PDF, výsledky, kontext.
    Bezpečnost: při chybějícím/neplatném tokenu se stará session vymaže,
    aby se uživatel nepřihlásil pod cizím účtem (např. po trial pouze trial).
    """
    token = request.args.get('login_token', '').strip()
    if not token:
        session.pop('portal_user', None)
        return redirect(url_for('app_main'))
    api_key, license_info = consume_one_time_token(token)
    if not api_key or not license_info:
        session.pop('portal_user', None)
        return redirect(url_for('app_main'))
    session.pop('portal_user', None)
    session['portal_user'] = {
        'api_key': api_key,
        'email': license_info.get('email'),
        'user_name': license_info.get('user_name'),
        'tier_name': license_info.get('tier_name'),
        'tier': license_info.get('license_tier', 0),
    }
    session.permanent = True
    return redirect(url_for('app_main'))


@app.route('/app/logout', methods=['POST'])
def app_logout():
    """Odhlášení z online checku – smaže portal_user ze session, aby se po F5 neobnovilo přihlášení."""
    session.pop('portal_user', None)
    return jsonify({'ok': True})


@app.route('/app')
def app_main():
    """Hlavní aplikace – kontrola PDF (původní UI). Po přihlášení z agenta (token) se předá bootstrap_user pro auto-load."""
    bootstrap_user = session.get('portal_user')
    web_version = (WEB_VERSION or "").strip() or "n/a"
    web_build = str(WEB_BUILD) if WEB_BUILD is not None else "n/a"
    agent_version = (AGENT_VERSION_DISPLAY or "").strip() or "n/a"
    agent_build = str(AGENT_BUILD_ID) if AGENT_BUILD_ID is not None else "n/a"
    try:
        from settings_loader import load_settings_for_views
        db = Database()
        settings = load_settings_for_views(db)
        footer_disclaimer = settings.get("footer_disclaimer", "Výsledky mají informativní charakter a nenahrazují Portál stavebníka. Autor neručí za správnost.")
        provider_name = settings.get("provider_name", "Ing. Martin Cieślar")
        provider_address = settings.get("provider_address", "Porubská 1, 742 83 Klimkovice – Václavovice")
        provider_ico = settings.get("provider_ico", "04830661")
        provider_legal_note = settings.get("provider_legal_note", "Fyzická osoba zapsaná v živnostenském rejstříku od 22. 2. 2016.")
        contact_email = settings.get("contact_email", "")
        app_legal_notice = settings.get("app_legal_notice", "Výsledky kontroly mají pouze informativní charakter a nenahrazují Portál stavebníka.")
    except Exception:
        footer_disclaimer = "Výsledky mají informativní charakter a nenahrazují Portál stavebníka. Autor neručí za správnost."
        provider_name = "Ing. Martin Cieślar"
        provider_address = "Porubská 1, 742 83 Klimkovice – Václavovice"
        provider_ico = "04830661"
        provider_legal_note = "Fyzická osoba zapsaná v živnostenském rejstříku od 22. 2. 2016."
        contact_email = ""
        app_legal_notice = "Výsledky kontroly mají pouze informativní charakter a nenahrazují Portál stavebníka."
    return render_template_string(
        HTML_TEMPLATE,
        bootstrap_user=bootstrap_user,
        footer_disclaimer=footer_disclaimer,
        provider_name=provider_name,
        provider_address=provider_address,
        provider_ico=provider_ico,
        provider_legal_note=provider_legal_note,
        contact_email=contact_email,
        app_legal_notice=app_legal_notice,
        web_version=web_version,
        web_build=web_build,
        agent_version=agent_version,
        agent_build=agent_build,
    )


@app.route('/download/agent')
def download_agent():
    """Redirect na stažení agenta (Microsoft Store nebo /download) – skrývá cílovou URL před uživatelem."""
    db = Database()
    download_url = db.get_global_setting('download_url', '') or ''
    if download_url:
        return redirect(download_url)
    # Fallback – stránka stažení
    return redirect(url_for('download'))


@app.route('/download')
def download():
    """Stránka stažení desktop agenta na doméně (PA). Kontakt a volitelné upozornění z global_settings."""
    db = Database()
    contact_email = db.get_global_setting('contact_email', '') or ''
    contact_phone = db.get_global_setting('contact_phone', '') or ''
    settings = load_settings_for_views(db) if load_settings_for_views else {}
    agent_display = (settings.get('agent_version_display') or '').strip()
    agent_build = (settings.get('agent_build_id') or '').strip()
    dl_updated = (settings.get('download_agent_updated_at') or '').strip()
    return render_template('download.html',
        contact_email=contact_email, contact_phone=contact_phone,
        download_url=settings.get('download_url', ''),
        pilot_notice_text=settings.get('pilot_notice_text', ''),
        show_pilot_notice=bool(settings.get('show_pilot_notice', False)),
        agent_build_id=agent_build,
        agent_version_display=agent_display,
        agent_version=agent_display,
        download_agent_updated_at=dl_updated,
        download_whats_new=settings.get('download_whats_new', ''))


try:
    from email_sender import send_order_confirmation_email, send_activation_email
except ImportError:
    send_order_confirmation_email = send_activation_email = None


@app.route('/online-check')
def online_check():
    """ONLINE Check – Drag&Drop max. 3 PDF, max. 2 MB na soubor, kontrola na serveru (cloud)."""
    return render_template('online_check.html')


# Fallback částky a štítky – odvozeno z DEFAULT_PRICING_TARIFS (jediný zdroj cen = DB / Admin)
TARIF_AMOUNTS_FALLBACK = {k: v.get("amount_czk", 1590) for k, v in DEFAULT_PRICING_TARIFS.items()}
TARIF_LABELS_FALLBACK = {k: v.get("label", k.upper()) for k, v in DEFAULT_PRICING_TARIFS.items()}


def _checkout_tier_features(tier_row, tarif_key):
    """Sestaví seznam hlavních funkcí licence pro rekapitulaci v checkoutu. Pokud tier má checkout_features (text, řádky), použijí se; jinak z limitu a zaškrtávek."""
    if not tier_row:
        return ['Kontrola PDF/A a metadat', 'Kontrola podpisů', 'Z Agenta – soubory u vás'] if tarif_key == 'basic' else ['Vše z Basic', 'Export do Excel', 'Pokročilé filtry', 'Z Agenta – soubory u vás']
    custom = (tier_row.get('checkout_features') or '').strip()
    if custom:
        features = [line.strip() for line in custom.splitlines() if line.strip()]
        if features:
            return features
    features = []
    max_files = tier_row.get('max_files_limit')
    if max_files is not None:
        features.append('Až {} souborů v dávce'.format(max_files) if max_files and int(max_files) > 0 else 'Kontrola PDF v dávkách')
    if tier_row.get('allow_signatures'):
        features.append('Kontrola elektronických podpisů')
    if tier_row.get('allow_timestamp'):
        features.append('Časová razítka')
    if tier_row.get('allow_excel_export'):
        features.append('Export do Excel (XLS)')
    if tier_row.get('allow_advanced_filters'):
        features.append('Pokročilé filtry chyb')
    max_devices = tier_row.get('max_devices')
    if max_devices is not None and int(max_devices or 0) > 0:
        features.append('Až {} zařízení'.format(max_devices))
    if not features:
        features = ['Kontrola PDF/A a metadat', 'Z Agenta – soubory u vás']
    return features


@app.route('/checkout', methods=['GET', 'POST'])
def checkout():
    """Fakturační formulář. POST ukládá do pending_orders, notifikaci adminovi, PDF fakturu; e-mail zákazníkovi jen ručně z Adminu."""
    db = Database()
    pricing = get_pricing_tarifs(db) if get_pricing_tarifs else TARIF_AMOUNTS_FALLBACK
    if isinstance(pricing, dict) and all(isinstance(v, dict) for v in pricing.values()):
        tarif_labels = {k: v.get('label', k.upper()) for k, v in pricing.items()}
        tarif_amounts = {k: v.get('amount_czk', 1590) for k, v in pricing.items()}
    else:
        tarif_labels = TARIF_LABELS_FALLBACK
        tarif_amounts = TARIF_AMOUNTS_FALLBACK
    if request.method == 'POST':
        jmeno_firma = (request.form.get('jmeno_firma') or '').strip()
        ico = (request.form.get('ico') or '').strip()
        email = (request.form.get('email') or '').strip()
        tarif = normalize_tarif_slug(request.form.get('tarif')) if normalize_tarif_slug else (request.form.get('tarif') or 'pro').strip().lower()
        if tarif == 'standard':
            tarif = 'pro'
        souhlas = request.form.get('souhlas_vop_gdpr')
        ulice = (request.form.get('ulice') or '').strip()
        mesto = (request.form.get('mesto') or '').strip()
        psc = (request.form.get('psc') or '').strip()
        dic = (request.form.get('dic') or '').strip()
        discount_request = 1 if request.form.get('discount_request') else 0
        if not jmeno_firma or not email:
            flash('Vyplňte jméno/firmu a e-mail', 'error')
            return redirect(url_for('checkout', tarif=tarif))
        if not souhlas:
            flash('Pro odeslání je nutný souhlas s obchodními podmínkami a zásadami GDPR.', 'error')
            return redirect(url_for('checkout', tarif=tarif))
        try:
            from turnstile_captcha import is_turnstile_enabled, verify_turnstile
            if is_turnstile_enabled(db):
                captcha_token = request.form.get('cf-turnstile-response')
                captcha_ok, captcha_err = verify_turnstile(captcha_token, request.remote_addr, db)
                if not captcha_ok:
                    flash(captcha_err or 'Ověření CAPTCHA se nezdařilo. Zkuste to znovu.', 'error')
                    return redirect(url_for('checkout', tarif=tarif))
        except Exception as e:
            logging.getLogger(__name__).error('Checkout: chyba ověření CAPTCHA: %s', e, exc_info=True)
            flash('Ověření CAPTCHA se nepodařilo. Zkuste to znovu.', 'error')
            return redirect(url_for('checkout', tarif=tarif))
        # Číslo objednávky = číslo faktury = variabilní symbol (čistě číselné, např. 2602001)
        order_display_number = db.get_next_order_number()
        amount_czk_initial = tarif_amounts.get(tarif, tarif_amounts.get('pro', 1590))
        order_id = db.insert_pending_order(jmeno_firma, ico, email, tarif, status='NEW_ORDER',
                                           order_display_number=order_display_number,
                                           ulice=ulice, mesto=mesto, psc=psc, dic=dic,
                                           discount_requested=discount_request, amount_czk=amount_czk_initial)
        if order_id:
            amount_czk = tarif_amounts.get(tarif, tarif_amounts.get('pro', 1590))
            db.update_pending_order_invoice_number(order_id, order_display_number)

            # 1. Notifikace na objednavky@dokucheck.cz (úplné údaje od klienta)
            try:
                from email_sender import send_order_notification_to_admin
                order_dict = db.get_pending_order_by_id(order_id)
                if order_dict:
                    send_order_notification_to_admin(order=order_dict)
            except Exception:
                pass

            # 2. Vygenerovat PDF fakturu a uložit na server (bez odesílání e-mailu s přílohou – manuální odesílání)
            invoices_dir = (db.get_global_setting('invoices_dir') or '').strip()
            supplier_trade_register = (db.get_global_setting('provider_trade_register') or '').strip()
            supplier_name = db.get_global_setting('provider_name', '') or 'Ing. Martin Cieślar'
            supplier_address = db.get_global_setting('provider_address', '') or 'Porubská 1, 742 83 Klimkovice'
            supplier_ico = db.get_global_setting('provider_ico', '') or '04830661'
            supplier_bank_name = (db.get_global_setting('provider_bank_name') or '').strip() or None
            supplier_phone = (db.get_global_setting('provider_phone') or '').strip() or None
            supplier_email = (db.get_global_setting('provider_email') or '').strip() or None
            bank_iban = db.get_global_setting('bank_iban', '') or ''
            bank_account = db.get_global_setting('bank_account', '') or ''
            filepath = None
            try:
                from invoice_generator import generate_invoice_pdf
                filepath = generate_invoice_pdf(
                    order_id=order_id,
                    jmeno_firma=jmeno_firma,
                    ico=ico,
                    email=email,
                    tarif=tarif,
                    amount_czk=amount_czk,
                    supplier_name=supplier_name,
                    supplier_address=supplier_address,
                    supplier_ico=supplier_ico,
                    bank_iban=bank_iban,
                    bank_account=bank_account,
                    invoice_number=order_display_number,
                    vs=order_display_number,
                    supplier_trade_register=supplier_trade_register or None,
                    output_dir=invoices_dir or None,
                    supplier_bank_name=supplier_bank_name,
                    supplier_phone=supplier_phone,
                    supplier_email=supplier_email,
                    buyer_ulice=ulice, buyer_mesto=mesto, buyer_psc=psc, buyer_dic=dic,
                    tarif_label=get_tarif_display_name(db, tarif) if get_tarif_display_name else tarif,
                )
            except Exception as e:
                if current_app and getattr(current_app, 'logger', None):
                    current_app.logger.error('Checkout: generování PDF faktury selhalo: %s', e)
                logging.getLogger(__name__).error('Checkout: generování PDF faktury selhalo: %s', e)

            if filepath and os.path.isfile(filepath):
                db.update_pending_order_invoice_path(order_id, filepath)
            db.update_pending_order_status(order_id, 'WAITING_PAYMENT')

            if db.get_setting_bool('checkout_auto_send_customer_email', False):
                try:
                    from email_sender import send_email_with_attachment, get_email_templates, _apply_footer
                    ucet = (bank_account or bank_iban or '').strip() or 'bude uveden v e-mailu'
                    templates = get_email_templates() if get_email_templates else {}
                    subject_tpl = templates.get('order_confirmation_subject') or 'DokuCheck – potvrzení objednávky č. {vs}'
                    body_tpl = templates.get('order_confirmation_body') or 'Děkujeme za objednávku. Pro aktivaci zašlete {amount} Kč na účet, VS: {vs}.'
                    def repl(t):
                        return (t.replace('{vs}', str(order_display_number)).replace('{order_number}', str(order_display_number)))
                    subject = repl(subject_tpl).replace('{cena}', str(amount_czk)).replace('{amount}', str(int(amount_czk))).replace('{jmeno}', (jmeno_firma or ''))
                    body = repl(body_tpl).replace('{cena}', str(amount_czk)).replace('{amount}', str(int(amount_czk))).replace('{jmeno}', (jmeno_firma or '')).replace('{ucet}', ucet)
                    body = _apply_footer(body, templates.get('footer_text', ''))
                    body += '\n\nČástka: {} Kč\nVariabilní symbol: {}\nČíslo faktury: {}\nÚčet pro platbu (CZ): {}'.format(int(amount_czk), order_display_number, order_display_number, ucet)
                    attachment_path = filepath if filepath and os.path.isfile(filepath) else None
                    attachment_name = 'Faktura_{}.pdf'.format(order_display_number) if attachment_path else None
                    ok = send_email_with_attachment(email, subject, body, attachment_path=attachment_path, attachment_filename=attachment_name, append_footer=False)
                    if not ok:
                        logging.getLogger(__name__).warning('Checkout: e-mail zákazníkovi (%s) se nepodařilo odeslat (vráceno False).', email)
                except Exception as e:
                    logging.getLogger(__name__).error('Checkout: chyba při odesílání e-mailu zákazníkovi (%s): %s', email, e, exc_info=True)
                    if current_app and getattr(current_app, 'logger', None):
                        current_app.logger.error('Checkout: e-mail zákazníkovi selhal: %s', e)

            session['last_order_id'] = order_id
            session['last_order_display_number'] = order_display_number
            return redirect(url_for('order_success'))
        flash('Chyba při odeslání. Zkuste to znovu.', 'error')
        return redirect(request.url)
    tarif = normalize_tarif_slug(request.args.get('tarif')) if normalize_tarif_slug else (request.args.get('tarif') or 'pro').strip().lower()
    if tarif == 'standard':
        tarif = 'pro'
    if tarif not in tarif_labels:
        tarif = 'pro'
    payment_instructions = db.get_global_setting('payment_instructions', '') or ''
    amount_czk = tarif_amounts.get(tarif, tarif_amounts.get('pro', 1590))
    tier_label = get_tarif_display_name(db, tarif) if get_tarif_display_name else tarif_labels.get(tarif, 'Pro')
    tier_row = db.get_tier_by_name(tarif)
    order_summary = {
        'tier_name': tier_row.get('name', tier_label) if tier_row else tier_label,
        'tier_label': tier_label,
        'amount_czk': amount_czk,
        'tier_id': tier_row.get('id') if tier_row else None,
        'features': _checkout_tier_features(tier_row, tarif),
    }
    try:
        from settings_loader import get_checkout_pricing_texts
        checkout_texts = get_checkout_pricing_texts(db)
    except Exception:
        checkout_texts = {
            'checkout_order_title': (db.get_global_setting('checkout_order_title') or '').strip() or 'Vaše objednávka',
            'checkout_period_label': (db.get_global_setting('checkout_period_label') or '').strip() or '/ rok',
        }
    try:
        from turnstile_captcha import get_turnstile_keys
        turnstile_site_key, _turnstile_secret = get_turnstile_keys(db)
    except Exception:
        turnstile_site_key = ''
    return render_template('checkout.html',
        tarif=tarif,
        tarif_label=tier_label,
        payment_instructions=payment_instructions,
        order_summary=order_summary,
        turnstile_site_key=turnstile_site_key,
        **checkout_texts,
    )


@app.route('/order-success')
def order_success():
    """Potvrzovací stránka po objednávce – zobrazí zformátované číslo (Prefix + Pořadové číslo)."""
    order_id = session.pop('last_order_id', None)
    order_number = session.pop('last_order_display_number', None) or (str(order_id) if order_id else None)
    return render_template('checkout_thanks.html', order_id=order_id, order_number=order_number)


@app.route('/portal', methods=['GET', 'POST'])
def portal():
    """Uživatelský portál: přihlášení e-mail + heslo (api_keys)."""
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        password = request.form.get('password', '')
        if not email or not password:
            return render_template('portal_login.html', error='Vyplňte e-mail a heslo')
        db = Database()
        ok, data = db.verify_license_password(email, password)
        if not ok:
            return render_template('portal_login.html', error=data)
        session['portal_user'] = {
            'api_key': data['api_key'],
            'email': data.get('email'),
            'user_name': data.get('user_name'),
            'tier_name': data.get('tier_name'),
        }
        session.permanent = True
        return redirect(url_for('portal'))
    if session.get('portal_user'):
        db = Database()
        api_key = session['portal_user']['api_key']
        lic = db.get_user_license(api_key)
        tier_name = (lic or {}).get('tier_name') or session['portal_user'].get('tier_name')
        exp = (lic or {}).get('license_expires')
        license_expires_label = exp[:10] if exp and len(exp) >= 10 else (exp or 'Neomezeno')
        upgrade_email = os.environ.get('UPGRADE_REQUEST_EMAIL') or db.get_global_setting('contact_email', '')
        pricing_tarifs = get_pricing_tarifs(db) if get_pricing_tarifs else db.get_setting_json('pricing_tarifs', {'basic': {'label': 'Basic', 'amount_czk': 1090}, 'pro': {'label': 'Pro', 'amount_czk': 1590}})
        portal_stats = db.get_portal_user_activity_stats(api_key)
        portal_activity = db.get_activity_log_by_api_key(api_key, limit=30)
        download_url = db.get_global_setting('download_url', '') or ''
        devices_ctx = _portal_devices_context(db, api_key, lic)
        return render_template('portal_dashboard.html',
                               tier_name=tier_name,
                               license_expires_label=license_expires_label,
                               upgrade_request_email=upgrade_email,
                               pricing_tarifs=pricing_tarifs,
                               portal_stats=portal_stats,
                               portal_activity=portal_activity,
                               download_url=download_url,
                               pw_message=None, pw_error=False,
                               device_message=None, device_error=False,
                               **devices_ctx)
    success = request.args.get('set_password') == 'ok'
    return render_template('portal_login.html', success=success)


@app.route('/portal/logout')
def portal_logout():
    """Odhlášení z uživatelského portálu."""
    session.pop('portal_user', None)
    return redirect(url_for('index'))


@app.route('/set-password', methods=['GET', 'POST'])
def public_set_password():
    """Nové nastavení hesla (podle tokenu v tabulce api_keys)."""
    token = (request.args.get('token') or request.form.get('token') or '').strip()
    if not token:
        return render_template('portal_set_password.html', error='Chybí odkaz. Použijte odkaz z aktivačního e-mailu.', token='')
    db = Database()
    if request.method == 'POST':
        new_pass = (request.form.get('new_password') or '').strip()
        new_pass2 = (request.form.get('new_password2') or '').strip()
        if not new_pass or not new_pass2:
            return render_template('portal_set_password.html', error='Vyplňte heslo a potvrzení', token=token)
        if new_pass != new_pass2:
            return render_template('portal_set_password.html', error='Hesla se neshodují', token=token)
        if len(new_pass) < 6:
            return render_template('portal_set_password.html', error='Heslo musí mít alespoň 6 znaků', token=token)
        api_key = db.verify_and_consume_activation_token(token)
        if not api_key:
            return render_template('portal_set_password.html', error='Odkaz vypršel nebo byl již použit. Požádejte o nový aktivační e-mail.', token='')
        if db.admin_set_license_password(api_key, new_pass):
            return redirect(url_for('portal') + '?set_password=ok')
        return render_template('portal_set_password.html', error='Nepodařilo se nastavit heslo. Zkuste to znovu.', token=token)
    return render_template('portal_set_password.html', error=None, token=token)


@app.route('/portal/set-password', methods=['GET', 'POST'])
def portal_set_password():
    """Nastavení hesla po aktivaci (odkaz z e-mailu bez hesla – antispam). Token je jednorázový."""
    token = (request.args.get('token') or request.form.get('token') or '').strip()
    if not token:
        return render_template('portal_set_password.html', error='Chybí odkaz. Použijte odkaz z aktivačního e-mailu.', token='')
    db = Database()
    if request.method == 'POST':
        new_pass = (request.form.get('new_password') or '').strip()
        new_pass2 = (request.form.get('new_password2') or '').strip()
        if not new_pass or not new_pass2:
            return render_template('portal_set_password.html', error='Vyplňte heslo a potvrzení', token=token)
        if new_pass != new_pass2:
            return render_template('portal_set_password.html', error='Hesla se neshodují', token=token)
        if len(new_pass) < 6:
            return render_template('portal_set_password.html', error='Heslo musí mít alespoň 6 znaků', token=token)
        api_key, consumed = db.consume_set_password_token(token)
        if not consumed or not api_key:
            return render_template('portal_set_password.html', error='Odkaz vypršel nebo byl již použit. Požádejte o nový aktivační e-mail.', token='')
        if db.admin_set_license_password(api_key, new_pass):
            return redirect(url_for('portal') + '?set_password=ok')
        return render_template('portal_set_password.html', error='Nepodařilo se nastavit heslo. Zkuste to znovu.', token=token)
    return render_template('portal_set_password.html', error=None, token=token)


@app.route('/portal/change-password', methods=['POST'])
def portal_change_password():
    """Změna hesla přihlášeného uživatele (portal)."""
    if not session.get('portal_user'):
        return redirect(url_for('portal'))
    api_key = session['portal_user']['api_key']
    current = request.form.get('current_password', '')
    new_pass = request.form.get('new_password', '')
    new_pass2 = request.form.get('new_password2', '')
    if not current or not new_pass or not new_pass2:
        return _portal_dashboard_with_message('Vyplňte všechna pole hesla', error=True)
    if new_pass != new_pass2:
        return _portal_dashboard_with_message('Nové heslo a potvrzení se neshodují', error=True)
    if len(new_pass) < 6:
        return _portal_dashboard_with_message('Heslo musí mít alespoň 6 znaků', error=True)
    db = Database()
    lic = db.get_license_by_email(session['portal_user'].get('email'))
    if not lic or not db._verify_password(current, lic.get('password_hash') or ''):
        return _portal_dashboard_with_message('Aktuální heslo není správné', error=True)
    if db.admin_set_license_password(api_key, new_pass):
        return _portal_dashboard_with_message('Heslo bylo změněno', error=False)
    return _portal_dashboard_with_message('Nepodařilo se změnit heslo', error=True)


@app.route('/portal/rename-device', methods=['POST'])
def portal_rename_device():
    """Přejmenování zařízení v portálu (Můj účet)."""
    if not session.get('portal_user'):
        return redirect(url_for('portal'))
    api_key = session['portal_user']['api_key']
    machine_id = (request.form.get('machine_id') or '').strip()
    new_name = (request.form.get('new_name') or '').strip()
    db = Database()
    ok, err = db.rename_user_device(api_key, machine_id, new_name)
    if ok:
        return _portal_dashboard_with_message(
            'Název zařízení byl uložen', error=False,
            device_message='Název zařízení byl uložen', device_error=False,
        )
    return _portal_dashboard_with_message(
        err or 'Nepodařilo se přejmenovat zařízení', error=True,
        device_message=err or 'Nepodařilo se přejmenovat zařízení', device_error=True,
    )


def _portal_devices_context(db, api_key, lic=None):
    """Kontext zařízení pro portal_dashboard."""
    lic = lic or db.get_user_license(api_key) or {}
    raw = db.get_user_devices_list(api_key) or []
    devices = []
    for d in raw:
        mid = d.get('machine_id') or ''
        name = (d.get('machine_name') or '').strip()
        devices.append({
            'machine_id': mid,
            'display_name': name or (mid[:8] + '…' if len(mid) > 8 else mid or '—'),
            'last_seen': d.get('last_seen'),
            'is_blocked': bool(d.get('is_blocked')),
        })
    try:
        devices_max = int(lic.get('max_devices')) if lic.get('max_devices') is not None else None
    except (TypeError, ValueError):
        devices_max = None
    try:
        devices_active = db.count_user_devices_non_blocked(api_key)
    except Exception:
        devices_active = sum(1 for d in devices if not d.get('is_blocked'))
    return {
        'portal_devices': devices,
        'devices_active': devices_active,
        'devices_max': devices_max,
    }


def _portal_dashboard_with_message(message, error=True, device_message=None, device_error=False):
    """Pomocná: vykreslí portal dashboard s hláškou."""
    if not session.get('portal_user'):
        return redirect(url_for('portal'))
    db = Database()
    api_key = session['portal_user']['api_key']
    lic = db.get_user_license(api_key)
    tier_name = (lic or {}).get('tier_name') or session['portal_user'].get('tier_name')
    exp = (lic or {}).get('license_expires')
    license_expires_label = exp[:10] if exp and len(exp) >= 10 else (exp or 'Neomezeno')
    upgrade_email = os.environ.get('UPGRADE_REQUEST_EMAIL') or db.get_global_setting('contact_email', '')
    pricing_tarifs = get_pricing_tarifs(db) if get_pricing_tarifs else db.get_setting_json('pricing_tarifs', {'basic': {'label': 'BASIC', 'amount_czk': 1090}, 'standard': {'label': 'PRO', 'amount_czk': 1590}})
    portal_stats = db.get_portal_user_activity_stats(api_key)
    portal_activity = db.get_activity_log_by_api_key(api_key, limit=30)
    download_url = db.get_global_setting('download_url', '') or ''
    devices_ctx = _portal_devices_context(db, api_key, lic)
    pw_msg = message if device_message is None else None
    pw_err = error if device_message is None else False
    return render_template('portal_dashboard.html',
                           tier_name=tier_name,
                           license_expires_label=license_expires_label,
                           upgrade_request_email=upgrade_email,
                           pricing_tarifs=pricing_tarifs,
                           portal_stats=portal_stats,
                           portal_activity=portal_activity,
                           download_url=download_url,
                           pw_message=pw_msg, pw_error=pw_err,
                           device_message=device_message if device_message is not None else None,
                           device_error=device_error,
                           **devices_ctx)


# Online Demo / Web Trial: max 5 souborů, max 2 MB na soubor, max 3 batche/IP/24h
ONLINE_DEMO_MAX_FILE_SIZE = 2 * 1024 * 1024  # 2 MB
WEB_TRIAL_MAX_FILES = 5
WEB_TRIAL_MAX_BATCHES_PER_24H = 3


def _get_client_ip():
    """Vrátí IP klienta (bere v úvahu proxy X-Forwarded-For)."""
    return request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip() or request.remote_addr or ''


def _web_check_paywall_payload(db, quota):
    """Paywall + počítadlo pro free web kontroly (limit / e-mail bez e-mailu – podle IP, kalendářní měsíc)."""
    basic_price = 1090
    try:
        if get_pricing_tarifs:
            tarifs = get_pricing_tarifs(db)
            basic_price = int((tarifs.get('basic') or {}).get('amount_czk') or 1090)
    except Exception:
        try:
            tarifs = db.get_setting_json('pricing_tarifs', {}) or {}
            basic_price = int((tarifs.get('basic') or {}).get('amount_czk') or 1090)
        except Exception:
            basic_price = 1090
    reset = quota.get('reset_date') or ''
    try:
        # DD.MM.YYYY pro UI
        y, m, d = reset.split('-')
        reset_label = f'{int(d)}. {int(m)}. {y}'
    except Exception:
        reset_label = reset
    return {
        'limit_exceeded': True,
        'quota': quota,
        'error': quota.get('counter_message') or f'Vyčerpali jste {quota.get("limit", 4)} bezplatné kontroly pro tento měsíc.',
        'paywall_title': f'Vyčerpali jste {quota.get("limit", 4)} bezplatné kontroly pro tento měsíc.',
        'paywall_body': (
            f'S licencí BASIC získáte neomezený počet kontrol a aplikaci Desktop Agent '
            f'pro hromadnou kontrolu celých složek — za {basic_price:,} Kč ročně, tedy necelé 3 Kč denně.'
        ).replace(',', ' '),
        'paywall_cta_url': '/checkout?tarif=basic',
        'paywall_cta_label': 'Získat licenci',
        'reset_date': reset,
        'reset_date_label': reset_label,
        'reset_hint': f'Kontroly se obnoví {reset_label}',
    }


def _is_paid_user_from_request(db):
    """True pokud požadavek nese platný API klíč placené licence (Basic/Pro), tedy bez Web Trial limitu."""
    auth = request.headers.get('Authorization')
    if not auth or not auth.startswith('Bearer '):
        return False
    api_key = auth.replace('Bearer ', '').strip()
    if not api_key:
        return False
    if not db.verify_api_key(api_key):
        return False
    lic = db.get_user_license(api_key)
    if not lic:
        return False
    if lic.get('is_expired'):
        return False
    tier = lic.get('license_tier', 0)
    tier_name = (lic.get('tier_name') or '').strip().lower()
    if tier_name in ('trial', 'free'):
        return False
    return tier >= 1


@app.route('/api/web-trial/status', methods=['GET'])
def web_trial_status():
    """Stav free limitu (IP, kalendářní měsíc) – pro počítadlo v UI. Placený uživatel = unlimited."""
    try:
        db = Database()
        if _is_paid_user_from_request(db):
            return jsonify({'paid': True, 'unlimited': True, 'remaining': None, 'limit': None, 'used': None})
        ip = _get_client_ip()
        block = db.get_ip_block(ip)
        quota = db.get_web_check_quota(ip)
        payload = {'paid': False, 'unlimited': False, **quota}
        if block:
            payload['blocked'] = True
            payload['blocked_until'] = block.get('blocked_until')
        if quota.get('exhausted'):
            payload.update(_web_check_paywall_payload(db, quota))
        return jsonify(payload)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/analyze-batch', methods=['POST'])
def analyze_batch():
    """
    Kontrola až 5 PDF v jedné dávce.
    Přihlášený placený uživatel (Authorization: Bearer): bez limitu.
    Nepřihlášený / trial: limit souborů za kalendářní měsíc na IP.
    """
    ip = _get_client_ip()
    files = request.files.getlist('files') or request.files.getlist('file') or []
    if not files:
        f = request.files.get('file')
        if f:
            files = [f]

    if not files:
        return jsonify({'error': 'Žádné soubory'}), 400

    if len(files) > WEB_TRIAL_MAX_FILES:
        return jsonify({'error': f'Maximálně {WEB_TRIAL_MAX_FILES} souborů na jednu kontrolu.', 'limit_exceeded': False}), 400

    try:
        db = Database()
        paid_user = _is_paid_user_from_request(db)
        user_agent = request.headers.get('User-Agent', '')
        incoming_names = [f.filename for f in files if f.filename]
        quota = None
        if not paid_user:
            block = db.get_ip_block(ip)
            if block:
                quota = db.get_web_check_quota(ip)
                payload = _web_check_paywall_payload(db, quota)
                payload['error'] = (
                    f'Vaše IP adresa je dočasně zablokovaná (do {(block.get("blocked_until") or "")[:16]} UTC). '
                    f'Pro neomezené kontroly si zakupte licenci.'
                )
                payload['blocked'] = True
                return jsonify(payload), 429
            allowed, used, limit = db.check_web_check_file_limit(ip, incoming_files=len(files))
            quota = db.get_web_check_quota(ip)
            if not allowed:
                db.insert_web_check_log(ip, file_count=len(files), file_names=incoming_names, user_agent=user_agent, status='limit')
                return jsonify(_web_check_paywall_payload(db, quota)), 429

        results = []
        total_size = 0
        checked_names = []
        for file in files:
            if not file.filename or not file.filename.lower().endswith('.pdf'):
                continue
            content = file.read()
            if len(content) > ONLINE_DEMO_MAX_FILE_SIZE:
                results.append({'error': f'{file.filename}: soubor je větší než 2 MB', 'filename': file.filename})
                continue
            r = analyze_pdf_from_content(content)
            _enrich_signatures_tsa_qualified(r)
            r['filename'] = file.filename
            r['name'] = file.filename
            results.append(r)
            total_size += len(content)
            checked_names.append(file.filename)

        if not paid_user:
            db.record_web_trial_usage(ip)
            db.insert_web_check_log(ip, file_count=len(checked_names), file_names=checked_names,
                                    total_size=total_size, user_agent=user_agent, status='ok')
            quota = db.get_web_check_quota(ip)
        db.insert_activity_log(ip_address=ip, source_type='web_trial', file_count=len(results))
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    resp = {'results': results, 'count': len(results)}
    if not paid_user and quota:
        resp['quota'] = quota
        resp['counter_message'] = quota.get('counter_message')
        if quota.get('exhausted'):
            resp['last_free_check'] = True
            resp['counter_message'] = 'Toto byla vaše poslední bezplatná kontrola tento měsíc.'
    return jsonify(resp)


@app.route('/analyze', methods=['POST'])
def analyze():
    """Kontrola jednoho PDF. Přihlášený placený uživatel = bez limitu; jinak měsíční limit na IP."""
    if 'file' not in request.files:
        return jsonify({'error': 'Žádný soubor'}), 400
    file = request.files['file']
    try:
        content = file.read()
        if len(content) > ONLINE_DEMO_MAX_FILE_SIZE:
            return jsonify({'error': 'Soubor je větší než 2 MB. Pro větší soubory použijte Desktop aplikaci.'}), 400
        ip = _get_client_ip()
        db = Database()
        paid_user = _is_paid_user_from_request(db)
        user_agent = request.headers.get('User-Agent', '')
        quota = None
        if not paid_user:
            block = db.get_ip_block(ip)
            if block:
                quota = db.get_web_check_quota(ip)
                payload = _web_check_paywall_payload(db, quota)
                payload['error'] = (
                    f'Vaše IP adresa je dočasně zablokovaná (do {(block.get("blocked_until") or "")[:16]} UTC). '
                    f'Pro neomezené kontroly si zakupte licenci.'
                )
                payload['blocked'] = True
                return jsonify(payload), 429
            allowed, used, limit = db.check_web_check_file_limit(ip, incoming_files=1)
            if not allowed:
                quota = db.get_web_check_quota(ip)
                db.insert_web_check_log(ip, file_count=1, file_names=[file.filename] if file.filename else [],
                                        user_agent=user_agent, status='limit')
                return jsonify(_web_check_paywall_payload(db, quota)), 429
            db.record_web_trial_usage(ip)
            db.insert_web_check_log(ip, file_count=1, file_names=[file.filename] if file.filename else [],
                                    total_size=len(content), user_agent=user_agent, status='ok')
            quota = db.get_web_check_quota(ip)
        db.insert_activity_log(ip_address=ip, source_type='web_trial', file_count=1)
        result = analyze_pdf_from_content(content)
        _enrich_signatures_tsa_qualified(result)
        if file.filename:
            result['name'] = file.filename
        if not paid_user and quota:
            result['quota'] = quota
            result['counter_message'] = quota.get('counter_message')
            if quota.get('exhausted'):
                result['last_free_check'] = True
                result['counter_message'] = 'Toto byla vaše poslední bezplatná kontrola tento měsíc.'
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/select_folder')
def select_folder_route():
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        folder_path = filedialog.askdirectory(title='Vyberte složku s PDF')
        root.destroy()
        if folder_path:
            return jsonify({'path': folder_path, 'pdf_count': count_pdfs_in_folder(folder_path)})
        return jsonify({'path': '', 'pdf_count': 0})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/settings', methods=['GET', 'POST'])
def api_settings():
    """GET: veřejné čtení obsahu karet Info a Nápověda. POST: uložení (pouze admin)."""
    if request.method == 'GET':
        try:
            db = Database()
            return jsonify({
                'info_card_content': db.get_site_setting('info_card_content', ''),
                'help_card_content': db.get_site_setting('help_card_content', ''),
            })
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    # POST
    if not session.get('admin_user'):
        return jsonify({'error': 'Přihlášení vyžadováno'}), 401
    try:
        data = request.get_json(force=True, silent=True) or request.form
        db = Database()
        def _clean(v):
            return (v or '').replace('\u200b', '')  # odstranit zero-width z admin textarea
        if data.get('info_card_content') is not None:
            db.set_site_setting('info_card_content', _clean(data.get('info_card_content', '')))
        if data.get('help_card_content') is not None:
            db.set_site_setting('help_card_content', _clean(data.get('help_card_content', '')))
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/scan-folder-stream')
def scan_folder_stream():
    """SSE endpoint pro skenování složky – pouze lokální vývoj (ne produkce/PA)."""
    if not _allow_local_disk_scan():
        return ('', 404)
    folder_path = request.args.get('path', '')
    
    if not folder_path or not os.path.isdir(folder_path):
        def error_gen():
            yield f"data: {json.dumps({'type': 'error', 'message': 'Neplatná cesta'})}\n\n"
        return Response(error_gen(), mimetype='text/event-stream')
    
    def generate():
        # Najdi všechny PDF soubory
        pdf_files = []
        for root, dirs, files in os.walk(folder_path):
            for file in files:
                if file.lower().endswith('.pdf'):
                    pdf_files.append(os.path.join(root, file))
        
        total = len(pdf_files)
        if total == 0:
            yield f"data: {json.dumps({'type': 'complete', 'results': [], 'total': 0})}\n\n"
            return
        
        results = []
        for i, filepath in enumerate(pdf_files):
            filename = os.path.basename(filepath)
            rel_path = os.path.relpath(filepath, folder_path)
            
            # Pošli progress
            yield f"data: {json.dumps({'type': 'progress', 'current': i + 1, 'total': total, 'file': filename})}\n\n"
            
            # Analyzuj soubor
            result = analyze_pdf_file(filepath)
            result['path'] = rel_path
            results.append(result)
        
        # Pošli výsledky
        yield f"data: {json.dumps({'type': 'complete', 'results': results, 'total': total})}\n\n"
    
    return Response(generate(), mimetype='text/event-stream', headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

@app.route('/api/scan-folder', methods=['POST'])
def scan_folder():
    """Skenování složky – pouze lokální vývoj (ne produkce/PA)."""
    if not _allow_local_disk_scan():
        return ('', 404)
    data = request.get_json()
    folder_path = data.get('path', '')
    if not folder_path or not os.path.isdir(folder_path):
        return jsonify({'error': 'Neplatná cesta'}), 400
    results = []
    for root, dirs, files in os.walk(folder_path):
        for file in files:
            if file.lower().endswith('.pdf'):
                filepath = os.path.join(root, file)
                rel_path = os.path.relpath(filepath, folder_path)
                result = analyze_pdf_file(filepath)
                result['path'] = rel_path
                results.append(result)
    return jsonify({'results': results, 'total': len(results)})

# =============================================================================
# REGISTRACE ADMIN BLUEPRINTU
# =============================================================================
# Zaregistruj admin routes pro správu licencí
app.register_blueprint(admin_bp)

# Mobilní JSON API pro nativní Android aplikaci DokuCheck Admin (/api/mobile/v1/…, Bearer token zařízení)
try:
    from mobile_api import mobile_bp
    app.register_blueprint(mobile_bp)
except ImportError as _mobile_err:
    logging.getLogger(__name__).warning('Mobilní API nebylo načteno: %s', _mobile_err)

# =============================================================================
# REGISTRACE API ENDPOINTŮ
# =============================================================================
# Zaregistruj API endpointy pro desktop agenta
register_api_routes(app)

# =============================================================================
# SPUŠTĚNÍ
# =============================================================================

if __name__ == '__main__':
    print("")
    print("=" * 60)
    print("  DokuCheck")
    print("  Web build", WEB_BUILD, "| © Ing. Martin Cieślar")
    print("  API endpointy: AKTIVNI")
    print("  Admin panel: AKTIVNI")
    print("=" * 60)
    print("")
    kill_port(5000)
    print("  Aplikace bezi na: http://127.0.0.1:5000/")
    print("  Náhled landingu (varianta): http://127.0.0.1:5000/landing-draft")
    print("  API bezi na: http://127.0.0.1:5000/api/")
    print("  Admin panel: http://127.0.0.1:5000/login")
    print("  Pro ukonceni stisknete CTRL+C")
    print("=" * 60)

    def open_browser():
        webbrowser.open('http://127.0.0.1:5000/')
    threading.Timer(1.5, open_browser).start()

    app.run(debug=False, host='0.0.0.0', port=5000)

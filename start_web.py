#!/usr/bin/env python3
"""Bootstrap the same single-worker web service on Windows, macOS, or Linux."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import threading
import venv
import webbrowser

import bootstrap

ROOT = Path(__file__).resolve().parent
IMPORT_CHECK = bootstrap.IMPORT_CHECK


def venv_python(root=ROOT, platform_name=None):
    return bootstrap.venv_python(root, platform_name)


def validate_bind(environ):
    host = environ.get('FINANCIAL_HOST', '127.0.0.1')
    if host not in ('127.0.0.1', 'localhost', '::1') and not (
            environ.get('FINANCIAL_WEB_USER') and environ.get('FINANCIAL_WEB_PASSWORD')):
        raise ValueError('Refusing a network bind without FINANCIAL_WEB_USER and FINANCIAL_WEB_PASSWORD.')
    try:
        port = int(environ.get('FINANCIAL_PORT', '8000'))
    except ValueError:
        raise ValueError('FINANCIAL_PORT must be an integer from 1 to 65535.') from None
    if not 1 <= port <= 65535:
        raise ValueError('FINANCIAL_PORT must be an integer from 1 to 65535.')
    return host, port


def browser_url(host, port):
    # Wildcard listen addresses are not browser destinations.
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
    if ':' in host and not host.startswith('['):
        host = '[' + host + ']'
    return f'http://{host}:{port}'


def open_browser(url):
    # A headless Linux host should not start a text browser in the server's
    # terminal. macOS and Windows use their normal OS browser launchers.
    if sys.platform.startswith('linux') and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        print(f'No graphical desktop detected. Open {url} in your browser.', flush=True)
        return
    try:
        opened = webbrowser.open(url, new=2)
    except Exception:
        opened = False
    if not opened:
        print(f'Could not open a browser automatically. Open {url} manually.', flush=True)


def run_server(check=False, *, launch_browser=True):
    from dotenv import load_dotenv
    # Match the former shell launcher's .env precedence without executing shell
    # commands; use UTF-8 with optional BOM for files saved on Windows.
    credential_keys = ('MINERU_API_TOKEN', 'MINERU_TOKEN', 'FINANCIAL_DATA_DIR', 'FINANCIAL_TOKEN_FILE')
    credentials = {key: os.environ.get(key) for key in credential_keys}
    load_dotenv(ROOT / '.env', override=True, encoding='utf-8-sig')
    for key, value in credentials.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    host, port = validate_bind(os.environ)
    if check:
        import importlib
        for name in ('fastapi', 'uvicorn', 'multipart', 'fitz', 'pydantic', 'requests', 'bs4', 'xlrd', 'olefile'):
            importlib.import_module(name)
        from webapp.app import create_app
        from webapp.config import Settings
        Settings.from_env()
        print('Web dependencies, configuration and application imports are ready.')
        return 0
    import uvicorn
    url = browser_url(host, port)

    class DesktopServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            # Application startup alone is too early: opening here also
            # requires a successful socket bind, so failed starts open no tab.
            if self.started:
                print(f'Web interface: {url}', flush=True)
                if launch_browser and os.environ.get('FINANCIAL_OPEN_BROWSER', '1') != '0':
                    threading.Thread(target=open_browser, args=(url,),
                                     name='financial-open-browser', daemon=True).start()

    server = DesktopServer(uvicorn.Config('webapp.app:create_app', factory=True,
                                         host=host, port=port, workers=1))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Check dependencies/configuration without starting the service.')
    parser.add_argument('--no-install', action='store_true', help='Fail instead of installing missing web dependencies.')
    parser.add_argument('--no-browser', action='store_true', help='Start the service without opening a browser.')
    parser.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if sys.version_info < (3, 9):
        parser.error('Python 3.9 or newer is required; Python 3.11+ is recommended for new installations.')
    os.chdir(ROOT)
    # Make engine JSON/text artifacts consistent on Windows code-page locales.
    # This is inherited by the server interpreter and its OCR subprocesses.
    os.environ['PYTHONUTF8'] = '1'
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    try:
        if args.serve:
            return run_server(args.check, launch_browser=not args.no_browser)
        python = bootstrap.ensure_interpreter(ROOT, venv_python(), install=not args.no_install,
                                              extras='web', web_launcher=True)
        command = [str(python), str(Path(__file__).resolve()), '--serve']
        if args.check:
            command.append('--check')
        if args.no_browser:
            command.append('--no-browser')
        if os.name != 'nt':
            os.execv(str(python), command)
        # Windows exec replaces differently; keeping the child in the console
        # process group lets Ctrl+C reach uvicorn for graceful worker shutdown.
        process = subprocess.Popen(command, cwd=ROOT)
        try:
            return process.wait()
        except KeyboardInterrupt:
            return process.wait()
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

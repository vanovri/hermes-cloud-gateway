"""Opt-in recovery probe: check live readiness, SQLite, one model answer and owner delivery."""
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import time
import urllib.request

from live_control import readiness
from io_utils import readonly_database, response_json, run_process

MARKER = 'HERMES_RECOVERY_OK'


def _read_configured_route(home: Path) -> tuple[str | None, str | None]:
    cfg_path = home / 'config.yaml'
    if not cfg_path.is_file():
        return None, None
    try:
        import yaml
        cfg = yaml.safe_load(cfg_path.read_text(encoding='utf-8')) or {}
        model = cfg.get('model') or {}
        return model.get('provider'), model.get('default')
    except Exception:
        return None, None


def _latest_session_model(home: Path) -> str | None:
    try:
        with readonly_database(home / 'state.db') as db:
            cols = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
            if 'model' not in cols:
                return None
            order_col = 'started_at' if 'started_at' in cols else 'rowid'
            row = db.execute(f'SELECT model FROM sessions ORDER BY {order_col} DESC LIMIT 1').fetchone()
            return str(row[0]) if row and row[0] else None
    except Exception:
        return None


def probe(home):
    for _ in range(60):
        if readiness(home)['ready']:
            break
        time.sleep(2)
    else:
        raise RuntimeError('Live gateway did not become ready')
    counts = {}
    with readonly_database(home / "state.db") as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Restored SQLite integrity check failed')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('sessions', 'messages', 'delivery_obligations'):
            if table in tables:
                counts[table] = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    configured_provider, configured_model = _read_configured_route(home)
    started = time.monotonic()
    result = run_process(['hermes', 'chat', '-q',
        f'Recovery connectivity test. Reply with exactly {MARKER}. Do not use tools or change any files.',
        '--quiet', '--max-turns', '1', '--run-budget', '120', '--toolsets', 'no_mcp'],
        text=True, timeout=180, check=True)
    elapsed_seconds = round(time.monotonic() - started, 2)
    if MARKER not in result.stdout:
        raise RuntimeError('Model did not return the recovery marker')
    env = {}
    for line in (home / '.env').read_text().splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            env[key.strip()] = value.strip().strip("\"'")
    token, target = env.get('TELEGRAM_BOT_TOKEN'), env.get('TELEGRAM_HOME_CHANNEL')
    if not token or not target:
        raise RuntimeError('Owner Telegram delivery configuration is missing')
    payload = json.dumps({'chat_id': target, 'text':
        'Hermes aktif lagi. State terbaru sudah dipulihkan dan database lolos pemeriksaan integritas. '
        'Uji model berhasil. Pesan ini menguji pengiriman Telegram.'}).encode()
    request = urllib.request.Request('https://api.telegram.org/bot' + token + '/sendMessage',
                                     data=payload, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=20) as response:
        receipt = response_json(response, timeout=20)
    if receipt.get('ok') is not True or not receipt.get('result', {}).get('message_id'):
        raise RuntimeError('Telegram did not acknowledge the test message')
    evidence = {'ready': True, 'sqlite_integrity': 'ok', 'restored_counts': counts,
                'model_inference_tested': True, 'model_marker_verified': True,
                'telegram_delivery_acknowledged': True, 'message_sent': True,
                'smoke_elapsed_seconds': elapsed_seconds}
    if configured_provider:
        evidence['configured_provider'] = configured_provider
    if configured_model:
        evidence['configured_model'] = configured_model
    observed_model = _latest_session_model(home)
    if observed_model:
        evidence['observed_session_model'] = observed_model
    if configured_provider == 'antigravity-acp':
        evidence['cua_bin_found'] = bool(shutil.which('cua') or (Path.home() / '.local' / 'bin' / 'cua').is_file())
        evidence['cua_creds_found'] = bool((Path.home() / '.cua' / 'credentials.json').is_file())
    return evidence


if __name__ == '__main__':
    try:
        evidence = probe(Path.home() / '.hermes')
        conclusion = 'success'
    except Exception as exc:
        evidence = {'functional_smoke': 'failed', 'error_type': type(exc).__name__}
        conclusion = 'failure'
    print(json.dumps(evidence), flush=True)
    payload = {'name': 'Hermes recovery functional smoke', 'head_sha': os.environ['GITHUB_SHA'],
               'status': 'completed', 'conclusion': conclusion, 'external_id': os.environ['GITHUB_RUN_ID'],
               'output': {'title': 'Recovery model and Telegram test: ' + conclusion,
                          'summary': json.dumps(evidence, sort_keys=True)}}
    subprocess.run(['gh', 'api', '--method', 'POST',
                    'repos/' + os.environ['GITHUB_REPOSITORY'] + '/check-runs', '--input', '-'],
                   input=json.dumps(payload), text=True, capture_output=True, check=True, timeout=45)
    sys.exit(0 if conclusion == 'success' else 1)

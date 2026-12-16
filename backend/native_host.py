#!/usr/bin/env python3
"""Native messaging host for RU Live Voice.

Chrome / Yandex Browser start this program when the extension calls
chrome.runtime.sendNativeMessage('com.rulivevoice.launcher', {...}).
Protocol: 4-byte little-endian length + UTF-8 JSON, one request, one reply.

Commands:
  {"cmd": "status"} -> {"ok": true, "running": bool, "starting": bool}
  {"cmd": "start"}  -> starts the local engine in the background (no window)
  {"cmd": "stop"}   -> stops the engine started earlier

Nothing may be printed to stdout except protocol messages.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
HOME = Path(os.environ.get('RULIVE_HOME') or str(APP.parent))
PID_FILE = HOME / 'run_pids.json'
STAMP_FILE = HOME / 'native' / 'last_start.txt'
LOG_DIR = HOME / 'logs'
PORTS = (48765, 48766)
STARTUP_GRACE = 120          # seconds: models load before ports open
AUTOSTOP_SEC = '300'         # engine started from the browser stops itself after 5 min without viewers
IS_WIN = os.name == 'nt'


def read_message():
    raw = sys.stdin.buffer.read(4)
    if len(raw) < 4:
        return None
    size = struct.unpack('<I', raw)[0]
    if size > 1024 * 64:
        return None
    return json.loads(sys.stdin.buffer.read(size).decode('utf-8'))


def send_message(obj):
    data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
    sys.stdout.buffer.write(struct.pack('<I', len(data)) + data)
    sys.stdout.buffer.flush()


def port_open(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(('127.0.0.1', port)) == 0
    finally:
        s.close()


def running():
    return all(port_open(p) for p in PORTS)


def starting():
    try:
        return time.time() - float(STAMP_FILE.read_text(encoding='ascii').strip()) < STARTUP_GRACE
    except Exception:
        return False


def python_exe():
    if IS_WIN:
        return HOME / 'venv' / 'Scripts' / 'python.exe'
    return HOME / 'venv' / 'bin' / 'python'


def start():
    if running():
        return {'ok': True, 'running': True, 'starting': False, 'started': False}
    if starting():
        return {'ok': True, 'running': False, 'starting': True, 'started': False}
    if any(port_open(p) for p in PORTS):
        return {'ok': False, 'error': 'Порт 48765 или 48766 занят другой программой'}
    py = python_exe()
    if not py.exists():
        return {'ok': False, 'error': 'Движок не установлен: запустите установщик RU Live Voice'}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STAMP_FILE.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env['RULIVE_HOME'] = str(HOME)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['RULIVE_AUTOSTOP_SEC'] = AUTOSTOP_SEC
    log = open(LOG_DIR / 'engine.log', 'ab')
    args = [str(py), '-u', str(APP / 'run_ru_live_voice.py')]
    kw = dict(cwd=str(APP), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    if IS_WIN:
        base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            # Chrome runs native hosts inside a job object; break away so the
            # engine survives after this short-lived host exits.
            subprocess.Popen(args, creationflags=base | 0x01000000, **kw)  # CREATE_BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(args, creationflags=base, **kw)
    else:
        subprocess.Popen(args, start_new_session=True, **kw)
    STAMP_FILE.write_text(str(time.time()), encoding='ascii')
    return {'ok': True, 'running': False, 'starting': True, 'started': True}


def stop():
    try:
        ids = json.loads(PID_FILE.read_text(encoding='utf-8'))
    except Exception:
        ids = {}
    for name in ('live', 'tts', 'parent'):
        pid = ids.get(name)
        if not pid:
            continue
        try:
            if IS_WIN:
                subprocess.run(['taskkill', '/PID', str(int(pid)), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass
    try:
        PID_FILE.unlink()
    except Exception:
        pass
    try:
        STAMP_FILE.unlink()
    except Exception:
        pass
    return {'ok': True, 'running': False, 'starting': False}


def main():
    try:
        msg = read_message() or {}
        cmd = msg.get('cmd')
        if cmd == 'start':
            reply = start()
        elif cmd == 'stop':
            reply = stop()
        elif cmd == 'status':
            reply = {'ok': True, 'running': running(), 'starting': starting()}
        else:
            reply = {'ok': False, 'error': 'unknown command'}
    except Exception as e:  # never crash silently: the browser shows lastError otherwise
        reply = {'ok': False, 'error': type(e).__name__ + ': ' + str(e)[:300]}
    send_message(reply)


if __name__ == '__main__':
    main()

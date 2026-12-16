#!/usr/bin/env python3
"""Console supervisor for the two local RU Live Voice services.

Run with the installed virtualenv Python. Stops both servers when this
console is closed or when Ctrl+C is pressed.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
HOME = Path(os.environ.get('RULIVE_HOME', str(APP.parent)))
PID_FILE = HOME / 'run_pids.json'


def port_open(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex(('127.0.0.1', port)) == 0
    finally:
        s.close()


def stop_process(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def main():
    os.environ['RULIVE_HOME'] = str(HOME)
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    if port_open(48765) and port_open(48766):
        print('RU Live Voice уже запущен. Сервисы отвечают на 48765 и 48766.')
        print('Если открыт старый экземпляр, просто используйте его или закройте его окно.')
        return 0
    for port in (48765, 48766):
        if port_open(port):
            print(f'Порт {port} уже занят другим процессом. Закройте старый экземпляр RU Live Voice и повторите запуск.')
            return 2

    print('==============================================================')
    print('  RU Live Voice — живой русский перевод YouTube-эфира')
    print('==============================================================')
    print('Запускаю локальное распознавание, перевод и нейроголос…')
    print('После старта откройте эфир в Chrome или Яндекс Браузере, где')
    print('установлено расширение RU Live Voice. Голос пойдёт автоматически.')
    print('НЕ ЗАКРЫВАЙТЕ ЭТО ОКНО, пока смотрите эфир. Остановка — Ctrl+C.')
    print(flush=True)

    env = os.environ.copy()
    env['RULIVE_HOME'] = str(HOME)
    env['PYTHONIOENCODING'] = 'utf-8'
    tts = None
    live = None
    try:
        tts = subprocess.Popen([sys.executable, '-u', str(APP / 'tts_server.py')], cwd=str(APP), env=env)
        live = subprocess.Popen([sys.executable, '-u', str(APP / 'live_translate.py')], cwd=str(APP), env=env)
        try:
            PID_FILE.write_text(__import__('json').dumps({'parent': os.getpid(), 'tts': tts.pid, 'live': live.pid}), encoding='utf-8')
        except Exception:
            pass
        print('\nСервисы запускаются. Это окно можно свернуть, но не закрывать.\n', flush=True)
        while True:
            if tts.poll() is not None:
                print('TTS-сервер остановился. Код выхода:', tts.returncode)
                break
            if live.poll() is not None:
                print('Переводчик остановился. Код выхода:', live.returncode)
                break
            time.sleep(0.8)
    except KeyboardInterrupt:
        print('\nОстановка по Ctrl+C…')
    finally:
        if tts is not None and live is not None and live.poll() is not None and tts.poll() is None:
            print('Ожидаю завершения TTS-сервера…')
        stop_process(live)
        stop_process(tts)
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        print('Сервисы остановлены.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print('Ошибка запуска:', exc)
        raise

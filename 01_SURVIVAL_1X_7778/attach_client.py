"""Attach the redirect script and keep its hooks alive. Requires pip install frida."""
import argparse
import json
import signal
import threading
from pathlib import Path

import frida

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', default='com.catsbit.oxidesurvivalislans')
    parser.add_argument('--spawn', action='store_true')
    args = parser.parse_args()
    device = frida.get_usb_device(timeout=10)
    if args.spawn:
        pid = device.spawn([args.package])
    else:
        app = next((a for a in device.enumerate_applications() if a.identifier == args.package and a.pid), None)
        if app is None:
            raise SystemExit('App is not running. Start it or use --spawn.')
        pid = app.pid
    session = device.attach(pid)
    stopped = threading.Event()
    session.on('detached', lambda *unused: stopped.set())
    script = session.create_script((HERE / 'frida_redirect.js').read_text(encoding='utf-8'))

    def on_message(msg, data):
        text = msg.get('payload') if msg.get('type') == 'log' else json.dumps(msg, ensure_ascii=False)
        print(text, flush=True)

    script.on('message', on_message)
    script.load()
    if args.spawn:
        device.resume(pid)
    print(f'Attached pid={pid} package={args.package}', flush=True)
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    try:
        stopped.wait()
    finally:
        if not session.is_detached:
            session.detach()


if __name__ == '__main__':
    main()

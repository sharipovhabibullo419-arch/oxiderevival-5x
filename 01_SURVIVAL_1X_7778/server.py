"""Standalone asyncio Telepathy server for client version 369744028."""
from boot import *
import atexit
import logging.handlers
import queue
import os
from gameserver import Server
from config import *  # реэкспорт (Item и др.) для player_store.py, world.py, crafting.py
from session import Session


# Шумные записи (постройки, замки, шкафы, автосохранение) в консоль и server.log не попадают.
QUIET_LOG_PREFIXES = ('CONSTRUCTION', 'PIECE COMP', 'PIECE rotted',
                      'WORLD autosave', 'EXPLOSION FX', 'UPGRADE', 'REMOVE')


class _QuietFilter(logging.Filter):
    def filter(self, record):
        return not record.getMessage().startswith(QUIET_LOG_PREFIXES)


def main():
    if sys.platform == 'emscripten':
        # Pyodide/WASM: TCP-сокеты недоступны, поэтому сервер слушать не может.
        print('Этот сервер требует реальных TCP-сокетов. Запустите его локально: python3 server.py')
        print('В Pyodide проверка кода прошла успешно: wire и protocol_manifest встроены.')
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=7777)
    parser.add_argument('--spawn', type=float, nargs=3, default=None, metavar=('X', 'Y', 'Z'))
    parser.add_argument('--log', type=Path, default=HERE / 'server.log')
    parser.add_argument('--restart-file', type=Path, default=HERE / 'restart.request')
    args = parser.parse_args()
    # Send log records to a dedicated I/O thread: stdout and file writes must
    # never block packet handling in asyncio's main event loop.
    sinks = [logging.StreamHandler(), logging.handlers.TimedRotatingFileHandler(
        args.log, when='midnight', backupCount=7, encoding='utf-8')]
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    for handler in sinks:
        handler.addFilter(_QuietFilter())
        handler.setFormatter(formatter)
    out_queue = queue.SimpleQueue()
    queue_sink = logging.handlers.QueueHandler(out_queue)
    listener = logging.handlers.QueueListener(out_queue, *sinks, respect_handler_level=True)
    listener.start()
    atexit.register(listener.stop)
    logging.basicConfig(level=logging.INFO, handlers=[queue_sink], force=True)
    try:
        if args.restart_file.exists():
            args.restart_file.unlink()
        try:
            import coal_purge
            coal_purge.purge_all(HERE)
        except Exception:
            LOG.exception('COAL purge failed')
        server = Server(args.spawn, persistence_path=HERE/'players.json')
        async def run():
            task = asyncio.create_task(server.serve(args.host, args.port))
            while not task.done():
                await asyncio.sleep(0.5)
                if args.restart_file.exists():
                    args.restart_file.unlink()
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    return True
            await task
            return False
        while asyncio.run(run()):
            LOG.info('Restart requested by Telegram bot')
    except KeyboardInterrupt:
        LOG.info('Stopped')


if __name__ == '__main__':
    main()

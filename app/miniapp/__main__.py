import argparse

from aiohttp import web

from app.miniapp import BASE_PATH, create_app


parser = argparse.ArgumentParser(description="Локальный предпросмотр Mini App с демонстрационными данными")
parser.add_argument("--port", type=int, default=8766)
args = parser.parse_args()
print(f"Предпросмотр ПараГрафа: http://127.0.0.1:{args.port}{BASE_PATH}", flush=True)
web.run_app(create_app(preview=True), host="127.0.0.1", port=args.port, access_log=None)

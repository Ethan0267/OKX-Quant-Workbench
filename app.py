#!/usr/bin/env python3
"""Start the local web server and persistent background runner."""

import argparse
import fcntl
from pathlib import Path
import sys
import webbrowser

from okxbot.web import App, Server


def main():
    parser = argparse.ArgumentParser(description="OKX 现货量化交易台")
    parser.add_argument("--open", action="store_true", help="启动后打开浏览器")
    parser.add_argument("--port", type=int, default=8765, help="本机服务端口")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data",
                        help="工作台 SQLite 数据目录")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("端口需要在 1024 至 65535 范围内。")
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    url = f"http://127.0.0.1:{args.port}"
    lock_path = args.data_dir / "service.lock"
    lock_path.touch(mode=0o600, exist_ok=True)
    with lock_path.open("r+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            active_url = lock.read().strip()
            if not active_url.startswith("http://127.0.0.1:"):
                active_url = url
            print(f"交易台已在运行，请打开 {active_url}")
            if args.open:
                webbrowser.open(active_url)
            return 0
        try:
            app = App(args.data_dir)
            with Server(args.port, app) as server:
                lock.seek(0)
                lock.truncate()
                lock.write(url)
                lock.flush()
                app.trader.start_workers()
                print(f"交易台已启动 · {url}", flush=True)
                print("关闭浏览器可以保留运行。按 Ctrl+C 结束本机服务。", flush=True)
                if args.open:
                    webbrowser.open(url)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    print("\n本机服务已停止。", flush=True)
                finally:
                    app.trader.close()
        except OSError as exc:
            print(f"无法启动交易台（{exc.strerror or exc}）。请检查端口与本机访问权限。", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

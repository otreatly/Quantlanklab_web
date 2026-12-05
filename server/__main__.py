import argparse
from getpass import getpass
import os
from pathlib import Path

from .httpd import Service
from .store import Store


def default_database():
    default_db = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "WaterTankWeb" / "server.sqlite3"
    return Path(os.getenv("TANK_WEB_DB") or default_db)


def main():
    parser = argparse.ArgumentParser(description="水箱实验工作台 Web 服务端")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-user", help="创建登录账户")
    create.add_argument("name")
    serve = commands.add_parser("serve", help="启动 HTTP 服务")
    for cmd in (create, serve):
        cmd.add_argument("--db", default=default_database(), help="SQLite 数据文件")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--origin", default=os.getenv("TANK_WEB_ORIGIN"), help="反向代理后的公开 HTTPS 源")
    args = parser.parse_args()
    store = Store(args.db)
    try:
        if args.command == "create-user":
            pw = getpass("密码: ")
            if pw != getpass("再次输入密码: "):
                parser.error("两次输入不一致")
            store.create_user(args.name, pw)
            print("已创建登录账户。")
        else:
            service = Service((args.host, args.port), store, args.origin)
            try:
                with service:
                    print(f"已监听 {args.host}:{service.server_port}", flush=True)
                    if service.source_detail:
                        print(f"{service.source_notice}\n{service.source_detail}", flush=True)
                    service.serve_forever()
            finally:
                store.end_publication()
    except (OSError, ValueError) as exc:
        parser.exit(1, str(exc) + "\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

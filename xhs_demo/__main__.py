import argparse
import json
import os
from pathlib import Path
import sys
import threading
import time
from urllib.request import Request, urlopen

from .adapters import McpExecutor, OpenAIGenerator, PassthroughGenerator
from .core import Runner, RuntimeLock, Store
from .server import make_server, signature


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parser():
    root = argparse.ArgumentParser(description="小红书轻量Demo：原生文字、图文和指定评论")
    commands = root.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("login", help="打开独立Chrome，人工扫码一次并保存独立登录资料")
    auth.add_argument("--data-dir", default=".data")
    auth.add_argument("--timeout", type=int, default=300)
    for action in ("publish", "verify"):
        cmd = commands.add_parser(action, help="独立浏览器发布固定文案" if action == "publish" else "只读取平台结果核验，不重新发布")
        cmd.add_argument("task_file" if action == "publish" else "event_id")
        cmd.add_argument("--data-dir", default=".data")
        cmd.add_argument("--account-name", default=os.getenv("XHS_ACCOUNT_NAME", ""), required=not os.getenv("XHS_ACCOUNT_NAME"))
        if action == "publish":
            cmd.add_argument("--event-id")
            cmd.add_argument("--execute", action="store_true")
    for name in ("run", "serve"):
        command = commands.add_parser(name)
        command.add_argument("--data-dir", default=".data")
        command.add_argument("--asset-root", default=".")
        command.add_argument("--generator", choices=("passthrough", "openai"), default="passthrough")
        command.add_argument("--execute", action="store_true", help="调用真实页面执行器；发布仅自己可见")
        if name == "run":
            command.add_argument("task_file")
            command.add_argument("--event-id", help="显式指定新任务ID，例如预览后创建真实执行任务")
        else:
            command.add_argument("--port", type=int, default=8765)
    status = commands.add_parser("status")
    status.add_argument("event_id")
    status.add_argument("--data-dir", default=".data")
    send = commands.add_parser("send", help="把任务文件签名后发送给本地Webhook")
    send.add_argument("task_file")
    send.add_argument("--port", type=int, default=8765)
    return root


def main():
    args = parser().parse_args()
    try:
        if args.command == "login":
            from .browser import login
            login(args.data_dir, args.timeout)
            return 0
        if args.command in {"publish", "verify"}:
            from .browser import publish, verify
            if args.command == "publish":
                task = json.loads(Path(args.task_file).read_text())
                if args.event_id:
                    task["event_id"] = args.event_id
                result = publish(args.data_dir, task, args.account_name, args.execute)
            else:
                result = verify(args.data_dir, args.event_id, args.account_name)
            print_json(result)
            return 0 if result["status"] in {"preview_ready", "verified"} else 1
        if args.command == "send":
            secret = os.getenv("XHS_WEBHOOK_SECRET", "")
            if not secret:
                raise ValueError("需设置 XHS_WEBHOOK_SECRET")
            raw = Path(args.task_file).read_bytes()
            timestamp = str(int(time.time()))
            request = Request(f"http://127.0.0.1:{args.port}/webhook", data=raw, headers={
                "Content-Type": "application/json", "X-Bot-Timestamp": timestamp,
                "X-Bot-Signature": signature(secret, timestamp, raw),
            })
            with urlopen(request, timeout=10) as response:
                print_json(json.load(response))
            return 0
        store = Store(args.data_dir)
        if args.command == "status":
            task = store.get(args.event_id)
            if task is None:
                raise ValueError("未找到该任务")
            print_json(task)
            return 0
        with RuntimeLock(store.directory):
            store.recover()
            generator = OpenAIGenerator() if args.generator == "openai" else PassthroughGenerator()
            runner = Runner(store, generator, McpExecutor(), args.asset_root, args.execute)
            if args.command == "run":
                task = json.loads(Path(args.task_file).read_text())
                if args.event_id:
                    task["event_id"] = args.event_id
                store.enqueue(task, args.execute, args.generator)
                runner.step(task["event_id"])
                result = store.get(task["event_id"])
                print_json(result)
                return 0 if result["status"] in {"preview_ready", "submitted"} else 1
            server = make_server(store, os.getenv("XHS_WEBHOOK_SECRET", ""),
                                 args.execute, args.generator, args.port)
            stop = threading.Event()

            def work():
                while not stop.is_set():
                    if not runner.step():
                        stop.wait(0.25)

            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            print_json({"listening": f"http://127.0.0.1:{args.port}",
                        "execute_enabled": args.execute, "generator": args.generator})
            try:
                server.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                server.server_close()
                worker.join(timeout=3)
            return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print_json({"error": str(error)[:400]})
        return 1


if __name__ == "__main__":
    sys.exit(main())

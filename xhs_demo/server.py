"""Loopback-only webhook intake. No dashboard or external message broker."""

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import time
from urllib.parse import unquote

from .core import ConflictError


def signature(secret, timestamp, raw):
    return hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()


def make_server(store, secret, execute=False, generator="passthrough", port=8765):
    if not secret:
        raise ValueError("启动Webhook需要设置 XHS_WEBHOOK_SECRET")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self.respond(200, {"status": "ok", "execute_enabled": execute})
            elif self.path.startswith("/tasks/"):
                task = store.get(unquote(self.path[len("/tasks/"):]))
                self.respond(200 if task else 404, task or {"error": "task_not_found"})
            else:
                self.respond(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/webhook":
                self.respond(404, {"error": "not_found"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 262144:
                    self.respond(413, {"error": "invalid_body_size"})
                    return
                self.connection.settimeout(10)
                raw = self.rfile.read(size)
                timestamp = self.headers.get("X-Bot-Timestamp", "")
                supplied = self.headers.get("X-Bot-Signature", "")
                if (len(raw) != size or abs(time.time() - int(timestamp)) > 300
                        or not hmac.compare_digest(signature(secret, timestamp, raw), supplied)):
                    self.respond(401, {"error": "invalid_signature_or_timestamp"})
                    return
                task = json.loads(raw)
                created = store.enqueue(task, execute, generator)
                self.respond(202, {"event_id": task["event_id"], "created": created,
                                   "status": store.get(task["event_id"])["status"]})
            except ConflictError as error:
                self.respond(409, {"error": str(error)})
            except (ValueError, TypeError) as error:
                self.respond(400, {"error": str(error)})
            except Exception:
                self.respond(500, {"error": "intake_failed"})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)

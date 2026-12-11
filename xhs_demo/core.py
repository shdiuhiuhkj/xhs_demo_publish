"""One local SQLite table and a sequential pipeline, with no task framework."""

import fcntl
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class ConflictError(ValueError):
    pass


def validate(task):
    if not isinstance(task, dict) or set(task) - {"event_id", "type", "content", "comment"}:
        raise ValueError("任务只能包含 event_id、type、content、comment")
    if not isinstance(task.get("event_id"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", task["event_id"]):
        raise ValueError("event_id需为1至64位字母、数字、下划线或连字符")
    if task.get("type") not in {"publish", "reply"}:
        raise ValueError("type仅支持 publish 或 reply")
    content = task.get("content")
    if not isinstance(content, dict):
        raise ValueError("content必须为对象")
    allowed = {"format", "title", "body", "tags", "images", "source_text", "ai_generated"}
    if set(content) - allowed:
        raise ValueError("content包含不支持的字段")
    for field in ("title", "body", "source_text"):
        if not isinstance(content.get(field, ""), str):
            raise ValueError(f"{field}必须为文字")
    for field in ("tags", "images"):
        if not isinstance(content.get(field, []), list) or any(not isinstance(x, str) for x in content.get(field, [])):
            raise ValueError(f"{field}必须为文字列表")
    if not isinstance(content.get("ai_generated", False), bool):
        raise ValueError("ai_generated必须为布尔值")
    if task["type"] == "publish":
        if content.get("format") not in {"text", "images"}:
            raise ValueError("format仅支持 text（小红书原生文字）或 images（已有图片）")
        if content["format"] == "images" and not content.get("images"):
            raise ValueError("图文任务需要至少一张本地图片")
        if content["format"] == "text" and content.get("images"):
            raise ValueError("原生文字任务不同时接收图片")
    else:
        comment = task.get("comment")
        if not isinstance(comment, dict) or any(not isinstance(comment.get(k), str) or not comment[k].strip()
                                                for k in ("note_id", "comment_id", "xsec_token")):
            raise ValueError("指定评论需要 note_id、comment_id、xsec_token")
        if "text" in comment and not isinstance(comment["text"], str):
            raise ValueError("原评论text必须为文字")


class Store:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "tasks.sqlite3"
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                event_id TEXT PRIMARY KEY, target_key TEXT UNIQUE NOT NULL,
                fingerprint TEXT NOT NULL, payload TEXT NOT NULL,
                status TEXT NOT NULL, result TEXT, error TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, task, execute=False, generator="passthrough"):
        validate(task)
        payload = canonical({"task": task, "execute": execute, "generator": generator})
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        target = ("reply:" + task["comment"]["note_id"] + ":" + task["comment"]["comment_id"]
                  if execute and task["type"] == "reply" else "task:" + task["event_id"])
        with self.connect() as db:
            existing = db.execute("SELECT * FROM tasks WHERE event_id=?", (task["event_id"],)).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise ConflictError("相同event_id的内容、模式或生成器不同")
                return False
            try:
                db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                           (task["event_id"], target, fingerprint, payload, "queued", None, None, time.time(), time.time()))
            except sqlite3.IntegrityError:
                raise ConflictError("该目标评论已有任务，禁止建立第二个自动回复") from None
        return True

    def get(self, event_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM tasks WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        return {"event_id": row["event_id"], "status": row["status"],
                "result": json.loads(row["result"]) if row["result"] else None,
                "error": row["error"]}

    def claim(self, event_id=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM tasks WHERE status='queued'" +
                             (" AND event_id=?" if event_id else "") + " ORDER BY created_at LIMIT 1",
                             (event_id,) if event_id else ()).fetchone()
            if row is None:
                return None
            db.execute("UPDATE tasks SET status='generating',updated_at=? WHERE event_id=?",
                       (time.time(), row["event_id"]))
        return json.loads(row["payload"])

    def update(self, event_id, status, result=None, error=None):
        with self.connect() as db:
            db.execute("UPDATE tasks SET status=?,result=COALESCE(?,result),error=?,updated_at=? WHERE event_id=?",
                       (status, canonical(result) if result is not None else None, error, time.time(), event_id))

    def recover(self):
        with self.connect() as db:
            db.execute("UPDATE tasks SET status='unknown',error='提交期间进程退出；需查证，禁止自动重发' WHERE status='submitting'")
            db.execute("UPDATE tasks SET status='failed',error='生成期间进程退出；未开始外部提交' WHERE status='generating'")


class RuntimeLock:
    def __init__(self, directory):
        self.directory = Path(directory)

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.handle = (self.directory / "runner.lock").open("a")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.handle.close()
            raise ValueError("该数据目录已有Demo在执行，请先停止原进程") from None
        return self

    def __exit__(self, *args):
        self.handle.close()


class Runner:
    def __init__(self, store, generator, executor, asset_root, allow_execute=False):
        self.store, self.generator, self.executor = store, generator, executor
        self.asset_root = Path(asset_root).resolve()
        self.allow_execute = allow_execute

    def step(self, event_id=None):
        envelope = self.store.claim(event_id)
        if envelope is None:
            return False
        task, execute = envelope["task"], envelope["execute"]
        event_id = task["event_id"]
        submitted = False
        try:
            if envelope["generator"] != self.generator.name:
                raise ValueError("任务记录的生成器与当前配置不一致")
            if execute and not self.allow_execute:
                raise ValueError("当前进程未启用真实执行，不恢复发送任务")
            draft = self.generator.generate(task)
            if (not isinstance(draft, dict) or not isinstance(draft.get("body"), str)
                    or not draft["body"].strip() or not isinstance(draft.get("title"), str)
                    or not isinstance(draft.get("tags"), list)
                    or any(not isinstance(tag, str) for tag in draft["tags"])):
                raise ValueError("生成结果不符合标题、正文、话题结构")
            if task["type"] == "publish" and not draft["title"].strip():
                raise ValueError("作品标题不能为空")
            run_dir = self.store.directory / "runs" / event_id
            run_dir.mkdir(parents=True, exist_ok=True)
            prepared = {"content": draft["body"]}
            if task["type"] == "publish":
                if task["content"]["format"] == "text":
                    prepared.update(route="native_text", title=draft["title"],
                                    tags=draft["tags"], visibility="仅自己可见")
                else:
                    images = []
                    for source in task["content"]["images"]:
                        image = (self.asset_root / source).resolve()
                        if not image.is_relative_to(self.asset_root) or not image.is_file():
                            raise ValueError("图片必须存在且位于 --asset-root 之内")
                        with image.open("rb") as file:
                            header = file.read(16)
                        if not (header.startswith(b"\xff\xd8\xff") or header.startswith(b"\x89PNG\r\n\x1a\n")
                                or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")):
                            raise ValueError("图片文件头不符合JPEG、PNG或WEBP格式")
                        frozen = run_dir / f"asset-{len(images) + 1:02d}{image.suffix.lower()}"
                        shutil.copyfile(image, frozen)
                        images.append(str(frozen))
                    prepared.update(route="image_text", title=draft["title"], images=images,
                                    tags=draft["tags"], visibility="仅自己可见")
                prepared["is_ai_generated"] = (self.generator.name == "openai" or task["content"].get("ai_generated", False))
            snapshot = {"task_type": task["type"], "draft": draft, "prepared": prepared,
                        "generator": self.generator.name, "executed": False}
            (run_dir / "preview.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2))
            self.store.update(event_id, "preview_ready", snapshot)
            if execute:
                self.executor.preflight(task)
                self.store.update(event_id, "submitting", snapshot)
                submitted = True
                receipt = self.executor.submit(task, prepared)
                self.store.update(event_id, "submitted", {**snapshot, "executed": True,
                                  "receipt": receipt, "verified_visible": False,
                                  "message": "执行器已返回回执，仍需在平台核验实际结果"})
        except Exception as error:
            status = "unknown" if submitted else ("blocked" if execute else "failed")
            uncertain = {**snapshot, "executed": None, "submission_attempted": True} if submitted else None
            self.store.update(event_id, status, result=uncertain, error=str(error)[:400])
        return True

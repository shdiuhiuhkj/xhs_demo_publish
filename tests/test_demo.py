import json
import base64
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from xhs_demo.adapters import McpExecutor, OpenAIGenerator, PassthroughGenerator
from xhs_demo.core import ConflictError, Runner, RuntimeLock, Store
from xhs_demo.server import make_server, signature

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aGI0AAAAASUVORK5CYII=")


def task(event_id="test-001"):
    return {"event_id": event_id, "type": "publish", "content": {
        "format": "text", "title": "先完成一小步", "body": "把事情做小。\n先跑通，再改进。", "tags": []}}


class FakeExecutor:
    def __init__(self, fail=False):
        self.fail, self.preflights, self.submits = fail, 0, 0

    def preflight(self, task):
        self.preflights += 1

    def submit(self, task, prepared):
        self.submits += 1
        if self.fail:
            raise TimeoutError("提交超时")
        return {"status": "submitted"}


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state")

    def tearDown(self):
        self.temp.cleanup()

    def runner(self, executor=None, allow_execute=False):
        return Runner(self.store, PassthroughGenerator(), executor or FakeExecutor(),
                      self.root, allow_execute=allow_execute)

    def test_native_text_preview_keeps_text_and_creates_no_images(self):
        executor = FakeExecutor()
        self.store.enqueue(task())
        self.runner(executor).step()
        result = self.store.get("test-001")
        self.assertEqual(result["status"], "preview_ready")
        self.assertFalse(result["result"]["executed"])
        self.assertEqual(executor.preflights + executor.submits, 0)
        self.assertEqual(result["result"]["prepared"]["route"], "native_text")
        self.assertNotIn("images", result["result"]["prepared"])
        self.assertEqual(list((self.store.directory / "runs" / "test-001").iterdir()),
                         [self.store.directory / "runs" / "test-001" / "preview.json"])

    def test_native_text_never_calls_image_only_mcp_endpoint(self):
        executor = McpExecutor()
        with patch.object(executor, "call") as call:
            with self.assertRaises(ValueError):
                executor.preflight(task())
            with self.assertRaises(ValueError):
                executor.submit(task(), {"route": "native_text", "content": "正文"})
            call.assert_not_called()

    def test_repeated_event_runs_once_and_changed_payload_conflicts(self):
        executor = FakeExecutor()
        self.assertTrue(self.store.enqueue(task(), execute=True))
        self.assertFalse(self.store.enqueue(task(), execute=True))
        runner = self.runner(executor, True)
        runner.step()
        runner.step()
        self.assertEqual(executor.submits, 1)
        modified = task()
        modified["content"]["body"] = "不同的内容"
        with self.assertRaises(ConflictError):
            self.store.enqueue(modified, execute=True)

    def test_submission_timeout_is_unknown_and_never_retried(self):
        executor = FakeExecutor(fail=True)
        self.store.enqueue(task(), execute=True)
        runner = self.runner(executor, True)
        runner.step()
        self.assertEqual(self.store.get("test-001")["status"], "unknown")
        self.assertIsNone(self.store.get("test-001")["result"]["executed"])
        self.store.recover()
        runner.step()
        self.assertEqual(executor.submits, 1)

    def test_recovery_distinguishes_generation_from_submission(self):
        self.store.enqueue(task("before"))
        self.store.enqueue(task("during"))
        self.store.update("before", "generating")
        self.store.update("during", "submitting")
        self.store.recover()
        self.assertEqual(self.store.get("before")["status"], "failed")
        self.assertEqual(self.store.get("during")["status"], "unknown")

    def test_preview_process_cannot_send_previously_queued_execute_task(self):
        executor = FakeExecutor()
        self.store.enqueue(task(), execute=True)
        self.runner(executor).step()
        self.assertEqual(self.store.get("test-001")["status"], "blocked")
        self.assertEqual(executor.submits, 0)

    def test_image_path_escape_is_rejected(self):
        outside = self.root / "outside.jpg"
        outside.write_bytes(PNG)
        restricted = self.root / "assets"
        restricted.mkdir()
        source = task()
        source["content"].update(format="images", images=[str(outside)])
        self.store.enqueue(source)
        Runner(self.store, PassthroughGenerator(), FakeExecutor(), restricted).step()
        self.assertEqual(self.store.get("test-001")["status"], "failed")

    def test_images_are_copied_to_task_snapshot(self):
        image = self.root / "input.jpg"
        image.write_bytes(PNG)
        source = task()
        source["content"].update(format="images", images=[str(image)])
        self.store.enqueue(source)
        self.runner().step()
        saved = Path(self.store.get("test-001")["result"]["prepared"]["images"][0])
        before = saved.read_bytes()
        image.write_bytes(b"changed")
        self.assertEqual(saved.read_bytes(), before)

    def test_same_state_directory_cannot_have_two_runtimes(self):
        with RuntimeLock(self.store.directory):
            with self.assertRaises(ValueError):
                with RuntimeLock(self.store.directory):
                    self.fail("second runtime acquired lock")

    def test_reply_is_unique_by_comment_even_with_different_event_ids(self):
        source = {"event_id": "reply-1", "type": "reply", "content": {"body": "谢谢"},
                  "comment": {"note_id": "note", "comment_id": "comment", "xsec_token": "token"}}
        self.store.enqueue(source, execute=True)
        source["event_id"] = "reply-2"
        with self.assertRaises(ConflictError):
            self.store.enqueue(source, execute=True)

    def test_webhook_verifies_signature_deduplicates_and_rejects_conflicts(self):
        server = make_server(self.store, "test-secret", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        def send(payload, valid=True, timestamp=None):
            raw = json.dumps(payload).encode()
            stamp = timestamp or str(int(time.time()))
            request = Request(base + "/webhook", data=raw, headers={
                "X-Bot-Timestamp": stamp,
                "X-Bot-Signature": signature("test-secret", stamp, raw) if valid else "invalid"})
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        try:
            with self.assertRaises(HTTPError) as error:
                send(task(), valid=False)
            self.assertEqual(error.exception.code, 401)
            error.exception.close()
            with self.assertRaises(HTTPError) as error:
                send(task(), timestamp=str(int(time.time()) - 600))
            self.assertEqual(error.exception.code, 401)
            error.exception.close()
            self.assertEqual(send(task()), (202, {"event_id": "test-001", "created": True, "status": "queued"}))
            self.assertFalse(send(task())[1]["created"])
            changed = task()
            changed["content"]["body"] = "changed"
            with self.assertRaises(HTTPError) as error:
                send(changed)
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            self.assertEqual(self.store.get("test-001")["status"], "queued")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_executor_rejects_wrong_account_before_send(self):
        with patch.dict("os.environ", {"XHS_ACCOUNT_ID": "expected"}):
            executor = McpExecutor()
            with patch.object(executor, "call", return_value={"is_logged_in": True, "user_id": "different"}) as call:
                with self.assertRaises(ValueError):
                    source = task()
                    source["content"].update(format="images", images=["unused.png"])
                    executor.preflight(source)
                self.assertEqual(call.call_count, 1)

    def test_model_adapter_uses_responses_schema_and_parses_output(self):
        source = task()
        source["content"]["source_text"] = "只保留输入事实"
        response = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps({"title": "标题", "body": "正文", "tags": []})}]}]}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key", "XHS_MODEL": "test-model"}):
            with patch("xhs_demo.adapters.request_json", return_value=response) as call:
                self.assertEqual(OpenAIGenerator().generate(source)["body"], "正文")
                body = call.call_args.args[1]
                self.assertEqual(body["text"]["format"]["type"], "json_schema")
                self.assertFalse(body["store"])
                self.assertNotIn("xsec_token", body["input"])


if __name__ == "__main__":
    unittest.main()

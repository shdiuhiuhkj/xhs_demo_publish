from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from xhs_demo.browser import publish, verify
from xhs_demo.core import Store


def fixed_task():
    return {"event_id": "standalone-test", "type": "publish", "content": {
        "format": "text", "title": "发布链路测试", "body": "固定测试正文。", "tags": []}}


@contextmanager
def fake_browser(directory):
    context = SimpleNamespace(new_page=lambda: SimpleNamespace())
    yield context, SimpleNamespace(context=context)


class BrowserPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_publish_requires_independent_verification_before_success(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.submit.return_value = {"ack": True}
            factory.return_value.verify.return_value = {"verified": True, "note_id": "note-1", "visibility": "仅自己可见"}
            result = publish(self.root, fixed_task(), "账号", execute=True)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["result"]["note_id"], "note-1")
            self.assertEqual(result["result"]["receipt"], {"ack": True})
            factory.return_value.prepare.assert_called_once()
            factory.return_value.submit.assert_called_once()
            factory.return_value.verify.assert_called_once()
            repeated = publish(self.root, fixed_task(), "账号", execute=True)
            self.assertEqual(repeated["status"], "verified")
            factory.return_value.submit.assert_called_once()

    def test_prepare_failure_cannot_submit(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.prepare.side_effect = RuntimeError("账号不符")
            result = publish(self.root, fixed_task(), "账号", execute=True)
            self.assertEqual(result["status"], "blocked")
            factory.return_value.submit.assert_not_called()

    def test_submission_timeout_is_not_retried(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.submit.side_effect = TimeoutError("回执超时")
            result = publish(self.root, fixed_task(), "账号", execute=True)
            self.assertEqual(result["status"], "unknown")
            self.assertIsNone(result["result"]["executed"])
            publish(self.root, fixed_task(), "账号", execute=True)
            factory.return_value.submit.assert_called_once()

    def test_verification_failure_keeps_receipt_and_never_resubmits(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.submit.return_value = {"ack": True}
            factory.return_value.verify.side_effect = RuntimeError("平台记录暂不可读")
            result = publish(self.root, fixed_task(), "账号", execute=True)
            self.assertEqual(result["status"], "unknown")
            self.assertTrue(result["result"]["executed"])
            self.assertEqual(result["result"]["receipt"], {"ack": True})
            publish(self.root, fixed_task(), "账号", execute=True)
            factory.return_value.submit.assert_called_once()

    def test_ambiguous_verdict_cannot_be_marked_verified(self):
        for verdict in ({"verified": False, "note_id": "note-1"}, {"verified": True}):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
                    factory.return_value.verify.return_value = verdict
                    result = publish(directory, fixed_task(), "账号", execute=True)
                    self.assertEqual(result["status"], "unknown")

    def test_read_only_verification_cannot_change_note_identity(self):
        store = Store(self.root)
        store.enqueue(fixed_task(), execute=True)
        store.update("standalone-test", "verified", {"verified": True, "note_id": "note-1"})
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.verify.return_value = {"verified": True, "note_id": "note-2"}
            with self.assertRaisesRegex(RuntimeError, "作品ID"):
                verify(self.root, "standalone-test", "账号")
            self.assertEqual(store.get("standalone-test")["result"]["note_id"], "note-1")
            factory.return_value.submit.assert_not_called()

    def test_verify_command_reads_only(self):
        store = Store(self.root)
        store.enqueue(fixed_task(), execute=True)
        store.update("standalone-test", "unknown")
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.verify.return_value = {"verified": True, "note_id": "note-2"}
            result = verify(self.root, "standalone-test", "账号")
            self.assertEqual(result["status"], "verified")
            factory.return_value.submit.assert_not_called()
            factory.return_value.prepare.assert_not_called()

    def test_crash_during_submission_persists_intent(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            factory.return_value.submit.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                publish(self.root, fixed_task(), "账号", execute=True)
        store = Store(self.root)
        self.assertEqual(store.get("standalone-test")["status"], "submitting")
        store.recover()
        self.assertEqual(store.get("standalone-test")["status"], "unknown")

    def test_preview_has_no_submit_or_verify(self):
        with patch("xhs_demo.browser.browser_session", fake_browser), patch("xhs_demo.browser.NativePublisher") as factory:
            result = publish(self.root, fixed_task(), "账号", execute=False)
            self.assertEqual(result["status"], "preview_ready")
            factory.return_value.submit.assert_not_called()
            factory.return_value.verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()

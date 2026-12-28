"""开工检查离线测试。只使用隔离的个人目录和模拟网络。"""
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake"))
from scripts import preflight


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = self.mock(patch.object(os, "environ", {"CODEX_HOME": str(self.root)}))
        self.connect = self.mock(patch.object(socket, "create_connection"))
        self.context = self.mock(patch.object(ssl, "create_default_context"))
        tls = self.context.return_value.wrap_socket.return_value.__enter__.return_value
        tls.version.return_value = "TLSv1.3"
        self.request = self.mock(patch.object(preflight.seed_audio, "request",
                                              side_effect=AssertionError("不应调用配音服务")))
        self.config = self.root / "示例.json"
        self.config.write_text('{"api_key":"fake-offline-value"}', encoding="utf-8")

    def mock(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def tearDown(self):
        self.request.assert_not_called()

    def test_link_idempotent_does_not_copy_secret_or_replace_account(self):
        self.assertEqual(preflight.link_seed(self.config), "linked")
        self.assertEqual(preflight.link_seed(self.config), "unchanged")
        second = self.root / "另一个.json"
        second.write_text('{"api_key":"other-fake"}', encoding="utf-8")
        self.assertEqual(preflight.link_seed(second), "already_configured_or_conflict")
        link = preflight.seed_audio.config_pointer()
        self.assertEqual(link.read_text(encoding="utf-8").strip(), str(self.config.resolve()))
        report = preflight.inspect({"seed"}, self.root)
        self.assertEqual(report["checks"]["seed_config"]["source"], "user_pointer")
        self.assertNotIn("fake-offline-value", json.dumps(report))
        self.assertNotIn(str(self.root), json.dumps(report, ensure_ascii=False))

    def test_invalid_config_not_linked(self):
        self.config.write_text("{}", encoding="utf-8")
        self.assertEqual(preflight.link_seed(self.config), "invalid_config")
        self.assertFalse(preflight.seed_audio.config_pointer().exists())
        self.connect.assert_not_called()

    def test_local_checks_cannot_claim_mcp_or_generation_auth(self):
        with patch.object(preflight, "tool_status", return_value={"status": "ok"}):
            skill = self.root / "skills" / "jianying-create" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.touch()
            report = preflight.inspect({"seed", "hifly", "jianying"}, self.root, self.config)
        self.assertEqual(report["status"], "host_checks_required")
        self.assertEqual(report["host_checks_required"], ["hifly", "jianying"])
        self.assertEqual(report["seed_generation_auth"], "untested")
        self.connect.assert_called_once_with(("openspeech.bytedance.com", 443), timeout=8)
        self.assertEqual(self.context.return_value.wrap_socket.call_args.kwargs["server_hostname"],
                         "openspeech.bytedance.com")
        self.connect.return_value.__enter__.return_value.sendall.assert_not_called()

    def test_review_skips_unneeded_checks(self):
        with patch.object(preflight, "tool_status") as tool, \
                patch.object(preflight.seed_audio, "credential_status") as key:
            report = preflight.inspect({"review"}, self.root)
        self.assertEqual(report["status"], "local_checks_ok")
        self.assertEqual(set(report["checks"]), {"python", "workspace"})
        tool.assert_not_called()
        key.assert_not_called()
        self.connect.assert_not_called()

    def test_failures_reported_together(self):
        with patch.object(preflight.shutil, "which", return_value=None):
            self.connect.side_effect = socket.gaierror()
            report = preflight.inspect({"seed"}, self.root / "missing")
        self.assertEqual(report["status"], "blocked")
        self.assertCountEqual(report["blockers"],
                              ["workspace", "ffmpeg", "ffprobe", "seed_config", "seed_tls"])
        self.assertEqual(report["checks"]["seed_tls"]["status"], "dns_error")

    def test_tls_errors_are_not_success(self):
        for error, status in [(ssl.SSLCertVerificationError(), "tls_error"),
                              (TimeoutError(), "timeout"), (OSError(), "connect_error")]:
            self.connect.side_effect = error
            self.assertEqual(preflight.seed_transport()["status"], status)


if __name__ == "__main__":
    unittest.main()

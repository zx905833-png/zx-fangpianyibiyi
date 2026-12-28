"""Seed-Audio 批量配音离线测试。请求全部拦在本地，不读取账号配置。"""
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake"))
from scripts import seed_audio


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, SEED_AUDIO_API_KEY="offline-test")
        self.addCleanup(env.stop)
        env.start()
        api = patch.object(seed_audio, "request")
        self.addCleanup(api.stop)
        self.request = api.start()
        ref = self.root / "样本.wav"
        with wave.open(str(ref), "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", "NONE"))
            wav.writeframes(b"\x10\x00\xf0\xff" * 24000)
        audio = base64.b64encode(ref.read_bytes()).decode()
        self.success = (200, "offline", json.dumps({"audio": audio}).encode())
        self.manifest = self.root / "配音清单.json"
        self.ids = [f"P{i:04d}" for i in (4, 2, 7, 1, 5, 3, 8, 6)]
        self.segments = []
        for key in self.ids:
            line = self.root / f"{key}.txt"
            line.write_text(f"模拟台词 {key}", encoding="utf-8")
            self.segments.append(dict(id=key, text=line.name, reference=ref.name, speed=1.0))
        self.save_manifest()

    def save_manifest(self):
        data = {"output": "配音_v1", "segments": self.segments}
        self.manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def preflight(self, **options):
        result = seed_audio.run_batch(self.manifest, **options)
        self.assertEqual(result["status"], "preflight")
        self.request.assert_not_called()
        return result["fingerprint"]

    def check_parallelism(self, limit, **options):
        fingerprint = self.preflight(**options)
        lock = threading.Lock()
        ready = threading.Event()
        second_returned = threading.Event()
        active = peak = 0
        completed = []

        def respond(url, payload, headers):
            nonlocal active, peak
            prompt = json.loads(payload)["text_prompt"]
            key = next(k for k in self.ids if k in prompt)
            with lock:
                active += 1
                peak = max(peak, active)
                if active == limit:
                    ready.set()
            # 逼出首轮实际并发数，并让第二段先返回，不依赖 sleep 猜测调度。
            if not ready.wait(5):
                raise TimeoutError
            if limit > 1 and key == self.ids[0] and not second_returned.wait(5):
                raise TimeoutError
            with lock:
                completed.append(key)
                active -= 1
                if key == self.ids[1]:
                    second_returned.set()
            return self.success

        self.request.side_effect = respond
        result = seed_audio.run_batch(self.manifest, submit=fingerprint, **options)
        self.assertEqual(result["status"], "wav_saved")
        self.assertEqual(peak, limit)
        self.assertCountEqual(completed, self.ids)
        if limit > 1:
            self.assertLess(completed.index(self.ids[1]), completed.index(self.ids[0]))
        self.assertEqual([row["id"] for row in result["items"]], self.ids)
        self.request.reset_mock()
        saved = seed_audio.run_batch(self.manifest, **options)
        self.assertEqual(len(saved["items"]), len(self.ids))
        self.assertTrue(all(row["reused"] for row in saved["items"]))
        seed_audio.run_batch(self.manifest, submit=fingerprint, **options)
        self.request.assert_not_called()

    def test_default_five(self):
        self.check_parallelism(5)

    def test_two_workers(self):
        self.check_parallelism(2, workers=2)

    def test_single_worker(self):
        self.check_parallelism(1, workers=1)

    def test_only_missing_segments_submitted(self):
        all_segments = self.segments
        self.segments = all_segments[:6]
        self.save_manifest()
        self.request.return_value = self.success
        result = seed_audio.run_batch(self.manifest, submit=self.preflight())
        self.assertEqual(result["status"], "wav_saved")
        previous_ids = [item["request_id"] for item in result["items"]]
        self.request.reset_mock()
        self.segments = all_segments
        self.save_manifest()
        plan = seed_audio.run_batch(self.manifest)
        self.assertEqual(plan["counts"], {"wav_saved": 6, "preflight": 2})
        result = seed_audio.run_batch(self.manifest, submit=plan["fingerprint"])
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual([item["request_id"] for item in result["items"][:6]], previous_ids)
        self.assertEqual(result["counts"], {"wav_saved": 8})

    def test_broken_input_blocks_preflight_without_charge(self):
        (self.root / self.segments[-1]["text"]).unlink()
        result = seed_audio.run_batch(self.manifest, submit="not-a-plan")
        self.assertEqual(result["status"], "batch_blocked")
        self.assertEqual(result["items"][-1]["id"], self.ids[-1])
        self.assertFalse((self.root / "配音_v1").exists())
        self.request.assert_not_called()

    def test_concurrency_change_requires_new_preflight(self):
        fingerprint = self.preflight()
        result = seed_audio.run_batch(self.manifest, workers=2, submit=fingerprint)
        self.assertEqual(result["status"], "fingerprint_mismatch")
        self.request.assert_not_called()

    def test_changed_text_blocks_entire_submission(self):
        fingerprint = self.preflight()
        (self.root / self.segments[-1]["text"]).write_text("修改过的台词", encoding="utf-8")
        result = seed_audio.run_batch(self.manifest, submit=fingerprint)
        self.assertEqual(result["status"], "fingerprint_mismatch")
        self.request.assert_not_called()

    def test_workers_and_duplicate_ids(self):
        for limit in (0, 6):
            with self.assertRaises(ValueError):
                seed_audio.run_batch(self.manifest, workers=limit)
        self.segments[-1]["id"] = self.ids[0]
        self.save_manifest()
        with self.assertRaises(ValueError):
            seed_audio.run_batch(self.manifest)
        self.request.assert_not_called()

    def check_interruption(self, failure, status):
        fingerprint = self.preflight(workers=1)
        self.request.side_effect = [self.success, failure]
        result = seed_audio.run_batch(self.manifest, workers=1, submit=fingerprint)
        expected = ["wav_saved", status] + ["not_submitted"] * (len(self.ids) - 2)
        self.assertEqual([item["status"] for item in result["items"]], expected)
        self.assertEqual(self.request.call_count, 2)
        seed_audio.run_batch(self.manifest, workers=1, submit=fingerprint)
        self.assertEqual(self.request.call_count, 2)

    def test_rate_limit_stops_dispatch(self):
        self.check_interruption((429, "limited", b"{}"), "provider_error")

    def test_five_in_flight_keep_receipts_after_rate_limit(self):
        started = threading.Barrier(5, timeout=5)
        release = threading.Event()
        real_wait = seed_audio.wait

        def respond(url, payload, headers):
            started.wait()
            if self.ids[0] in json.loads(payload)["text_prompt"]:
                return 429, "limited", b"{}"
            if not release.wait(5):
                raise TimeoutError
            return self.success

        def wait_for_results(active, **kwargs):
            # 首次返回 429 后才放行另外四段，确保测试覆盖仍有在途任务的情况。
            if len(active) == 4:
                release.set()
            return real_wait(active, **kwargs)

        self.request.side_effect = respond
        with patch.object(seed_audio, "wait", side_effect=wait_for_results):
            result = seed_audio.run_batch(self.manifest, submit=self.preflight())
        self.assertEqual(result["status"], "batch_incomplete")
        self.assertEqual(result["counts"], {"provider_error": 1, "wav_saved": 4, "not_submitted": 3})
        self.assertEqual(self.request.call_count, 5)
        for key in self.ids[:5]:
            receipt = self.root / "配音_v1" / key / "receipt.json"
            saved = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(saved["http_status"], 429 if key == self.ids[0] else 200)
        for key in self.ids[5:]:
            self.assertFalse((self.root / "配音_v1" / key).exists())

    def test_timeout_not_retried(self):
        self.check_interruption(TimeoutError(), "outcome_unknown")


class CredentialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"CODEX_HOME": str(self.root)}
        env = patch.object(seed_audio.os, "environ", self.env)
        self.addCleanup(env.stop)
        env.start()
        api = patch.object(seed_audio, "request", return_value=(403, "", b""))
        self.addCleanup(api.stop)
        self.request = api.start()
        self.pointer = self.root / "video-remake" / "seed-config.path"
        self.pointer.parent.mkdir()
        self.file = self.root / "本地 配置.json"
        self.file.write_text('{"api_key":"offline-file"}', encoding="utf-8-sig")

    def check_status(self, status, source, config=None):
        self.assertEqual(seed_audio.credential_status(config), {"status": status, "source": source})
        self.request.assert_not_called()

    def test_priority_and_missing_sources(self):
        self.assertEqual(seed_audio.config_pointer(), self.pointer)
        self.check_status("missing", "none")
        self.pointer.write_text(str(self.file) + "\n", encoding="utf-8-sig")
        self.check_status("configured", "user_pointer")
        self.env["SEED_AUDIO_CONFIG"] = str(self.root / "missing.json")
        self.check_status("missing", "config_env")
        self.env["SEED_AUDIO_CONFIG"] = str(self.file)
        self.check_status("configured", "config_env")
        self.env["SEED_AUDIO_API_KEY"] = "offline-environment"
        self.check_status("configured", "environment")
        self.check_status("missing", "explicit", self.root / "missing.json")
        self.check_status("configured", "explicit", self.file)

    def test_invalid_pointer_and_key_do_not_fall_back(self):
        for value in ("", "relative.json", f"{self.file}\n{self.file}"):
            self.pointer.write_text(value, encoding="utf-8")
            self.check_status("invalid", "user_pointer")
        self.pointer.write_text(str(self.root / "absent.json"), encoding="utf-8")
        self.check_status("missing", "user_pointer")
        self.env["SEED_AUDIO_CONFIG"] = str(self.file)
        for bad in ("", "  ", "key\r\nbad", "raw\x00", "非 ASCII"):
            self.env["SEED_AUDIO_API_KEY"] = bad
            self.check_status("invalid", "environment")
        self.env["SEED_AUDIO_API_KEY"] = "offline-environment"
        for data in ("{", "[]", "{}", '{"api_key": 123}', '{"api_key":"cross\\nline"}'):
            self.file.write_text(data, encoding="utf-8")
            self.check_status("invalid", "explicit", self.file)

    def test_offline_preflight_and_approved_generation_use_expected_source(self):
        self.pointer.write_text(str(self.file), encoding="utf-8")
        line, ref = self.root / "line.txt", self.root / "ref.wav"
        line.write_text("测试", encoding="utf-8")
        with wave.open(str(ref), "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", "NONE"))
            wav.writeframes(b"\x10\x00\xf0\xff" * 20)
        import argparse
        args = argparse.Namespace(text=line, reference=ref, directory=self.root / "output",
                                  speed=1.0, submit=None, config=None)
        with patch.object(seed_audio, "_credential", side_effect=AssertionError("预检读取了凭据")):
            plan = seed_audio.run(args)
        args.submit = plan["fingerprint"]
        self.env["SEED_AUDIO_API_KEY"] = "\n"
        self.assertEqual(seed_audio.run(args)["status"], "invalid_key")
        self.request.assert_not_called()
        del self.env["SEED_AUDIO_API_KEY"]
        response = seed_audio.run(args)
        self.assertEqual(response["status"], "provider_error")
        self.assertEqual(self.request.call_args.args[2]["X-Api-Key"], "offline-file")
        raw = (args.directory / "receipt.json").read_text(encoding="utf-8")
        self.assertNotIn("offline-file", raw)
        self.assertNotIn(self.file.name, raw)


if __name__ == "__main__":
    unittest.main()

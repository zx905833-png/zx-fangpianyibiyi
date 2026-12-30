"""模拟识别器核对离线逐词格式，合成延迟音轨检查主轨时间原点。"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace as Row
import unittest
from unittest.mock import Mock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake" / "scripts"))
import presenter_words as pw


class PresenterWordsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.video = self.root / "主轨.mp4"
        self.video.touch()
        self.output = self.root / "逐词.json"
        for f in ("model.bin", "config.json", "tokenizer.json"):
            (self.root / f).write_bytes(b"stub")

    def test_current_track_times_and_local_model(self):
        engine = Mock()
        word = Row(start=75.4567, end=75.645, word="風")
        segment = Row(start=75.4, end=75.711, text="風。", words=[word])
        engine.return_value.transcribe.return_value = (iter([segment]), None)
        conv = Row(convert=lambda text: text.replace("風", "风"))
        with patch.object(pw, "load_tools", return_value=(MagicMock(), engine, conv)), \
                patch.object(pw, "pcm", return_value=b"\x00\x00"):
            pw.build(self.video, self.output, self.root, "cpu")
        self.assertTrue(engine.call_args.kwargs["local_files_only"])
        self.assertTrue(engine.return_value.transcribe.call_args.kwargs["word_timestamps"])
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8")),
                         [[75.4, 75.711, "风。", [[75.457, 75.645, "风"]]]])

    def test_existing_output_and_incomplete_model_block_loading(self):
        with patch.object(pw, "load_tools") as loading:
            with self.assertRaisesRegex(ValueError, "已存在"):
                pw.build(self.video, self.video, self.root, "cpu")
            (self.root / "tokenizer.json").write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "tokenizer.json"):
                pw.build(self.video, self.output, self.root, "cpu")
            loading.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_no_usable_times_fail(self):
        engine = Mock()
        for rows in ([], [Row(start=0.1, text="一句话", words=None)]):
            engine.transcribe.return_value = (rows, None)
            with self.assertRaises(ValueError):
                pw.transcribe(engine, None, str)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需 FFmpeg")
    def test_delayed_audio_is_not_pulled_to_zero(self):
        video = self.root / "延迟.mov"
        subprocess.run([*pw.qc.FFMPEG, "-f", "lavfi", "-i", "color=s=96x54:d=1:r=10",
                        "-itsoffset", "0.25", "-f", "lavfi", "-i", "sine=frequency=600:d=0.5",
                        "-c:v", "mpeg4", "-c:a", "pcm_s16le", video], check=True, timeout=20)
        signal = pw.pcm(video)
        self.assertFalse(any(signal[:7600]))
        self.assertTrue(any(signal[8200:10000]))
        self.assertAlmostEqual(len(signal) / 32000, 0.75, delta=0.01)


if __name__ == "__main__":
    unittest.main()

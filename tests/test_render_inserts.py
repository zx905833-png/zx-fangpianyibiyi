"""合成样片验证透明轨切点、原声保留与拒绝未确认输入。"""
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "render_inserts.py"
FIELDS = "shot_id source_in_ms source_out_ms output_in_ms output_out_ms action note".split()
FF = ["ffmpeg", "-nostdin", "-v", "error", "-n"]


def write(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([header, *rows])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class TestRenderInserts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.source = cls.root / "原片.mp4"
        cls.base = cls.root / "确认主轨.mp4"
        # 原片只有第 3 帧为红色。取前一帧或后一帧都会错误地取到绿色。
        for path, vf, hz, rate in (
                (cls.source, "color=green:s=64x64,drawbox=c=red:t=fill:enable='eq(n,3)'", "300", "25"),
                (cls.base, "color=blue:s=96x54", "600", "30000/1001")):
            graph = vf.replace(",", f":r={rate}:d=1,", 1) if "," in vf else vf + f":r={rate}:d=1"
            subprocess.run([*FF, "-f", "lavfi", "-i", graph, "-f", "lavfi", "-i",
                            f"sine=frequency={hz}:duration=1", "-c:v", "libx264", "-c:a", "aac",
                            path], check=True, timeout=30)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "复核"
        self.csv = Path(tmp.name) / "素材.csv"

    def cli(self, *options, success=False):
        proc = subprocess.run([sys.executable, "-X", "utf8", "-B", SCRIPT, self.source, self.base,
                               self.csv, self.dest, *options], capture_output=True, timeout=40)
        text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        self.assertNotIn("Traceback", text)
        self.assertEqual(proc.returncode == 0, success, text)
        return text

    def test_single_frame_alpha_preview_and_audio(self):
        write(self.csv, FIELDS, [
            ["B", 200, 400, 400, 601, "保留", "不同帧率"],
            ["A", 120, 153, 167, 200, "保留", "单帧"],
        ])
        self.cli("--preview", success=True)
        overlay = self.dest / "overlay.mov"
        preview = self.dest / "preview.mp4"
        cuts = json.loads((self.dest / "cuts.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["src"], r["stop"], r["start"], r["end"]) for r in cuts],
                         [(3, 4, 5, 6), (5, 10, 12, 18)])
        alpha = subprocess.check_output([*FF, "-i", overlay, "-vf", "alphaextract,format=gray",
                                         "-f", "rawvideo", "-"], timeout=20)
        self.assertEqual(len(alpha), 96 * 54 * 30)
        for i in range(30):
            self.assertEqual(set(alpha[i*5184:(i+1)*5184]), {255 if i == 5 or 12 <= i < 18 else 0})
        self.assertEqual(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a",
                                                  "-show_entries", "stream=index", overlay]), b"")
        rgb = subprocess.check_output([*FF, "-i", preview, "-pix_fmt", "rgb24",
                                       "-f", "rawvideo", "-"], timeout=20)
        for i in (4, 5, 6):
            center = (i*5184 + 27*96 + 48)*3
            r, g, b = rgb[center:center+3]
            self.assertGreater(r-b if i == 5 else b-r, 150)
        def sound(path):
            return subprocess.check_output([*FF, "-i", path, "-map", "0:a", "-c:a", "copy",
                                            "-f", "hash", "-hash", "SHA256", "-"])
        self.assertEqual(sound(self.base), sound(preview))
        self.assertNotEqual(sound(self.source), sound(preview))
        self.assertIn("已存在", self.cli())

    def test_trim_or_retime_needs_confirmation(self):
        write(self.csv, FIELDS, [["A", 120, 160, 0, 200, "保留", "延长"]])
        self.assertIn("--allow-retime", self.cli())
        self.assertFalse(self.dest.exists())
        self.cli("--allow-retime", success=True)

    def test_voice_blocks_and_invalid_actions(self):
        voices = self.csv.parent / "voices.csv"
        write(voices, ("voice_id speaker source_in_ms source_out_ms content picture output_in_ms "
                        "output_out_ms status picture_check evidence").split(),
              [["V1", "受访者", 100, 300, "测试", "仅排原声", 600, 800, "完整保留", "已剪除原画", "已实听"]])
        for a, b in ((120, 0), (400, 620)):
            write(self.csv, FIELDS, [["A", a, a+100, b, b+100, "保留", "重叠"]])
            self.assertIn("仅排原声", self.cli("--voices", voices))
        for action in ("候选", "待核实"):
            write(self.csv, FIELDS, [["A", 0, 100, 0, 100, action, ""]])
            self.assertIn("动作无效", self.cli())
        write(self.csv, FIELDS, [["A", 0, 200, 0, 200, "保留", ""],
                                 ["B", 0, 200, 100, 300, "保留", ""]])
        self.assertIn("重叠", self.cli())
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()

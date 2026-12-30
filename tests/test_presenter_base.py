"""临时合成不同帧数和音高的口播片段，核对拼接顺序、画面、声音和截止帧。"""
import array
import csv
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "presenter_base.py"
FF = ["ffmpeg", "-nostdin", "-v", "error", "-n"]


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
class PresenterBaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        for name, color, hz, t, audio in (("乙", "red", 300, "0.44", "0.44"),
                                          ("甲", "blue", 900, "0.48", "0.48"),
                                          ("尾音", "blue", 400, "0.48", "0.65")):
            subprocess.run([*FF, "-f", "lavfi", "-i", f"color={color}:s=128x72:r=25:d={t}",
                            "-f", "lavfi", "-i", f"sine=f={hz}:sample_rate=32000:duration={audio}",
                            "-c:v", "libx264", "-c:a", "aac", cls.folder / (name + ".mp4")],
                           check=True, timeout=15)

    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=self.folder)
        self.addCleanup(work.cleanup)
        self.sheet = Path(work.name) / "清单.csv"
        self.dest = self.sheet.parent / "主轨"
        self.write(["乙", "甲"])

    def write(self, names):
        with self.sheet.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["id", "path"])
            writer.writerows((f"S{i}", f"../{n}.mp4") for i, n in enumerate(names))

    def cli(self, *options, ok=True):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", SCRIPT, self.sheet,
                               self.dest, "--size", "128x72", *options],
                              capture_output=True, encoding="utf-8", timeout=30)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.returncode == 0, ok, proc.stdout + proc.stderr)

    def test_round_up_each_clip_and_retain_audio(self):
        self.cli("--fps", "30")
        rows = json.loads((self.dest / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["start"], r["end"], r["samples"]) for r in rows],
                         [(0, 14, 22400), (14, 29, 24000)])
        self.assertEqual(rows[0]["source_fps"], "25/1")
        self.assertEqual(rows[1]["fps"], "30/1")
        movie = self.dest / "base.mp4"
        pixels = subprocess.check_output([*FF, "-i", movie, "-vf", "scale=1:1", "-pix_fmt",
                                          "rgb24", "-f", "rawvideo", "-"], timeout=15)
        self.assertEqual(len(pixels), 29 * 3)
        for i in range(29):
            red, _, blue = pixels[3*i:3*i+3]
            self.assertGreater(red - blue if i < 14 else blue - red, 160)
        samples = array.array("h", subprocess.check_output([*FF, "-i", movie, "-vn", "-ac", "1",
                                                          "-f", "s16le", "-"], timeout=15))
        for start, expected in ((0, 300), (22400, 900)):
            # 检查每段末尾的实际音频，确保没有把后段尾音换成静音。
            block = samples[start + 15840:start + 20640]
            crossings = sum(a <= 0 < b for a, b in zip(block, block[1:]))
            self.assertAlmostEqual(crossings * 10, expected, delta=20)
        original = movie.read_bytes()
        self.cli("--plan-only", ok=False)
        self.assertEqual(movie.read_bytes(), original)

    def test_fractional_frame_rate_uses_cumulative_sample_positions(self):
        self.cli("--plan-only", "--fps", "30000/1001")
        self.assertFalse((self.dest / "base.mp4").exists())
        plan = (self.dest / "sources.json").read_bytes()
        count = 0
        for row in json.loads(plan):
            self.assertEqual(row["start_sample"], count)
            count += row["samples"]
            self.assertEqual(count, round(row["end"] * 48000 / Fraction(30000, 1001)))
        self.dest = self.sheet.parent / "实际成片"
        self.cli("--fps", "30000/1001")
        self.assertEqual((self.dest / "sources.json").read_bytes(), plan)

    def test_no_implicit_trimming_and_no_overwrite(self):
        for names in (["乙", "乙"], ["尾音"], ["缺文件"], []):
            with self.subTest(names=names):
                self.write(names)
                self.cli("--plan-only", ok=False)
                self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()

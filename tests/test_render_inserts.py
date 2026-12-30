"""合成样片验证独立素材、轨道位置、空档、原声保留与拒绝未确认输入。"""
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
TRACK_FIELDS = "shot_id file start_frame end_frame output_in_ms output_out_ms source_in_ms source_out_ms note".split()
FF = ["ffmpeg", "-nostdin", "-v", "error", "-n"]


def write(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([header, *rows])


def frame_colors(path):
    # 按解码顺序取每帧中心像素，能同时检查边界颜色、帧数和意外黑帧。
    rgb = subprocess.check_output([*FF, "-i", path, "-vf", "format=rgb24,crop=1:1:iw/2:ih/2",
                                   "-fps_mode", "passthrough", "-f", "rawvideo", "-"], timeout=20)
    pixels = zip(rgb[::3], rgb[1::3], rgb[2::3])
    return "".join("RGB"[p.index(max(p))] if max(p) > 95 else "?" for p in pixels)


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

    def write_two_inserts(self):
        write(self.csv, FIELDS, [
            ["B", 200, 400, 400, 601, "保留", "不同帧率"],
            ["A", 120, 153, 167, 200, "保留", "单帧"],
        ])

    def test_two_independent_clips_and_frame_positions(self):
        self.write_two_inserts()
        self.cli(success=True)
        names = ["clips/0001.mp4", "clips/0002.mp4"]
        self.assertEqual(sorted(p.relative_to(self.dest).as_posix()
                                for p in self.dest.rglob("*.mp4")), names)
        self.assertFalse(list(self.dest.rglob("*.mov")))
        cuts = json.loads((self.dest / "cuts.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["src"], r["stop"], r["start"], r["end"]) for r in cuts],
                         [(3, 4, 5, 6), (5, 10, 12, 18)])
        self.assertEqual([(r["shot_id"], r["file"], r["note"]) for r in cuts],
                         [("A", names[0], "单帧"), ("B", names[1], "不同帧率")])
        with (self.dest / "track.csv").open(encoding="utf-8-sig", newline="") as stream:
            header, *rows = csv.reader(stream)
        self.assertEqual(header, TRACK_FIELDS)
        self.assertEqual(rows, [["A", names[0], "5", "6", "167", "200", "120", "153", "单帧"],
                                ["B", names[1], "12", "18", "400", "601", "200", "400", "不同帧率"]])
        for name, expected in zip(names, ["R", "G"*6]):
            path = self.dest / name
            streams = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,pix_fmt,start_time",
                "-of", "json", path]))["streams"]
            self.assertEqual(len(streams), 1)
            self.assertEqual(streams[0]["codec_name"], "h264")
            self.assertIn(streams[0]["pix_fmt"], {"yuv420p", "yuv422p", "yuv444p"})
            self.assertEqual(float(streams[0]["start_time"]), 0)
            self.assertEqual(frame_colors(path), expected)
        self.assertIn("已存在", self.cli())

    def test_single_frame_and_gaps_in_preview_keep_base_and_audio(self):
        self.write_two_inserts()
        self.cli("--preview", success=True)
        self.assertFalse(list(self.dest.rglob("*.mov")))
        preview = self.dest / "preview.mp4"
        self.assertEqual(frame_colors(preview), "B"*5 + "R" + "B"*6 + "G"*6 + "B"*12)

        def sound(path):
            return subprocess.check_output([*FF, "-i", path, "-map", "0:a", "-c:a", "copy",
                                            "-f", "hash", "-hash", "SHA256", "-"])
        self.assertEqual(sound(self.base), sound(preview))
        self.assertNotEqual(sound(self.source), sound(preview))

    def test_trim_or_retime_needs_confirmation(self):
        write(self.csv, FIELDS, [["A", 120, 160, 0, 200, "保留", "延长"]])
        self.assertIn("--allow-retime", self.cli())
        self.assertFalse(self.dest.exists())
        self.cli("--allow-retime", success=True)
        self.assertEqual(frame_colors(self.dest / "clips" / "0001.mp4"), "R"*6)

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

"""补回只生成漏段或残段的独立 MP4，按实际主轨帧时码排位。"""
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "material_repair.py"
INVENTORY = "shot_id source_in_ms source_out_ms layer decision note voice_id".split()
FIELDS = "shot_id source_in_ms source_out_ms output_in_ms output_out_ms action note".split()
TRACK = "shot_id file start_frame end_frame output_in_ms output_out_ms source_in_ms source_out_ms note".split()
PLAN = [
    ("H", 0, 400, "主画面", "原主持段", "原主持开场", ""),
    ("A", 400, 800, "主画面", "应保留", "红卡", ""),
    ("X", 800, 1500, "主画面", "确认不留", "已确认去掉旧包装", ""),
    ("B", 1500, 1900, "主画面", "应保留", "蓝卡", ""),
    ("T", 1900, 2400, "主画面", "原主持段", "原主持结尾", ""),
]
A = ("A", 400, 800, 200, 600, "保留", "红卡")
B = ("B", 1500, 1900, 1200, 1600, "保留", "蓝卡")


def write(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([fields, *rows])


def read(path, fields=None):
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if fields and rows.fieldnames != fields:
            raise AssertionError(f"表头不符 {path.name} {rows.fieldnames}")
        return list(rows)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class MaterialRepairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.src, cls.base = cls.root / "原片.mp4", cls.root / "确认主轨.mp4"
        # 只在精确的四帧窗口内着色，前后多取一帧也能发现。
        colors = ("drawbox=color=red:t=fill:enable='between(n,4,7)',"
                  "drawbox=color=blue:t=fill:enable='between(n,15,18)'")
        for file, length, vf in [(cls.src, "2.4", colors), (cls.base, "1.8", "null")]:
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                "-i", f"color=black:s=96x54:r=10:d={length}", "-f", "lavfi",
                "-i", f"sine=frequency=440:duration={length}", "-vf", vf,
                "-c:v", "libx264", "-c:a", "aac", file,
            ], check=True, timeout=20)

    def repair(self, actual, plan=PLAN, success=True, voice=False):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        inventory, confirmed, observed = [root / f"{name}.csv" for name in ("原片清点", "确认插入", "实测")]
        write(inventory, INVENTORY, plan)
        write(confirmed, FIELDS, [A, B])
        write(observed, FIELDS, actual)
        self.dest = root / "补回"
        options = []
        if voice:
            voice_file = root / "原声.csv"
            write(voice_file, "voice_id speaker source_in_ms source_out_ms content picture output_in_ms output_out_ms status picture_check evidence".split(),
                  [["V", "嘉宾", 800, 1500, "回答", "仅排原声", 1000, 1700, "待核实", "待核实", ""]])
            options = ["--voices", voice_file]
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SCRIPT, self.src, self.base,
             inventory, confirmed, observed, self.dest, *options],
            capture_output=True, encoding="utf-8", timeout=35,
        )
        log = result.stdout + result.stderr
        self.assertNotIn("Traceback", log)
        self.assertEqual(result.returncode == 0, success, log)
        actions = read(self.dest / "补回操作.csv")
        return {r["shot_id"]: r["action"] for r in actions}

    def check_files(self, expected):
        track = read(self.dest / "track.csv", TRACK)
        self.assertCountEqual([row["shot_id"] for row in track], expected)
        self.assertEqual(len(list(self.dest.rglob("*.mp4"))), len(expected))
        for row in track:
            key = row["shot_id"]
            clip, channel = (A, 0) if key == "A" else (B, 2)
            self.assertEqual([int(row[k]) for k in FIELDS[1:5]], list(clip[1:5]))
            self.assertEqual((int(row["start_frame"]), int(row["end_frame"])), (clip[3]//100, clip[4]//100))
            rel = Path(row["file"])
            self.assertFalse(rel.is_absolute())
            file = self.dest / rel
            self.assertTrue(file.resolve().is_relative_to(self.dest.resolve()))
            self.assertEqual(file.suffix.lower(), ".mp4")
            streams = json.loads(subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-of", "json", file], timeout=10))["streams"]
            self.assertEqual([s["codec_name"] for s in streams], ["h264"])
            rgb = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i", file,
                                           "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                                          timeout=10)
            self.assertEqual(len(rgb), 4 * 3)
            self.assertGreater(min(rgb[channel::3]), 190)

    def test_missing_clips_then_recheck_no_duplicate(self):
        actions = self.repair([])
        self.assertEqual([actions["A"], actions["B"]], ["补入", "补入"])
        self.check_files(["A", "B"])
        result = read(self.dest / "修后排位.csv", FIELDS)
        actual = [[row[k] for k in FIELDS] for row in result]
        self.assertEqual([r[:6] for r in actual], [[str(v) for v in item[:6]] for item in (A, B)])
        self.repair(actual)
        self.assertFalse(list(self.dest.rglob("*.mp4")))

    def test_partial_clip_is_replaced_without_rebuilding_other_clip(self):
        actions = self.repair([A, ("B", 1500, 1800, 1200, 1500, "保留", "蓝卡少一帧")])
        self.assertEqual(actions["B"], "替换残段")
        self.check_files(["B"])
        result = read(self.dest / "修后排位.csv", FIELDS)
        self.assertEqual([[row[k] for k in FIELDS[:6]] for row in result],
                         [[str(v) for v in item[:6]] for item in (A, B)])

    def test_pending_or_colliding_clip_is_not_filled(self):
        unresolved = [*PLAN[:3], (*PLAN[3][:4], "待核实", "画面有疑问", ""), PLAN[4]]
        for label, plan, actual in [
            ("待核实", unresolved, [A]),
            ("与实测画面重叠一帧", PLAN, [("A", 400, 800, 900, 1300, "保留", "红卡")]),
        ]:
            with self.subTest(case=label):
                actions = self.repair(actual, plan=plan, success=False)
                self.assertEqual(actions["B"], "待核实")
                self.assertFalse(list(self.dest.rglob("*.mp4")))

    def test_preserve_third_party_voice_and_only_repair_safe_slot(self):
        plan = [*PLAN[:2], ("X", 800, 1500, "主画面", "仅排原声", "受访者发言", "V"), *PLAN[3:]]
        actions = self.repair([], plan, success=False, voice=True)
        self.assertEqual(actions, {"A": "补入", "B": "待核实"})
        self.check_files(["A"])
        self.repair([], plan, success=False)
        self.assertFalse(list(self.dest.rglob("*.mp4")))


if __name__ == "__main__":
    unittest.main()

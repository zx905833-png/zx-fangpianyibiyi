"""用不同画面、相同测试音的合成短片验证非主持人原声的独立终检。"""
import csv
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "host_review.py"
SOURCE = "voice_id speaker source_in_ms source_out_ms content picture".split()
FIELDS = SOURCE + "output_in_ms output_out_ms status picture_check evidence".split()
VOICES = [
    ["V01", "嘉宾", "100", "500", "测试音第一段", "可保留画面"],
    ["V02", "画外受访者", "800", "1200", "测试音第二段", "仅排原声"],
]


def write_table(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([fields, *rows])


def read_table(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class VoiceReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.source, cls.film = cls.root / "原片.mp4", cls.root / "成片.mp4"
        for color, path in (("red", cls.source), ("blue", cls.film)):
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                "-i", f"color={color}:s=96x54:r=10:d=1.5", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=1.5", "-c:v", "mpeg4", "-c:a", "aac", path,
            ], check=True, timeout=20)

    def cli(self, action, *extra, success=False):
        result = subprocess.run([
            sys.executable, "-B", "-X", "utf8", SCRIPT, action, self.film, self.dest,
            "--voices", self.voices, *extra,
        ], capture_output=True, encoding="utf-8", timeout=30)
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode == 0, success, output)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.voices, self.dest = Path(tmp.name) / "保留原声.csv", Path(tmp.name) / "终检"
        write_table(self.voices, SOURCE, VOICES)
        self.cli("prepare", "--source", self.source, success=True)
        review = self.dest / "review.csv"
        fields, *sections = read_table(review)
        write_table(review, fields, [s[:-3] + ["未发现", "未发现", "蓝色画面，持续测试音"] for s in sections])
        self.table = self.dest / "voices.csv"
        self.complete = [v + v[2:4] + ["完整保留", check, f"{v[0]} 测试音首尾连续"]
                         for v, check in zip(VOICES, ["已核画面", "已剪除原画"])]

    def test_audio_only_preservation_requires_its_own_review(self):
        fields, *rows = read_table(self.table)
        self.assertEqual(fields, FIELDS)
        self.assertCountEqual([r[:len(SOURCE)] for r in rows], VOICES)
        self.cli("check")
        write_table(self.table, FIELDS, self.complete)
        self.cli("check", success=True)
        write_table(self.voices, SOURCE, VOICES[:1])
        self.cli("check")

    def test_missing_duplicate_or_modified_voice_records_fail(self):
        a, b = self.complete
        for case, rows in (("漏段", [a]), ("重复编号", [a, a, b]),
                           ("改说话人", [a, [b[0], "其他嘉宾", *b[2:]]])):
            with self.subTest(case=case):
                write_table(self.table, FIELDS, rows)
                self.cli("check")

    def test_audio_only_excludes_original_frames_and_new_inserts(self):
        # V02 的 [800,1200) 仅留原声。相邻区间可用，重叠一帧即拦截。
        for tag, source_in, output_in, ok in (("紧邻", 500, 500, True),
                                             ("旧画复用", 600, 500, False),
                                             ("另插画面", 500, 600, False)):
            with self.subTest(tag=tag):
                self.dest = self.voices.parent / tag
                clips = self.voices.parent / (tag + ".csv")
                write_table(clips, "shot_id source_in_ms source_out_ms output_in_ms output_out_ms action note".split(),
                            [["I1", source_in, source_in + 300, output_in, output_in + 300, "保留", "样片"]])
                self.cli("prepare", "--source", self.source, "--inserts", clips, success=True)
                review = self.dest / "review.csv"
                fields, *rows = read_table(review)
                write_table(review, fields, [r[:-3] + ["未发现", "未发现", "测试音"] for r in rows])
                write_table(self.dest / "voices.csv", FIELDS, self.complete)
                table = self.dest / "placements.csv"
                fields, first = read_table(table)
                write_table(table, fields, [first[:-6] + ["500", "900", "实说", "蓝色", "对位", "已核实"]])
                self.cli("check", "--inserts", clips, success=ok)

    def test_unresolved_or_invalid_output_cannot_pass(self):
        for field, value in (("evidence", " "), ("status", "待核实"), ("output_out_ms", "1600"),
                             ("output_in_ms", "1200"), ("picture_check", "已核画面"),
                             ("picture", "可保留画面")):
            with self.subTest(field=field):
                rows = [r.copy() for r in self.complete]
                rows[1][FIELDS.index(field)] = value
                write_table(self.table, FIELDS, rows)
                self.cli("check")


if __name__ == "__main__":
    unittest.main()

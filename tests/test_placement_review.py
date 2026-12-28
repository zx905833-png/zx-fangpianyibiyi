"""用合成样片验证保留素材的成片位置、台词时段与终检记录。"""
import csv
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "host_review.py"
INSERT_FIELDS = "shot_id,source_in_ms,source_out_ms,output_in_ms,output_out_ms,action,note".split(",")
INSERTS = [
    ("I01", "1500", "1900", "300", "700", "保留", "第一次展示"),
    ("I02", "100", "600", "1400", "1900", "保留", "再次展示"),
]


def read_table(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        return reader.fieldnames, list(reader)


def save_table(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class PlacementReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.film = cls.root / "成片.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
            "-i", "color=blue:s=96x54:r=10:d=2.4", "-f", "lavfi",
            "-i", "sine=frequency=440:duration=2.4", "-c:v", "mpeg4", "-c:a", "aac", cls.film,
        ], check=True, timeout=20)
        cls.inserts = cls.root / "保留素材.csv"
        save_table(cls.inserts, INSERT_FIELDS, [dict(zip(INSERT_FIELDS, row)) for row in INSERTS])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "终检"
        self.cli("prepare", "--inserts", self.inserts, success=True)
        review = self.dest / "review.csv"
        fields, rows = read_table(review)
        self.assertTrue(rows)
        for row in rows:
            row.update(visual="未发现", audio="未发现", note="全片蓝色，持续测试音")
        save_table(review, fields, rows)
        self.table = self.dest / "placements.csv"
        self.fields, self.rows = read_table(self.table)
        self.rows.sort(key=lambda r: r["shot_id"])
        self.assertEqual(len(self.rows), len(INSERTS))

    def cli(self, action, *extra, success=False):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SCRIPT, action, self.film, self.dest, *extra],
            capture_output=True, encoding="utf-8", timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode == 0, success, output)

    def completed(self):
        # 两句内容相同，用独立的成片时间区分首次和再次出现。
        return [
            dict(row, cue_in_ms=start, cue_out_ms=end, cue_text="展示蓝色",
                 observed="纯蓝画面", position="对位", evidence=f"已核对{row['note']}及前后接句")
            for row, (start, end) in zip(self.rows, [("200", "900"), ("1400", "1900")])
        ]

    def verify(self, rows, success=False):
        save_table(self.table, self.fields, rows)
        self.cli("check", success=success)

    def test_output_timing_and_all_occurrences_must_be_confirmed(self):
        for row, expected in zip(self.rows, INSERTS):
            for field, value in zip(INSERT_FIELDS, expected):
                if field != "action":
                    self.assertEqual(row[field], value)
        self.cli("check")
        self.verify(self.completed(), success=True)

    def test_published_workflow_binds_the_actual_insert_list(self):
        self.dest = self.dest.parent / "含原片复核"
        self.cli("prepare", "--source", self.film, "--inserts", self.inserts, success=True)
        review = self.dest / "review.csv"
        fields, rows = read_table(review)
        for row in rows:
            row.update(visual="未发现", audio="未发现", note="蓝色画面，持续测试音")
        save_table(review, fields, rows)
        save_table(self.dest / "placements.csv", self.fields, self.completed())
        self.cli("check", "--inserts", self.inserts, success=True)
        revised = self.dest.parent / "更新后的保留素材.csv"
        fields, rows = read_table(self.inserts)
        rows[0]["output_in_ms"] = "400"
        save_table(revised, fields, rows)
        self.cli("check", "--inserts", revised)

    def test_partial_overlap_or_wrong_occurrence_fails_even_if_marked_aligned(self):
        first, second = self.completed()
        for case, start, end in (
            ("素材早入一帧", "400", "900"),
            ("素材拖尾一帧", "200", "600"),
            ("串到另一次出现", "1400", "1900"),
        ):
            with self.subTest(case=case):
                self.verify([dict(first, cue_in_ms=start, cue_out_ms=end), second])

    def test_unverified_or_incomplete_observations_fail(self):
        first, second = self.completed()
        for field, value in (("position", "待核实"), ("evidence", "  "),
                             ("cue_text", ""), ("observed", "")):
            with self.subTest(field=field):
                self.verify([first, dict(second, **{field: value})])

    def test_only_recorded_user_decision_allows_an_early_cut(self):
        first, second = self.completed()
        early = dict(first, cue_in_ms="400", position="已确认例外")
        self.verify([early, second])
        self.verify([dict(early, evidence="用户确认："), second])
        self.verify([dict(early, evidence="用户确认：首处提前一帧切入"), second], success=True)

    def test_missing_or_changed_insert_cannot_pass(self):
        first, second = self.completed()
        for case, rows in (
            ("漏掉第二次", [first]),
            ("重复第一次", [first, first]),
            ("更换编号", [first, dict(second, shot_id="I03")]),
            ("改动实际入点但仍在句内", [dict(first, output_in_ms="400"), second]),
        ):
            with self.subTest(case=case):
                self.verify(rows)


if __name__ == "__main__":
    unittest.main()

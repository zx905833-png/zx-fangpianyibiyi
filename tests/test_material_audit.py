"""用两条不同时长的合成片检查漏用素材，独立于已插入片段的位置复核。"""
import csv
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "host_review.py"
sys.path.insert(0, str(SCRIPT.parent))
import material_audit
INVENTORY = "shot_id source_in_ms source_out_ms layer decision note voice_id".split()
INSERTS = "shot_id source_in_ms source_out_ms output_in_ms output_out_ms action note".split()
PLAN = [
    ("H", 0, 500, "主画面", "原主持段", "主持人开场已替换", ""),
    ("A", 500, 900, "主画面", "应保留", "蓝色图卡", ""),
    ("X", 900, 1600, "主画面", "确认不留", "用户确认去掉旧包装", ""),
    ("B", 1600, 2000, "主画面", "应保留", "蓝色图卡", ""),
    ("T", 2000, 2400, "主画面", "原主持段", "主持人结束语已替换", ""),
]
FIRST = ("A", 500, 900, 200, 600, "保留", "蓝色图卡")
SECOND = ("B", 1600, 2000, 1200, 1600, "保留", "蓝色图卡")


def save(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([header, *rows])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class MaterialAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.source, cls.film = cls.root / "原片.mp4", cls.root / "成片.mp4"
        for path, seconds in ((cls.source, "2.4"), (cls.film, "1.8")):
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                "-i", f"color=blue:s=96x54:r=10:d={seconds}", "-f", "lavfi",
                "-i", f"sine=frequency=440:duration={seconds}", "-c:v", "mpeg4", "-c:a", "aac", path,
            ], check=True, timeout=20)

    def cli(self, action, *extra, success=False):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SCRIPT, action, self.film, self.dest,
             "--inventory", self.inventory, *self.options, *extra],
            capture_output=True, encoding="utf-8", timeout=30,
        )
        log = result.stdout + result.stderr
        self.assertNotIn("Traceback", log)
        self.assertEqual(result.returncode == 0, success, log)

    def prepare(self, plan=PLAN, used=(FIRST, SECOND)):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.dest, self.inventory = folder / "终检", folder / "原片清点.csv"
        save(self.inventory, INVENTORY, plan)
        self.options = []
        if used:
            inserts = folder / "保留素材.csv"
            save(inserts, INSERTS, used)
            self.options = ["--inserts", inserts]
        self.cli("prepare", "--source", self.source, success=True)
        # 即便对现有插入段逐项确认位置无误，也不能靠它们证明没有漏插。
        for name in (["review.csv", "placements.csv"] if used else ["review.csv"]):
            path = self.dest / name
            with path.open(encoding="utf-8-sig", newline="") as stream:
                header, *rows = csv.reader(stream)
            self.assertEqual(len(rows), len(used) if name == "placements.csv" else 1)
            for row in rows:
                if name == "review.csv":
                    row[-3:] = ["未发现", "未发现", "蓝色画面和测试音"]
                else:
                    row[-6:] = [row[header.index(k)] for k in ("output_in_ms", "output_out_ms")]
                    row.extend(["蓝色图卡", "纯蓝画面", "对位", "已核对前后接句"])
            save(path, header, rows)

    def test_approved_omission_is_not_a_missing_clip_and_revision_invalidates_review(self):
        self.prepare()
        self.cli("check", success=True)
        save(self.inventory, INVENTORY, [*PLAN[:-1], (*PLAN[-1][:5], "已核实片尾版本", "")])
        self.cli("check")

    def test_missing_all_second_occurrence_or_single_frame(self):
        for case, used in (("完全未插", []), ("漏第二次", [FIRST]),
                           ("末尾少一帧", [FIRST, ("B", 1600, 1900, 1200, 1500, "保留", "蓝色图卡")])):
            with self.subTest(case=case):
                self.prepare(used=used)
                self.cli("check")
                with (self.dest/"素材去向.csv").open(encoding="utf-8-sig", newline="") as stream:
                    rows = {r["shot_id"]: r for r in csv.DictReader(stream)}
                self.assertEqual(rows["B"]["result"], "部分漏用" if len(used) == 2 else "整段漏用")
                self.assertTrue((self.dest/rows["B"]["sheet"]).is_file())
                self.assertEqual(rows["X"]["result"], "确认不留")
                if len(used) < 2:
                    self.assertEqual(rows["B"]["output_in_ms"], "")

    def test_export_windows_and_catch_duplicate_output_slot(self):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            plan, out = Path(tmp)/"原片清点.csv", Path(tmp)/"原片窗口.csv"
            save(plan, INVENTORY, PLAN)
            material_audit.windows(self.source, plan, out)
            with out.open(encoding="utf-8-sig", newline="") as f:
                self.assertEqual([r["shot_id"] for r in csv.DictReader(f)], ["A", "B"])
            with self.assertRaises(FileExistsError):
                material_audit.windows(self.source, plan, out)
            rows = material_audit.load(plan, 2400)
            clips = [dict(zip(INSERTS, c)) for c in (FIRST, SECOND)]
            clips[1].update(output_in_ms=200, output_out_ms=600)
            _, issues = material_audit.compare(rows, 2400, clips, [])
            self.assertTrue(any("少放一次" in issue for issue in issues))

    def test_omitted_picture_requires_matching_voice_or_reason(self):
        row = dict(zip(INVENTORY, ("V", 0, 2400, "主画面", "仅排原声", "原主持同框", "V03")))
        voice = dict(voice_id="V03", source_in_ms="0", source_out_ms="2400", picture="仅排原声")
        self.assertEqual(material_audit.compare([row], 2400, [], [voice])[1], [])
        for voices in ([], [dict(voice, source_out_ms="2300")], [dict(voice, picture="可保留画面")]):
            self.assertTrue(material_audit.compare([row], 2400, [], voices)[1])
        row.update(voice_id="", decision="确认不留", note="")
        self.assertTrue(material_audit.compare([row], 2400, [], [])[1])

    def test_incomplete_source_and_unlisted_insert(self):
        for case, plan, used in (
            ("漏查一帧", [*PLAN[:2], ("X", 1000, *PLAN[2][2:]), *PLAN[3:]], [FIRST, SECOND]),
            ("待定", [*PLAN[:2], (*PLAN[2][:4], "待核实", "", ""), *PLAN[3:]], [FIRST, SECOND]),
            ("多插", PLAN, [FIRST, ("U", 1000, 1100, 700, 800, "保留", "未登记"), SECOND]),
        ):
            with self.subTest(case=case):
                self.prepare(plan, used)
                self.cli("check")

    def test_window_sharing_main_footage_times_needs_its_own_record(self):
        plan = [*PLAN, ("W", 500, 900, "小窗", "应保留", "右侧图卡", "")]
        self.prepare(plan)
        self.cli("check")
        self.prepare(plan, [FIRST, SECOND, ("W", 500, 900, 200, 600, "保留", "右侧图卡")])
        self.cli("check", success=True)


if __name__ == "__main__":
    unittest.main()

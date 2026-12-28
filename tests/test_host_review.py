"""使用临时生成的纯色短片，验证原主持人终检记录的完整性。"""
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "host_review.py"
FIELDS = "section,first_frame,end_frame,start_ms,end_ms,visual,audio,note".split(",")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class HostReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        for color in ("blue", "red"):
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                "-i", f"color={color}:s=96x54:r=10:d=2.4", "-f", "lavfi",
                "-i", "anullsrc=r=48000:d=2.4", "-c:v", "mpeg4", "-c:a", "aac",
                cls.root / f"{color}.mp4",
            ], check=True, timeout=20)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.film = Path(tmp.name) / "成片.mp4"
        shutil.copyfile(self.root / "blue.mp4", self.film)
        self.dest = self.film.parent / "终检"
        self.sheet = self.dest / "review.csv"
        self.cli("prepare", "--seconds", "1", success=True)
        with self.sheet.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self.assertEqual(reader.fieldnames, FIELDS)
            self.rows = list(reader)

    def cli(self, action, *extra, success=False):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", SCRIPT, action, self.film, self.dest, *extra],
            capture_output=True, encoding="utf-8", timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode == 0, success, output)

    def completed(self):
        return [dict(row, visual="未发现", audio="未发现", note="纯色画面，静音音轨")
                for row in self.rows]

    def save(self, rows):
        with self.sheet.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    def test_full_coverage_including_partial_last_second_starts_pending(self):
        manifest = self.dest / "manifest.json"
        self.assertTrue(json.loads(manifest.read_text(encoding="utf-8-sig")))
        self.assertEqual(len(list((self.dest / "sheets").glob("*.jpg"))), 2)
        bounds = [tuple(int(row[k]) for k in FIELDS[1:5]) for row in self.rows]
        self.assertEqual(bounds, [(0, 10, 0, 1000), (10, 20, 1000, 2000), (20, 24, 2000, 2400)])
        self.assertEqual(len({r["section"] for r in self.rows}), 3)
        for row in self.rows:
            self.assertEqual((row["visual"], row["audio"]), ("待核实", "待核实"))
        self.cli("check")

    def test_interior_flash_and_partial_final_sheet(self):
        # 不提供插入表，验证非切点处的一帧和不足一页的片尾均进入检查材料。
        self.film = self.film.parent / "单帧.mp4"
        self.dest = self.film.parent / "末帧复查"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
            "-i", "color=blue:s=96x54:r=10:d=2.5", "-f", "lavfi",
            "-i", "anullsrc=r=48000:d=2.5", "-vf",
            "drawbox=color=red:t=fill:enable='eq(n,16)+eq(n,24)'",
            "-c:v", "mpeg4", "-c:a", "aac", self.film,
        ], check=True, timeout=20)
        self.cli("prepare", success=True)
        with (self.dest / "sheets.csv").open(encoding="utf-8-sig", newline="") as f:
            pages = list(csv.DictReader(f))
        self.assertEqual([(p["first_frame"], p["end_frame"]) for p in pages],
                         [("0", "12"), ("12", "24"), ("24", "25")])
        flashes = []
        for page in pages:
            rgb = subprocess.check_output([
                "ffmpeg", "-nostdin", "-v", "error", "-i", self.dest / page["sheet"],
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ], timeout=15)
            # 直接读每格中央的 RGB，避免把整张图缩为 4×3 像素时邻格色度混合。
            self.assertEqual(len(rgb), 384 * 216 * 12 * 3)
            for i, frame in enumerate(range(int(page["first_frame"]), int(page["end_frame"]))):
                x, y = i % 4 * 384 + 192, i // 4 * 216 + 108
                pixel = (y * 4 * 384 + x) * 3
                if rgb[pixel] > rgb[pixel + 2]:
                    flashes.append(frame)
        self.assertEqual(flashes, [16, 24])

    def test_complete_record_passes(self):
        self.save(self.completed())
        self.cli("check", success=True)

    def test_single_unresolved_record_blocks_completion(self):
        for field, value in (("visual", "发现"), ("audio", "发现"), ("visual", "待核实"),
                             ("audio", "待核实"), ("note", "   ")):
            with self.subTest(field=field, value=value):
                rows = self.completed()
                rows[-1][field] = value
                self.save(rows)
                self.cli("check")

    def test_missing_duplicate_or_changed_intervals_block_completion(self):
        first, mid, last = self.completed()
        for case, rows in (
            ("漏段", [first, last]),
            ("重复段", [first, mid, mid, last]),
            ("帧号变化", [first, dict(mid, first_frame="11"), last]),
            ("时码变化", [first, dict(mid, end_ms="1999"), last]),
        ):
            with self.subTest(case=case):
                self.save(rows)
                self.cli("check")

    def test_new_video_under_same_name_requires_fresh_review(self):
        self.save(self.completed())
        self.cli("check", success=True)
        shutil.copyfile(self.root / "red.mp4", self.film)
        self.cli("check")

    def test_repeated_prepare_preserves_existing_notes(self):
        self.save(self.completed())
        before = self.sheet.read_bytes()
        self.cli("prepare", "--seconds", "1")
        self.assertEqual(self.sheet.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

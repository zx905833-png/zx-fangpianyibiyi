"""离线合成先红后蓝的样片，验证差异定位、抽帧和导出。"""
import csv
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake" / "scripts"))
import cut_report


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
class CutReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.video = cls.root / "成片 #1.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", "color=red:s=96x54:r=10:d=1", "-f", "lavfi",
                        "-i", "color=blue:s=96x54:r=10:d=1", "-filter_complex",
                        "[0:v][1:v]concat=n=2:v=1:a=0", "-c:v", "mpeg4", cls.video], check=True)
        cls.details = cls.root / "明细.csv"

    def save(self, *changes):
        with self.details.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cut_report.FIELDS)
            w.writeheader()
            for params in changes:
                row = dict(id="D1", output_in_ms=1150, output_out_ms=1600, status="需修正",
                           detail="标识不符", source_in_ms=0, source_out_ms=500,
                           source_text="<script>bad()</script>", host_file=r"C:\private\片段.mp4",
                           host_in_ms=57, host_text="甲 & 乙", decision="核实后保留")
                w.writerow(dict(row, **params))

    def test_two_clocks_and_markers(self):
        self.save(dict(id="D2", output_in_ms=1300, output_out_ms=1800,
                       source_in_ms="", source_out_ms="", status="已修复"), {})
        dest = self.root / "双侧"
        cut_report.build(self.video, self.details, dest, self.video)
        page = (dest / "审片.html").read_text(encoding="utf-8")
        for expected in ("甲 &amp; 乙", "&lt;script&gt;bad()", 'data-ms="1150"',
                         "00:00:00.057", "无对应区间", "%20%231.mp4", "片段.mp4"):
            self.assertIn(expected, page)
        self.assertNotIn("private", page)
        self.assertNotIn(str(self.root), page)
        self.assertFalse(list(dest.rglob("*.mp4")))
        with (dest / "剪映标记文案.csv").open(encoding="utf-8-sig", newline="") as f:
            marks = list(csv.DictReader(f))
        self.assertEqual([r["编号"] for r in marks], ["D1", "D2"])
        self.assertEqual(marks[0]["成片落点"], "00:00:01.150")
        for text in ("标识不符", "甲 & 乙", "核实后保留", "原片 00:00:00.000"):
            self.assertIn(text, marks[0]["标记文字"])
        self.assertNotIn("原片 00:", marks[1]["标记文字"])
        self.assertTrue(all(r["剪映核实状态"] == "未核实" for r in marks))
        self.assertNotIn("private", str(marks))
        with (dest / "差异.csv").open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            self.assertEqual(reader.fieldnames, cut_report.FIELDS[:5])
            self.assertEqual([r["id"] for r in reader], ["D1", "D2"])
        srt = (dest / "差异标记.srt").read_text(encoding="utf-8-sig")
        self.assertEqual(srt.count("-->"), 3)
        self.assertIn("00:00:01,150 --> 00:00:01,300", srt)
        for side, channel in (("source", 0), ("output", 2)):
            image = dest / side / "000001.png"
            rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", image, "-vf",
                                           "scale=1:1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])
            self.assertGreater(rgb[channel], 200)
        with self.assertRaises(ValueError):
            cut_report.build(self.video, self.details, dest)
        self.assertEqual((dest / "审片.html").read_text(encoding="utf-8"), page)

    def test_without_source_and_cross_volume(self):
        self.save({})
        dest = self.root / "单侧"
        with patch.object(os.path, "relpath", side_effect=ValueError("cross-volume")):
            self.assertEqual(cut_report.clip_url(self.video, dest), "")
        cut_report.build(self.video, self.details, dest)
        page = (dest / "审片.html").read_text(encoding="utf-8")
        self.assertIn("未指定原片", page)
        self.assertIn('type="file"', page)
        self.assertFalse((dest / "source").exists())

    def test_invalid_rows_leave_no_report(self):
        dest = self.root / "无效"
        for params in ({"id": " D1 "}, {"id": "D2", "source_out_ms": 3000},
                       {"id": "D2", "output_out_ms": 2500}, {"id": "D2", "source_in_ms": ""},
                       {"id": "D2", "status": "未知"}, {"id": "D2", "host_in_ms": -1}):
            with self.subTest(params=params):
                self.save({}, params)
                with self.assertRaises(ValueError):
                    cut_report.build(self.video, self.details, dest, self.video)
                self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()

"""用虚构的审片明细验证标记点、独立字幕和离线索引。"""
import csv
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake" / "scripts"))
import cut_report
import marker_guide


def item(key, start, end, title="图卡与口播的颜色不同"):
    return dict(id=key, start=start, end=end, title=title)


class MarkerGuideTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_point_number_is_separate_from_detail_ids(self):
        rows = [item("D12", 900, 1000), item("D09", 0, 250), item("D03", 0, 150)]
        points = marker_guide.points(rows, 1000)
        self.assertEqual([(g["no"], g["start"]) for g in points], [(1, 0), (2, 900)])
        self.assertEqual(points[0]["items"], rows[1:])
        self.assertEqual(points[1]["items"], rows[:1])

    def test_reject_invalid_intervals_and_ambiguous_records(self):
        for rows in ([], [item(" ", 0, 100)], [item("A", 0, 100, " \n")],
                     [item("A", -1, 200)], [item("A", 100, 100)], [item("A", 500, 499)],
                     [item("A", 0, 1001)], [item("A", 1, 100), item(" A ", 100, 200)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                marker_guide.points(rows, 1000)

    def test_short_prompts_remain_readable_without_overlapping_cues(self):
        rows = [item("D1", 1000, 1040), item("D2", 1000, 3000),
                item("D3", 1040, 1080), item("D4", 4000, 4500), item("D5", 9999, 10000)]
        path = self.root / "审片.srt"
        marker_guide.subtitles(marker_guide.points(rows, 10000), 10000, path)
        blocks = path.read_text(encoding="utf-8-sig").strip().split("\n\n")
        self.assertEqual([b.splitlines()[1] for b in blocks], [
            "00:00:01,000 --> 00:00:01,040", "00:00:01,040 --> 00:00:04,000",
            "00:00:04,000 --> 00:00:09,000", "00:00:09,999 --> 00:00:10,000"])
        self.assertEqual([re.findall(r"D\d+", b) for b in blocks],
                         [["D1", "D2"], ["D1", "D2", "D3"], ["D4"], ["D5"]])
        self.assertIn("标记1 · D2", blocks[1])
        self.assertIn("标记2 · D3", blocks[1])

    def test_report_keeps_both_clocks_and_escapes_untrusted_text(self):
        title = '图卡写“红色”\n\n2\n00:00:01,000 --> 00:00:02,000\n</script><script>bad()</script>'
        row = dict(id="D7", output=(250, 800), detail=title, status="待核实",
                   source=(3200, 4000), source_text="红色", host_text="蓝色", decision="待核对实物")
        other = dict(id="D8", output=(250, 550), detail="缺少接话", status="已确认差异", decision="保留原声")
        marker_guide.from_report([row, other], "样片.mp4", 5000, "../demo%20clip.mp4", self.root)
        page = (self.root / "标记说明.html").read_text(encoding="utf-8")
        self.assertNotIn("</script><script>bad()", page)
        block = re.search(r'<script\b[^>]*id="marker-data"[^>]*>(.*?)</script>', page, re.S)
        self.assertIsNotNone(block)
        episode, = json.loads(block.group(1))
        self.assertEqual(episode["media"], "../demo%20clip.mp4")
        group, = episode["points"]
        self.assertEqual(group["start"], 250)
        first, second = group["items"]
        self.assertEqual((first["title"], first["orig"], first["decision"]), (title, 3200, "待核对实物"))
        self.assertIsNone(second["orig"])
        for word in ("红色", "蓝色"):
            self.assertIn(word, first["evidence"])
        srt = (self.root / episode["srt"]).read_text(encoding="utf-8-sig").strip()
        self.assertEqual(srt.count("-->"), 1)
        self.assertNotIn("\n\n", srt)
        self.assertNotIn("<script>", srt)
        self.assertIn("缺少接话", srt)
        self.assertIn("保留原声", srt)

    def test_draft_only_cli_does_not_need_a_render_or_media_tools(self):
        sheet = self.root / "明细.csv"
        dest = self.root / "输出"
        with sheet.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=cut_report.FIELDS)
            writer.writeheader()
            for name, start in (("D4", 4000), ("D1", 1000), ("D3", 1000)):
                writer.writerow(dict(id=name, output_in_ms=start, output_out_ms=start+100,
                                     status="待核实", detail="图卡写六箱，主播说四箱", decision="核实箱数"))
        cmd = [sys.executable, "-B", "-X", "utf8", cut_report.__file__, "--timeline-ms"]
        fail = subprocess.run([*cmd, "4099", sheet, dest], capture_output=True)
        self.assertNotEqual(fail.returncode, 0)
        self.assertFalse(dest.exists())
        subprocess.run([*cmd, "4100", sheet, dest, "--timeline-fps", "30"], check=True, capture_output=True)
        self.assertFalse((dest / "审片.html").exists())
        self.assertTrue((dest / "标记说明.html").is_file())
        self.assertIn('"fps":30', (dest / "标记说明.html").read_text(encoding="utf-8"))
        self.assertTrue((dest / "标记说明_仅审片.srt").is_file())
        with (dest / "剪映标记文案.csv").open(encoding="utf-8-sig", newline="") as f:
            marks = list(csv.DictReader(f))
        self.assertEqual([r["按入点排序的标记序号"] for r in marks], ["1", "1", "2"])
        self.assertTrue(all(r["剪映核实状态"] == "未核实" for r in marks))
        with self.assertRaises(ValueError):
            cut_report.build(Path("sample.mp4"), sheet, dest, timeline_ms=4100)

    def test_fps_requires_verified_positive_whole_frames(self):
        for rate in (-1, 0, 29.97):
            with self.subTest(rate=rate), self.assertRaisesRegex(ValueError, "帧率"):
                cut_report.build(None, Path("details.csv"), self.root / "out", timeline_ms=4100, timeline_fps=rate)


if __name__ == "__main__":
    unittest.main()

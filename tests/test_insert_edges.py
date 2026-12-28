"""用两套帧率的本地样片核验插入素材的切点和单帧闪回。"""
import csv
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "video-remake" / "scripts" / "video_qc.py"
FFMPEG = ["ffmpeg", "-nostdin", "-v", "error", "-n"]
FIELDS = "shot_id,source_in_ms,source_out_ms,output_in_ms,output_out_ms,action,note".split(",")


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        writer.writerows(rows)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg 和 ffprobe")
class InsertEdgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        for name, fps in (("原片", 10), ("成片", 20)):
            video = f"color=blue:s=96x54:r={fps}:d=2"
            if name == "成片":
                # 500 ms 切入之前的最后一帧故意闪红，避免只核对 JSON 却漏掉实际错帧。
                video += ",drawbox=color=red:t=fill:enable='eq(n,9)'"
            subprocess.run([*FFMPEG, "-f", "lavfi", "-i", video, "-f", "lavfi",
                            "-i", "anullsrc=d=2", "-c:v", "mpeg4", "-c:a", "aac",
                            cls.root / f"{name}.mp4"], check=True, timeout=20)
        write_csv(cls.root / "镜头.csv", [("J1", 0, 2000, 0, 2000, "替换", "主轨")])
        write_csv(cls.root / "保留.csv", [
            ("A", 0, 100, 0, 100, "保留", "片头"),
            ("B<1>", 700, 1100, 500, 750, "保留", "<script>标记</script> & 注释"),
            ("C", 1800, 2000, 1550, 2000, "保留", "片尾"),
        ])
        cls.command = [sys.executable, "-B", "-X", "utf8", SCRIPT, "原片.mp4", "成片.mp4",
                       "镜头.csv", "复查", "--no-sheets", "--inserts", "保留.csv", "--edge-frames", "2"]
        subprocess.run(cls.command, cwd=cls.root, capture_output=True, check=True, timeout=40)
        cls.report = json.loads((cls.root / "复查/report.json").read_text(encoding="utf-8"))
        cls.page = cls.root / "复查" / cls.report["edge_page"]
        cls.html = cls.page.read_text(encoding="utf-8")

    def test_sparse_inserts_and_independent_timestamps(self):
        self.assertEqual(self.report["issues"], [])
        self.assertEqual(len(self.report["inserts"]), 3)
        middle = self.report["inserts"][1]
        for side, step, cuts in (("source", 100, (7, 11)), ("output", 50, (10, 15))):
            for point, cut in enumerate(cuts):
                edge = middle[side + "_edges"][point]
                self.assertEqual([f["offset"] for f in edge], [-2, -1, 0, 1])
                self.assertEqual([f["index"] for f in edge], list(range(cut - 2, cut + 2)))
                self.assertEqual([f["pts_ms"] for f in edge], [n * step for n in range(cut - 2, cut + 2)])
                self.assertEqual([f["inside"] for f in edge], [point == 1] * 2 + [point == 0] * 2)

    def test_clip_boundaries(self):
        first, _, last = self.report["inserts"]
        for side, count in (("source_edges", 20), ("output_edges", 40)):
            self.assertEqual([f["index"] for f in first[side][0]], [0, 1])
            self.assertEqual([f["index"] for f in last[side][1]], [count - 2, count - 1])
            self.assertEqual([f["offset"] for f in last[side][1]], [-2, -1])

    def test_flash_visible_in_linked_images_and_html_escaped(self):
        self.assertIn("B&lt;1&gt;", self.html)
        self.assertIn("&lt;script&gt;标记&lt;/script&gt; &amp; 注释", self.html)
        self.assertNotIn("<script>", self.html)
        images = {int(n): self.page.parent / url for url, n in
                  re.findall(r'src="(output/\d+\.png)" alt="成片帧 (\d+)"', self.html)}
        for index in (8, 9, 10):
            rgb = subprocess.check_output([*FFMPEG, "-i", images[index], "-vf", "scale=1:1",
                                           "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], timeout=15)
            red, _, blue = rgb
            self.assertGreater(red - blue if index == 9 else blue - red, 150)

    def test_existing_result_is_not_overwritten(self):
        run = subprocess.run(self.command, cwd=self.root, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 2)
        self.assertIn("输出目录已存在", run.stderr.decode("utf-8"))
        self.assertEqual(self.page.read_text(encoding="utf-8"), self.html)


if __name__ == "__main__":
    unittest.main()

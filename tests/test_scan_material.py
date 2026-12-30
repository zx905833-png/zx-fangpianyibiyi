"""合成变帧率画面，验证边缘色差候选与全片区间。"""
import csv
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake" / "scripts"))
import scan_material as scan


@unittest.skipUnless(find_spec("numpy") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "需本机 NumPy、FFmpeg 和 ffprobe")
class MaterialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.video = cls.root / "变帧率.mkv"
        # 第 1 帧只变中央，2、6 帧整幅变白，4、5 帧是第二类参考画面。
        filt = ("drawbox=x=44:y=20:w=20:h=20:color=white:t=fill:enable='eq(n,1)',"
                "drawbox=color=white:t=fill:enable='eq(n,2)+eq(n,6)',"
                "drawbox=color=red:t=fill:enable='between(n,4,5)',"
                "setpts='if(gte(N,3),N+2,N)'")
        subprocess.run([*scan.qc.FFMPEG, "-f", "lavfi", "-i", "color=black:s=128x72:r=10:d=0.8",
                        "-vf", filt, "-fps_mode", "passthrough", "-c:v", "ffv1", cls.video],
                       check=True, timeout=20)
        cls.ref = cls.root / "参考.csv"
        cls.ref.write_text("source_ms\n0\n790\n", encoding="utf-8-sig")

    @staticmethod
    def rows(path):
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_vfr_keeps_single_frame_and_covers_all_windows(self):
        dest = self.root / "初筛"
        scan.scan(self.video, self.ref, dest, 15)
        rows = self.rows(dest / "windows.csv")
        self.assertEqual(list(rows[0]), ["shot_id", "source_in_ms", "source_out_ms", "note"])
        self.assertEqual([(r["source_in_ms"], r["source_out_ms"]) for r in rows],
                         [("200", "500"), ("800", "900")])
        complete = self.rows(dest / "all_windows.csv")
        self.assertEqual([(r["first_frame"], r["end_frame"]) for r in complete],
                         [("0", "2"), ("2", "3"), ("3", "6"), ("6", "7"), ("7", "8")])
        self.assertEqual(complete[-1]["source_out_ms"], "1000")
        self.assertEqual(rows[0]["shot_id"], complete[1]["shot_id"])
        with self.assertRaises(ValueError):
            scan.scan(self.video, self.ref, dest, 15)

    def test_no_candidates_still_has_full_record(self):
        dest = self.root / "空候选"
        scan.scan(self.video, self.ref, dest, 255)
        self.assertEqual(self.rows(dest / "windows.csv"), [])
        self.assertEqual(len(self.rows(dest / "all_windows.csv")), 1)

    def test_invalid_reference_is_not_clamped(self):
        ref = self.root / "无效.csv"
        for sample in ("", "-1", "1000", "10.4"):
            ref.write_text(f"source_ms\n{sample}\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                scan.references(ref, [0, 500], 1000)


if __name__ == "__main__":
    unittest.main()

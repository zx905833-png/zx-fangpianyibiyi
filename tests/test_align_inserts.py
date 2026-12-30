"""只用虚构字幕，核验跨片定位、删段、重复句、帧时钟与实听校正。"""
import csv
from fractions import Fraction
import json
from importlib.util import find_spec
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "video-remake" / "scripts"))
import align_inserts as align
import presenter_base
import render_inserts
import scan_material


class InsertAlignment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b, self.c = (self.root/name for name in ("原片.json", "主轨.json", "素材.csv"))
        self.dest = self.root/"结果"

    def match(self, old, new, cuts, **extra):
        self.a.write_text(json.dumps(old), encoding="utf-8")
        self.b.write_text(json.dumps(new), encoding="utf-8")
        if self.c.suffix == ".csv":
            self.c.write_text("shot_id,source_in_ms,source_out_ms,note\n"+cuts, encoding="utf-8-sig")
        align.run(self.a, self.b, self.c, self.dest, Fraction(30), **extra)
        with (self.dest/"候选插入.csv").open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    @staticmethod
    def timed(lines, offset=0):
        return [[i, i+1, s, [[i, i+1, s]]] for i,s in enumerate(lines, offset)]

    def test_independent_word_clock_with_dropped_intro(self):
        old = [[0, 2, "开场片头"], [4, 8, "放入青菜开火翻炒"]]
        new = [[1, 5, "放入青菜开火翻炒", [[1, 2, "放入青菜"], [3, 5, "开火翻炒"]]]]
        a, b = self.match(old, new, "A,0,2000,片头\nB,6000,8000,翻炒")
        self.assertEqual(a["action"], "待核实")
        self.assertEqual(a["output_in_ms"], "")
        self.assertEqual((b["output_in_ms"], b["output_out_ms"]), ("3000", "5000"))
        self.assertNotEqual(b["action"], "保留")
        with self.assertRaises(ValueError):
            self.match(old, new, "B,6000,8000,翻炒")

    def test_long_gap_never_interpolated_as_regular_speech(self):
        old = [[0, 1, "完成开场"], [50, 51, "完成收尾"]]
        new = self.timed(["完成开场", "完成收尾"])
        a, = self.match(old, new, "A,10000,14000,缺失")
        self.assertEqual((a["output_in_ms"], a["output_out_ms"], a["action"]), ("", "", "待核实"))

    def test_adjacent_match_is_not_evidence_for_deleted_words(self):
        old = self.timed(["准备材料", "红茶牛奶", "小心倒出"])
        new = self.timed(["准备材料", "黄豆花生", "小心倒出"])
        row, = self.match(old, new, "A,1000,2000,内容变更")
        self.assertEqual(row["action"], "待核实")

    def test_repeated_phrase_needs_confirmation_even_inside_longer_match(self):
        old = self.timed(["准备材料", "加入白糖", "加入白糖", "小心倒出"])
        new = self.timed(["准备材料", "加入白糖", "小心倒出"])
        a, = self.match(old, new, "A,1000,2000,糖")
        self.assertEqual(a["action"], "待核实")

    def test_verified_manual_boundaries_and_legacy_source_frames(self):
        old = self.timed(["先把水煮开", "放入青菜", "起锅装盘"])
        anchor = self.root/"实听.csv"
        anchor.write_text("source_ms,output_ms\n1000,1200\n2000,2100\n", encoding="utf-8")
        self.c = self.root/"cuts.json"
        self.c.write_text(json.dumps([dict(id=1, src=25, stop=50, label="下菜",
                                               start=66666, end=99999)]), encoding="utf-8")
        a, = self.match(old, old, None, source_fps=Fraction(25), anchors=anchor)
        self.assertEqual([a[k] for k in align.FIELDS[1:5]], ["1000", "2000", "1200", "2100"])
        anchor.write_text("source_ms,output_ms\n1000,1200\n2000,900\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            align.pins(anchor)

    def test_one_anchor_does_not_clear_warnings(self):
        mapper = align.Mapping([(750, 750, "文字"), (1300, 1700, "实听"), (2000, 2000, "文字")],
                               Fraction(30))
        self.assertIn("两侧时长变化大", mapper.interval(1300,1800)[2])

    def test_accumulated_input_seconds_are_corrected_once(self):
        rows = [dict(start=i*32, end=(i+1)*32, in_frames=26, out_frames=32) for i in range(3)]
        path = self.root/"sources.json"
        path.write_text(json.dumps(rows), encoding="utf-8")
        words = ("甲乙丙", [0, 1040, 2080], [(0, 3.1, "甲乙丙")], False)
        align.rebase(words, path, Fraction(30), Fraction(25))
        self.assertEqual([round(x*30/1000) for x in words[1]], [0, 32, 64])
        with self.assertRaises(ValueError):
            align.rebase(words, path, Fraction(30), Fraction(30))

    def test_srt_sentence_precision_requires_review(self):
        self.a = self.root/"原.srt"
        self.b = self.root/"新.srt"
        self.a.write_text("1\n00:00:01,000 --> 00:00:02,000\n切开苹果\n", encoding="utf-8")
        self.b.write_text("1\n00:00:03,000 --> 00:00:04,000\n切开苹果\n", encoding="utf-8")
        self.c.write_text("shot_id,source_in_ms,source_out_ms,note\nA,1000,2000,切面", encoding="utf-8")
        align.run(self.a, self.b, self.c, self.dest, Fraction(30))
        with (self.dest/"候选插入.csv").open(encoding="utf-8-sig", newline="") as f:
            row = next(csv.DictReader(f))
        self.assertEqual((row["output_in_ms"], row["output_out_ms"], row["action"]),
                         ("3000", "4000", "待核实"))

    @unittest.skipUnless(find_spec("numpy") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "需要本地 NumPy 和 FFmpeg")
    def test_alignment_through_real_overlay(self):
        # 原片红色插图位于 1–2 秒。主轨的同一句延后 0.4 秒，应只覆盖第 42–71 帧。
        old = self.root/"原片.mp4"
        ff = ["ffmpeg", "-nostdin", "-v", "error", "-n"]
        for name, duration in (("原片", "3"), ("开头", "1.04"), ("后续", "2")):
            vf = "drawbox=color=red:t=fill:enable='between(n,25,49)'" if name == "原片" else "null"
            subprocess.run([*ff, "-f", "lavfi", "-i", "color=blue:s=96x54:r=25:d="+duration,
                            "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration="+duration,
                            "-vf", vf, "-c:v", "libx264", "-c:a", "aac", self.root/(name+".mp4")],
                           check=True, timeout=20)
        def save(name, text):
            path = self.root/name
            path.write_text(text, encoding="utf-8")
            return path
        base, scan, out = (self.root/name for name in ("主轨", "筛选", "合成"))
        presenter_base.build(save("清单.csv", "id,path\nP1,开头.mp4\nP2,后续.mp4\n"),
                             base, Fraction(30), "96x54")
        scan_material.scan(old, save("参考.csv", "source_ms\n400\n"), scan, 15)
        self.a.write_text(json.dumps([[1, 2, "请看红色"]]), encoding="utf-8")
        self.b.write_text(json.dumps([[1.4, 2.4, "请看红色", [[1.4, 2.4, "请看红色"]]]]), encoding="utf-8")
        align.run(self.a, self.b, scan/"windows.csv", self.dest, Fraction(30))
        candidate = self.dest/"候选插入.csv"
        with self.assertRaises(ValueError):
            render_inserts.render(old, base/"base.mp4", candidate, out)
        with candidate.open(encoding="utf-8-sig", newline="") as f:
            header, row = list(csv.reader(f))
        self.assertEqual(row[1:5], ["1000", "2000", "1400", "2400"])
        row[5:] = ["保留", "红色"]
        with self.c.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([header, row])
        render_inserts.render(old, base/"base.mp4", self.c, out, preview=True)
        self.assertEqual(list(align.spans(out/"cuts.json", None)), [(row[0], 1000, 2000, "红色")])
        raw = subprocess.check_output([*ff, "-i", out/"preview.mp4", "-vf", "scale=1:1",
                                       "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], timeout=20)
        self.assertEqual(len(raw), (32 + 60)*3)
        self.assertEqual([i for i in range(92) if raw[3*i] > raw[3*i+2]], list(range(42,72)))
        self.assertEqual(render_inserts.audio_hash(out/"preview.mp4"),
                         render_inserts.audio_hash(base/"base.mp4"))

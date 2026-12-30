"""按原片字幕与成片主轨实录映射插入点。输出仅供复听，不能直接渲染。"""
import argparse
import bisect
import csv
import json
import re
import sys
import tempfile
from difflib import SequenceMatcher
from fractions import Fraction
from pathlib import Path

from crosscheck import cues
from video_qc import FIELDS

CUT = ["shot_id", "source_in_ms", "source_out_ms", "note"]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def table(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        if rd.fieldnames != fields:
            raise ValueError(f"{path.name} 表头应为 {','.join(fields)}")
        for i, row in enumerate(rd, 2):
            if None in row or None in row.values():
                raise ValueError(f"{path.name} 第 {i} 行列数异常")
            yield [row[k].strip() for k in fields]


def seconds(tc):
    h, m, s = tc.replace(",", ".").split(":")
    return 3600 * int(h) + 60 * int(m) + float(s)


def speech(path, pattern=None):
    """接受 OCR 的 [起秒,止秒,原句] 或带全局逐词时间的同结构转写。"""
    if pattern:
        if not path.is_dir() or Path(pattern).name != pattern:
            raise ValueError("分段实录请指定目录及同目录文件名模式")
        def natural(f):
            return [int(k) if k.isdigit() else k for k in re.split(r"(\d+)", f.name)]
        files = sorted(path.glob(pattern), key=natural)
    else:
        files = [path]
    rows, tokens = [], []
    sentence_only = False
    for file in files:
        if file.suffix.lower() == ".srt":
            part = [[seconds(c["start"]), seconds(c["end"]), c["text"]] for c in cues(file, "S")]
        else:
            part = read_json(file)
        for a, b, raw, *extra in part:
            if not (0 <= a < b) or (rows and a < rows[-1][0]):
                raise ValueError(f"{file.name} 句子时码异常。分段文件必须已按全局时间排列")
            rows.append((a, b, raw))
            words = extra[0] if extra else None
            if not words:
                sentence_only = True
            for u, v, word in words or [(a, b, raw)]:
                if not (0 <= u <= v) or (tokens and u < tokens[-1][0]):
                    raise ValueError(f"{file.name} 词时码倒序或越界")
                tokens.append((u, v, word))
    text, times = [], []
    for a, b, raw in tokens:
        # 归一化仅供定位。原字幕、转写和数值仍须独立保留、对照。
        chars = re.sub(r"[^0-9A-Za-z%\u3400-\u9fff]", "", raw)
        for i, ch in enumerate(chars):
            text.append(ch)
            times.append((a + (b-a)*i/len(chars)) * 1000)
    if not text or any(x > y for x, y in zip(times, times[1:])):
        raise ValueError(f"{path.name} 无可用文字或有重叠倒序时间，请先核实")
    return "".join(text), times, rows, sentence_only


def rebase(track, path, rate, input_rate):
    """旧多文件实录使用输入片段累计秒数。按拼接清单校正每段的取整差。"""
    timeline = track[1]
    offsets, starts, clock, end = [], [], Fraction(0), 0
    for segment in read_json(path):
        source_rate = Fraction(segment.get("source_fps") or input_rate or 0)
        if source_rate <= 0 or Fraction(segment.get("fps", rate)) != rate:
            raise ValueError("缺原始帧率或与主轨帧率不符。旧清单须指定 --input-fps")
        if segment["start"] != end or segment["end"]-end != segment["out_frames"]:
            raise ValueError("主轨拼接记录不连续")
        length = Fraction(segment["in_frames"]) / source_rate
        if not 0 <= segment["out_frames"] - length*rate < 1:
            raise ValueError("拼接帧数与输入时长不一致，请转写最终主轨")
        offsets.append(float(clock*1000))
        starts.append(float(1000*end/rate))
        clock += length
        end = segment["end"]
    if not offsets or timeline[-1] > float(1000*clock)+1:
        raise ValueError("分段转写与拼接清单时长不符")
    def shifted(t):
        j = bisect.bisect_right(offsets, t+1e-6)-1
        return starts[j] + (t - offsets[j])
    timeline[:] = [shifted(t) for t in timeline]
    track[2][:] = [(shifted(a*1000)/1000, shifted(b*1000)/1000, text) for a,b,text in track[2]]


def pins(path):
    result = []
    if path:
        for x, y in table(path, ["source_ms", "output_ms"]):
            a, b = int(x), int(y)
            if min(a, b) < 0 or result and (a <= result[-1][0] or b <= result[-1][1]):
                raise ValueError("人工定位的两侧时码都应严格递增，重排的段落请分开核对")
            result.append((a, b))
    return result


def align(left, right, fixed):
    """用实听确定的时间对划分区间，区间内只保留按内容顺序连续匹配的文字。"""
    x, tx, sx = left[:3]
    y, ty, sy = right[:3]
    matches = []
    lo = start = 0
    for stop, finish in [*fixed, (float("inf"), float("inf"))]:
        hi = bisect.bisect_left(tx, stop)
        end = bisect.bisect_left(ty, finish)
        old, new = x[lo:hi], y[start:end]
        for a, b, count in SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks():
            if count < 3:
                continue
            phrase = old[a:a+count]
            ambiguous = old.count(phrase) > 1 or new.count(phrase) > 1
            for k in range(count):
                t, u = tx[lo+a+k], ty[start+b+k]
                if not matches or t > matches[-1][0] and u >= matches[-1][1]:
                    matches.append((t, u, "重复" if ambiguous else "文字"))
            # 两侧均匹配到末字时，才以最后一句的实际结束时间封住尾端。
            if hi == len(x) == lo+a+count and end == len(y) == start+b+count:
                t, u = sx[-1][1]*1000, sy[-1][1]*1000
                if matches and matches[-1][0] < t < stop and matches[-1][1] < u < finish:
                    matches.append((t, u, "句尾"))
        if stop != float("inf"):
            matches.append((stop, finish, "实听"))
            lo = bisect.bisect_right(tx, stop)
            start = bisect.bisect_right(ty, finish)
    return matches


class Mapping:
    def __init__(self, points, rate):
        self.points, self.rate = points, rate
        self.times = [p[0] for p in points]

    def locate(self, t):
        j = bisect.bisect_left(self.times, t)
        if j < len(self.times) and self.times[j] == t:
            _, u, method = self.points[j]
            risk = "重复用语" if method == "重复" else ""
        elif j == 0 or j == len(self.times):
            return None, "无双侧锚点"
        else:
            a, b, first = self.points[j-1]
            c, d, second = self.points[j]
            if max(c-a, d-b) > 6000 or abs((c-a)-(d-b)) > 3000:
                return None, "跨越较长缺句或停顿，需实听定位"
            u = b + (t-a)*(d-b)/(c-a)
            risk = "重复用语" if "重复" in (first, second) else ""
        frame = round(u*float(self.rate)/1000)
        return round(1000*frame/self.rate), risk

    def interval(self, a, b):
        start, r1 = self.locate(a)
        end, r2 = self.locate(b)
        flags = set(filter(None, (r1, r2)))
        if start is not None and end is not None:
            if start >= end:
                return None, None, {"区间压缩为空或次序不明"}
            if not .65 <= (end-start)/(b-a) <= 1.5:
                flags.add("两侧时长变化大")
            lo, hi = bisect.bisect_left(self.times, a), bisect.bisect_left(self.times, b)
            if hi == lo:
                flags.add("段内无匹配文字")
            if any(max(y[0]-x[0], y[1]-x[1]) > 6000
                   for x, y in zip(self.points[lo:hi], self.points[lo+1:hi+1])):
                flags.add("段内跨越缺句或长停顿")
        return start, end, flags


def spans(path, source_rate):
    if path.suffix.lower() == ".json":
        # 兼容原有工程和新版分段视频清单。绝不读取旧成片坐标来预测新位置。
        for r in read_json(path):
            key = r["shot_id"] if "shot_id" in r else r["id"]
            if "source_in_ms" in r and "source_out_ms" in r:
                a, b = int(r["source_in_ms"]), int(r["source_out_ms"])
            elif source_rate:
                a, b = round(1000*r["src"]/source_rate), round(1000*r["stop"]/source_rate)
            else:
                raise ValueError("旧 cuts.json 需要恒定原片帧率 --source-fps")
            yield str(key), a, b, r.get("label", r.get("note", ""))
    else:
        for key, a, b, note in table(path, CUT):
            yield key, int(a), int(b), note


def phrase(track, a, b, pad=0):
    if a is None or b is None:
        return ""
    text, times = track[:2]
    i, j = bisect.bisect_left(times, a), bisect.bisect_left(times, b)
    if not pad:
        return text[i:j]
    return text[max(0, i-pad):i] + "【" + text[i:j] + "】" + text[j:j+pad]


def write(path, fields, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(fields)
        out.writerows(rows)


def run(source, target, windows, dest, fps, source_fps=None, anchors=None,
        sources=None, input_fps=None, word_glob=None):
    if dest.exists() or dest.is_symlink():
        raise ValueError("输出目录已存在，请使用新目录")
    if not 0 < fps <= 1000 or source_fps is not None and source_fps <= 0:
        raise ValueError("帧率无效")
    left = speech(source)
    right = speech(target, word_glob)
    if sources:
        if word_glob and len(list(target.glob(word_glob))) != len(read_json(sources)):
            raise ValueError("旧分段实录数量与拼接清单不同，请逐段核实或直接转写完成的主轨")
        rebase(right, sources, fps, input_fps)
    fixed = pins(anchors)
    points = align(left, right, fixed)
    mapper = Mapping(points, fps)
    candidates, evidence, pairs, seen = [], [], [], set()
    for a, b, line in left[2]:
        start, end, risk = mapper.interval(round(a*1000), round(b*1000))
        actual = phrase(right, start, end)
        expected = re.sub(r"[^0-9A-Za-z%\u3400-\u9fff]", "", line)
        if actual != expected:
            risk.add("文本有差异或跨句")
        pairs.append((round(a*1000), round(b*1000), start, end, line, actual, "、".join(sorted(risk))))
    for key, a, b, note in spans(windows, source_fps):
        if key in seen or not key or not (0 <= a < b):
            raise ValueError(f"素材 {key} 编号重复、为空或原片区间无效")
        seen.add(key)
        start, end, flags = mapper.interval(a, b)
        if right[3]:
            flags.add("主轨存在仅句级时间，需逐词实听")
        before, after = phrase(left, a, b), phrase(right, start, end)
        if not before:
            flags.add("原片区间无字幕锚点")
        if start is not None and end is not None and not after:
            flags.add("主轨区间无发言")
        if (before and left[0].count(before) > 1) or (after and right[0].count(after) > 1):
            flags.add("重复用语")
        if before and after and SequenceMatcher(None, before, after, autojunk=False).ratio() < .6:
            flags.add("区间内文字差异大")
        if before and after and re.findall(r"[0-9%]+", before) != re.findall(r"[0-9%]+", after):
            flags.add("数字或百分号有差异")
        candidates.append([key, a, b, start, end, None, note])
        evidence.append([key, phrase(left, a, b, 12), phrase(right, start, end, 12), flags])
    if not candidates:
        raise ValueError("原片未登记任何素材")
    occupied = sorted((r[3], r[4], i) for i, r in enumerate(candidates)
                      if r[3] is not None and r[4] is not None)
    latest, owner = -1, 0
    for begin, end, i in occupied:
        if begin < latest:
            for j in (owner, i):
                evidence[j][-1].add("与其他候选重叠")
        if end > latest:
            latest, owner = end, i
    for row, proof in zip(candidates, evidence):
        flags = proof[-1]
        row[5] = "待核实" if flags else "候选"
        proof[-1] = "、".join(sorted(flags)) or "复听切入词、切出词并逐帧检查"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        d = Path(tmp) / "result"
        d.mkdir()
        write(d/"候选插入.csv", FIELDS, candidates)
        write(d/"前后文.csv", ["shot_id", "原片前后文", "主轨前后文", "需复核"], evidence)
        write(d/"逐句对照.csv", [*FIELDS[1:5], "原片原句", "主轨识别内容_仅供定位", "需复核"], pairs)
        write(d/"定位依据.csv", ["source_ms", "output_ms", "类型"], points)
        d.rename(dest)
    print(f"{len(pairs)} 句原字幕，{len(points)} 个定位点，{len(candidates)} 段插入，"
          f"{len(occupied)} 段有双侧时间，{sum(r[5]=='待核实' for r in candidates)} 段有疑点。"
          "所有候选都需实听复看，不能直接用于渲染。")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "target", "windows", "dest"):
        p.add_argument(name, type=Path)
    p.add_argument("--fps", required=True, type=Fraction, help="目标时间线实际帧率")
    p.add_argument("--source-fps", type=Fraction, help="旧 cuts.json 采用的原片帧率")
    p.add_argument("--anchors", type=Path, help="实听定位的 source_ms,output_ms CSV")
    p.add_argument("--word-glob", help="合并时间已累计的分段转写，例如 n*.json")
    p.add_argument("--sources", type=Path, help="仅用于按输入秒数累计的旧转写，传入主轨 sources.json")
    p.add_argument("--input-fps", type=Fraction, help="旧拼接清单缺少输入帧率时指定")
    try:
        run(**vars(p.parse_args()))
    except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError, csv.Error) as exc:
        sys.exit(f"对齐中止，{exc}")

"""按文字锚点提议三方对照，不按共同时间码硬拼，所有匹配均待实听。"""
import argparse
import csv
import json
import re
import sys
from collections import Counter
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from manuscript import without_role


def norm(text):
    # 保留数字、小数点、正负号、百分号和单位，归一化只用于检索锚点。
    return re.sub(r"[\s，,。！？!？?、；;：“”‘’\"《》]", "", text)


def cues(path, prefix):
    parsed = []
    for ix, block in enumerate(re.split(r"\n[ \t]*\n+", path.read_text(encoding="utf-8-sig").strip()), 1):
        parts = block.splitlines()
        if parts and parts[0].strip().isdigit():
            parts.pop(0)
        if len(parts) < 2:
            raise ValueError(f"{path.name} 第 {ix} 条字幕缺失，不能用空字幕代替未听辨内容。")
        times = re.fullmatch(r"\s*(\d{2,}:[0-5]\d:[0-5]\d[,.]\d{3})\s*-->\s*(\d{2,}:[0-5]\d:[0-5]\d[,.]\d{3})\s*", parts[0])
        if not times:
            raise ValueError(f"{path.name} 第 {ix} 条时码无效。")
        start, end = (t.replace(".", ",") for t in times.groups())
        if start >= end or (parsed and parsed[-1]["start"] > start):
            raise ValueError(f"{path.name} 第 {ix} 条时码顺序异常。")
        parsed.append(dict(id=f"{prefix}{ix:04d}", start=start, end=end, text="\n".join(parts[1:])))
    return parsed


def index(items):
    stream, owner = [], []
    for i, text in enumerate(items):
        clean = norm(text)
        stream.append(clean)
        owner.extend([i] * len(clean))
    return "".join(stream), owner


def match(rows, subs, field, uses):
    left, li = index(without_role(r[field], r["role"]) if r["use"] in uses else "" for r in rows)
    right, ri = index(c["text"] for c in subs)
    links = [Counter() for c in subs]
    for a, b, n in SequenceMatcher(None, left, right, autojunk=False).get_matching_blocks():
        for offset in range(n):
            links[ri[b+offset]][li[a+offset]] += 1
    matches = [[] for r in rows]
    extras = []
    for c, counts in zip(subs, links):
        length = len(norm(c["text"]))
        if not counts or sum(counts.values()) < max(1, length * 0.35):
            extras.append(c)
            continue
        for row in counts:
            matches[row].append(c)
        if len(counts) > 1:
            c["shared"] = True
    return matches, extras


def align(args):
    rows = json.loads(args.locked.read_text(encoding="utf-8-sig"))["rows"]
    source, extra_s = match(rows, cues(args.source, "S"), "original", {"配音", "保留原声", "删除"})
    avatar, extra_a = match(rows, cues(args.avatar, "A"), "final", {"配音"})
    table = []
    for row, s, a in zip(rows, source, avatar):
        flags = []
        utterance = without_role(row["original"], row["role"])
        if row["original"] != row["final"]:
            flags.append("仅去角色标签" if utterance == row["final"] else "稿件已修改")
        if row["use"] != "配音":
            flags.append(row["use"])
        for group, title, expected, required in (
                (s, "原片", utterance, row["use"] != "非口播"),
                (a, "数字人", row["final"], row["use"] == "配音")):
            if required and not group:
                flags.append(title+"未定位")
            elif group and "".join(c["text"] for c in group) != expected:
                flags.append(title+"文字有别")
            if any(c.get("shared") for c in group):
                flags.append(title+"跨段")
        table.append(dict(id=row["id"], role=row["role"], original=row["original"], final=row["final"],
                          source=s, avatar=a, flags=flags, decision="待核对"))
    for c in extra_s + extra_a:
        is_source = c["id"].startswith("S")
        table.append(dict(id=c["id"], role="", original="", final="",
                          source=[c] if is_source else [], avatar=[] if is_source else [c],
                          flags=["原片未配对" if is_source else "数字人未配对"], decision="待核对"))
    save(table, args.out)


def save(table, out):
    def cell(text):
        return escape(text).replace("\n", "<br>")

    def lines(group):
        return "<hr>".join("<small>"+cell(f"{c['id']}　{c['start']} → {c['end']}")+"</small>"+cell(c["text"])
                           for c in group) or "—"

    html = ['''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>三方核对</title><style>
body{font:16px/1.6 "Microsoft YaHei",sans-serif;margin:2rem;color:#183342;background:#f6f9f9}
h1{font-size:26px;margin:0}p,small{color:#4d6970}small{display:block;font-size:12px}
table{width:100%;border-collapse:collapse;background:white}
td,th{padding:12px;border:1px solid #cfdbdb;vertical-align:top;text-align:left;overflow-wrap:anywhere}
td:first-child{width:8%}td:last-child{width:16%}th{background:#125359;color:white;position:sticky;top:0}
tr:nth-child(2n){background:#f2f7f6}b{display:block;color:#943900}hr{border:0;border-top:1px dotted #98a9ad}
</style><h1>三方核对</h1><p>原片与数字人各用本片时码。文字锚点只辅助定位，跨段、重复句与识别结果需实听。末尾另列未配对项。</p>
<table><thead><tr><th>编号 / 角色</th><th>原片实录</th><th>上传原文</th><th>确认稿</th><th>数字人实录</th><th>差异与取舍</th></tr></thead><tbody>''']
    for r in table:
        cells = [cell(r["id"])+"<br>"+cell(r["role"]), lines(r["source"]), cell(r["original"]),
                 cell(r["final"]), lines(r["avatar"]), "<b>"+cell(" · ".join(r["flags"]))+"</b>"+cell(r["decision"])]
        html.append("<tr>"+"".join("<td>"+v+"</td>" for v in cells)+"</tr>")
    out.mkdir(parents=True, exist_ok=False)
    (out/"核对.json").write_text(json.dumps(table, ensure_ascii=False, indent=2), encoding="utf-8")
    (out/"三方核对.html").write_text("".join(html)+"</tbody></table></html>", encoding="utf-8")
    print(f"共 {len(table)} 行，其中 {sum(bool(r['flags']) for r in table)} 行有提示。请核实各行对应关系及所有未配对项。")


def stamp(t):
    seconds, ms = divmod(t, 1000)
    return f"{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d},{ms:03d}"


def mark(args):
    events = []
    seen = set()
    with args.csv.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != "id,output_in_ms,output_out_ms,status,detail".split(","):
            raise ValueError("标记表头应为 id,output_in_ms,output_out_ms,status,detail")
        for i, row in enumerate(reader, 2):
            if None in row or not all(x and x.strip() for x in row.values()):
                raise ValueError(f"标记表第 {i} 行缺列、空白或多余列。")
            row["id"] = row["id"].strip()
            if row["id"] in seen:
                raise ValueError(f"标记表第 {i} 行编号重复，请为每处差异分配唯一编号。")
            seen.add(row["id"])
            start, end = int(row["output_in_ms"]), int(row["output_out_ms"])
            if not 0 <= start < end <= args.duration_ms:
                raise ValueError(f"标记表第 {i} 行成片区间无效。")
            if row["status"] not in {"已确认差异", "待核实", "需修正", "已修复"}:
                raise ValueError(f"标记表第 {i} 行状态无效。")
            label = "[{} · {}] {}".format(row["status"], row["id"], row["detail"])
            events.append((start, end, " ".join(label.split()).replace("-->", "→").replace("<","＜").replace(">","＞")))
    if not events:
        raise ValueError("没有有效标记，请在复核报告说明复查范围。")
    # 重叠问题合并显示，避免部分播放器只显示同一时刻的最后一条字幕。
    cuts = sorted({t for start, end, _ in events for t in (start, end)})
    blocks = []
    for t, u in zip(cuts, cuts[1:]):
        labels = [label for start, end, label in events if start <= t < end]
        if labels:
            blocks.append(f"{len(blocks)+1}\n{stamp(t)} --> {stamp(u)}\n"+"\n".join(labels)+"\n\n")
    with args.srt.open("x", encoding="utf-8-sig") as f:
        f.writelines(blocks)
    print(f"{len(events)} 处差异生成 {len(blocks)} 个独立审片字幕区间。")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(required=True)
    a = sub.add_parser("align", help="根据两份独立实录 SRT 生成候选对照表")
    for key in ["locked", "source", "avatar", "out"]:
        a.add_argument(key, type=Path)
    a.set_defaults(run=align)
    r = sub.add_parser("render", help="从人工复核后的 JSON 重新生成对照表")
    r.add_argument("table", type=Path)
    r.add_argument("out", type=Path)
    r.set_defaults(run=lambda args: save(json.loads(args.table.read_text(encoding="utf-8-sig")), args.out))
    m = sub.add_parser("mark", help="从成片实测时码 CSV 生成外挂审片标记")
    m.add_argument("csv", type=Path)
    m.add_argument("duration_ms", type=int)
    m.add_argument("srt", type=Path)
    m.set_defaults(run=mark)
    args = p.parse_args()
    args.run(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, TypeError, ValueError, KeyError, AttributeError, csv.Error) as exc:
        sys.exit(f"对照中止，{exc}")

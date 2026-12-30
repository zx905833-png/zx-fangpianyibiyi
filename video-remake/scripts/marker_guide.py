"""从已核对的剪辑明细生成离线标记索引和独立审片字幕。不会改写草稿。"""
from itertools import groupby
import json
from pathlib import Path

from crosscheck import stamp


def points(rows, duration):
    """编号只表示唯一入点的时间顺序。一个点保留其全部明细及各自出点。"""
    groups = []
    seen = set()
    for start, records in groupby(sorted(rows, key=lambda x: x["start"]), lambda x: x["start"]):
        entries = list(records)
        for row in entries:
            key = row["id"].strip()
            if not key or key in seen or not row["title"].strip():
                raise ValueError("标记缺少编号、具体内容或编号重复")
            seen.add(key)
            if not (0 <= start < row["end"] <= duration):
                raise ValueError(f"{key} 标记时段无效或越界")
        groups.append(dict(no=len(groups) + 1, start=start, items=entries))
    if not groups:
        raise ValueError("没有可查的标记")
    return groups


def subtitles(groups, duration, path):
    """提示从标记处开始。短接话延长阅读时间，密集处并列，互不覆盖。"""
    pending = []
    with path.open("x", encoding="utf-8-sig") as f:
        for i, group in enumerate(groups):
            t = group["start"]
            end = min(t + 5000, groups[i+1]["start"] if i+1 < len(groups) else duration)
            pending = [g for g in pending if t - g["start"] < 2500]
            pending.append(group)
            f.write(f"{i+1}\n{stamp(t)} --> {stamp(end)}\n")
            for g in pending:
                for item in g["items"]:
                    line = f'标记{g["no"]} · {item["id"]}  {item.get("prompt") or item["title"]}'
                    line = " ".join(line.split()).replace("-->", "→").replace("<", "＜").replace(">", "＞")
                    f.write(line + "\n")
            f.write("\n")


def guide(episodes, path):
    """媒体链接采用相对于索引的本地路径。所有文字由页面按纯文本展示。"""
    data = json.dumps(episodes, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    with path.open("x", encoding="utf-8") as f:
        f.write(template.replace("/*MARKER_DATA*/", data.replace("<", "\\u003c")))


def from_report(rows, movie, duration, url, dest, fps=None):
    records = []
    for r in rows:
        context = []
        if r.get("source_text"):
            context.append("原字幕或画面「" + r["source_text"] + "」")
        if r.get("host_text"):
            context.append("实际口播「" + r["host_text"] + "」")
        prompt = "，".join(x for x in (r["detail"], r["decision"]) if x)
        records.append(dict(id=r["id"], start=r["output"][0], end=r["output"][1], prompt=prompt,
                            title=r["detail"], category=r["status"], evidence="  ".join(context),
                            decision=r["decision"], orig=r.get("source", [None])[0]))
    groups = points(records, duration)
    srt = "标记说明_仅审片.srt"
    subtitles(groups, duration, dest / srt)
    guide([dict(title=movie, points=groups, srt=srt, media=url, fps=fps,
                note="按剪辑时码排列，剪映标记名称和位置须在草稿中核实。")],
          dest / "标记说明.html")

"""按剪辑明细生成标记查询页和独立字幕。传入成片时同时生成抽帧审片页。"""
import argparse
import csv
from html import escape
import os
from pathlib import Path, PureWindowsPath
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote

import marker_guide
import video_qc
from crosscheck import mark, stamp


FIELDS = ("id,output_in_ms,output_out_ms,status,detail,source_in_ms,source_out_ms,"
          "source_text,host_file,host_in_ms,host_text,decision").split(",")


def read_rows(csv_path, media):
    rows = []
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != FIELDS:
            raise ValueError("表头应为 " + ",".join(FIELDS))
        for n, row in enumerate(reader, 2):
            if None in row or None in row.values():
                raise ValueError(f"明细第 {n} 行列数有误")
            row = {k: v.strip() for k, v in row.items()}
            for side, label in video_qc.SIDES.items():
                keys = [f"{side}_{k}_ms" for k in ("in", "out")]
                if side == "source" and not any(row[k] for k in keys):
                    continue
                if not all(row[k].isdecimal() for k in keys):
                    raise ValueError(f"明细第 {n} 行{label}起止须成对填写非负整数毫秒")
                start, end = (int(row[k]) for k in keys)
                if start >= end or (side in media and end > media[side]["duration_ms"]):
                    raise ValueError(f"明细第 {n} 行{label}区间无效或越界")
                row[side] = start, end
            if row["host_in_ms"] and not row["host_in_ms"].isdecimal():
                raise ValueError(f"明细第 {n} 行口播段内时码无效")
            host = PureWindowsPath(row["host_file"])
            if host.anchor:
                row["host_file"] = host.name
            rows.append(row)
    return sorted(rows, key=lambda r: r["output"])


def frames(media, side, rows, dest):
    """按该片自身实际帧时间取样。多个标记选到同一帧时只解码一次。"""
    selected = [r for r in rows if side in r]
    if not selected:
        return
    pts = video_qc.timestamps(media)
    numbers = []
    for row in selected:
        a, b = video_qc.frame_span(pts, row[side])
        # 超短区间内没有新帧时，选此时仍在显示的上一帧并标明实际时间。
        numbers.append((a + b) // 2 if a < b else max(0, a - 1))
    ordered = sorted(set(numbers))
    video_qc.extract(media, video_qc.frame_filter(ordered), len(ordered), dest / side,
                     ",scale=512:288:force_original_aspect_ratio=decrease,setsar=1,format=rgb24")
    paths = {n: f"{side}/{i:06d}.png" for i, n in enumerate(ordered, 1)}
    for row, n in zip(selected, numbers):
        row[side + "_image"] = paths[n], pts[n]


def clip_url(video, dest):
    try:
        return quote(Path(os.path.relpath(video, dest)).as_posix())
    except ValueError:  # Windows 跨卷时由用户在浏览器里选片。
        return ""


def tc(ms):
    return stamp(ms).replace(",", ".")


def picture(row, side):
    label = video_qc.SIDES[side]
    if side not in row:
        return "<figure><b>原片</b><small>无对应区间</small></figure>"
    start, end = row[side]
    image = row.get(side + "_image")
    if image:
        path, ms = image
        body = (f'<a href="{path}" target="_blank" rel="noopener"><img src="{path}" '
                f'alt="{label}抽查帧 {tc(ms)}" loading="lazy"></a><small>抽查帧 {tc(ms)}</small>')
    else:
        body = "<small>未指定原片，时码及画面未核实</small>"
    return f"<figure><b>{label}</b> {tc(start)} – {tc(end)}{body}</figure>"


def card(row):
    host = escape(row["host_file"]) or "未注明"
    if row["host_in_ms"]:
        host += " · 段内 " + tc(int(row["host_in_ms"]))
    details = "".join(f"<dt>{title}</dt><dd>{escape(row[key]) or '—'}</dd>"
                      for title, key in (("原字幕或画面", "source_text"),
                                         ("实际口播", "host_text"), ("处理与依据", "decision")))
    return f"""<article data-status="{escape(row['status'])}">
<header><strong>{escape(row['id'])}</strong><span>{escape(row['status'])}</span>
<button data-ms="{row['output'][0]}">定位成片 {tc(row['output'][0])}</button></header>
<h2>{escape(row['detail'])}</h2>
<div class="pair">{picture(row, 'source')}{picture(row, 'output')}</div>
<dl><dt>口播文件</dt><dd>{host}</dd>{details}</dl></article>"""


STYLE = """
*{box-sizing:border-box}body{margin:0 auto;padding:24px;max-width:1550px;background:#f2f6f5;color:#173937;
font:16px/1.65 'Microsoft YaHei',sans-serif;overflow-wrap:anywhere}h1{font-size:25px;margin:0}
h2{font-size:18px;margin:12px 0}main{display:grid;grid-template-columns:2fr 3fr;gap:24px}
aside{position:sticky;top:18px;align-self:start}video{width:100%;max-height:46vh;background:#102524;border-radius:12px}
article{background:white;border:1px solid #d7e4e2;border-radius:16px;padding:18px;margin-bottom:16px}
article.current{border-color:#167e74;box-shadow:0 0 0 2px #8ed0c8}header{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
span{color:#065d59;background:#e4f3ef;padding:3px 10px;border-radius:8px}
[data-status="需修正"] span,[data-status="待核实"] span{color:#9d350b;background:#fff0de}
button,select{border:1px solid #87aaa6;padding:8px;border-radius:8px;color:inherit;background:white;cursor:pointer}
button{margin-left:auto;background:#095951;color:white;border-color:transparent}a{color:#106a62}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:12px}figure{margin:0;font:13px/1.8 monospace}
img{display:block;width:100%;object-fit:contain;aspect-ratio:16/9;background:#172928;margin:5px 0;border-radius:6px}
small{display:block;color:#526f6c}dl{display:grid;grid-template-columns:7em 1fr;margin-bottom:0;gap:5px}dd{margin:0;white-space:pre-wrap}dt{color:#526f6c}
@media(max-width:900px){main{display:block}aside{position:static;margin-bottom:20px}}
@media(max-width:540px){.pair{display:block}body{padding:12px}dl{grid-template-columns:1fr}button{margin-left:0}}
"""

SCRIPT = """
const player=document.querySelector('video'), note=document.querySelector('#note');
let ms=null, local=null;
function locate(){
  if(ms!==null && player.readyState>=1){player.pause();player.currentTime=ms/1000;}
}
player.onloadedmetadata=()=>{note.textContent='已载入，请核对本次成片版本。'; locate();};
player.onerror=()=>{note.textContent='未能自动载入，请手动选择本次成片。';};
document.querySelector('input').onchange=e=>{
  const file=e.target.files[0]; if(!file)return;
  if(local) URL.revokeObjectURL(local);
  local=URL.createObjectURL(file); player.src=local;
};
for(const b of document.querySelectorAll('button')) b.onclick=()=>{
  document.querySelector('.current')?.classList.remove('current');
  b.closest('article').classList.add('current');
  ms=Number(b.dataset.ms); locate();
  if(matchMedia('(max-width:900px)').matches) player.scrollIntoView({block:'center'});
};
document.querySelector('select').onchange=e=>{
  for(const a of document.querySelectorAll('article')) a.hidden=!!e.target.value && a.dataset.status!==e.target.value;
};
if(player.dataset.src)player.src=player.dataset.src;
"""


def write_marker_text(rows, path):
    """准备可逐条粘贴到剪映标记的文字。此处不操作或验证草稿。"""
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["编号", "成片落点", "标记文字", "剪映核实状态", "按入点排序的标记序号"])
        order = {}
        for row in rows:
            start, end = map(tc, row["output"])
            parts = [f'{row["id"]} {row["status"]}', row["detail"], f"{start}–{end}"]
            if "source" in row:
                parts.append("原片 " + tc(row["source"][0]))
            if row["source_text"]:
                parts.append("原字幕「" + row["source_text"] + "」")
            if row["host_text"]:
                parts.append("实说「" + row["host_text"] + "」")
            if row["decision"]:
                parts.append(row["decision"])
            text = "｜".join(" ".join(part.splitlines()) for part in parts)
            writer.writerow([row["id"], start, text, "未核实", order.setdefault(start, len(order)+1)])


def build(video, csv_path, dest, source=None, timeline_ms=None, timeline_fps=None):
    if timeline_fps is not None and (not isinstance(timeline_fps, int) or timeline_fps < 1):
        raise ValueError("时间线帧率须为正整数，非整数帧率请省略并使用毫秒时码")
    if video is None:
        if not timeline_ms or timeline_ms < 1 or source is not None:
            raise ValueError("未提供成片时请用 --timeline-ms 指定剪辑总毫秒数，并省略 --source")
    elif timeline_ms is not None:
        raise ValueError("指定成片后使用实测时长，请省略 --timeline-ms")
    dest = dest.absolute()
    if dest.exists() or dest.is_symlink():
        raise ValueError("输出目录已存在，请使用新目录")
    media = {}
    for side, path in (("output", video), ("source", source)):
        if path is None:
            continue
        media[side] = video_qc.probe(path.resolve(strict=True), video_qc.SIDES[side], [])
        if not media[side]["video"]:
            raise ValueError(video_qc.SIDES[side] + "缺视频轨")
    duration = media["output"]["duration_ms"] if video else timeline_ms
    rows = read_rows(csv_path, media)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as scratch:
        stage = Path(scratch) / "report"
        stage.mkdir()
        sheet = stage / "差异.csv"
        with sheet.open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS[:5], extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        mark(argparse.Namespace(csv=sheet, duration_ms=duration, srt=stage / "差异标记.srt"))
        write_marker_text(rows, stage / "剪映标记文案.csv")
        link = clip_url(video.resolve(), dest) if video else ""
        marker_guide.from_report(rows, video.name if video else csv_path.stem, duration, link, stage, timeline_fps)
        if video is None:
            stage.rename(dest)
            return
        for side, item in media.items():
            frames(item, side, rows, stage)
        url = escape(link)
        options = "".join(f"<option>{escape(s)}</option>" for s in sorted({r["status"] for r in rows}))
        page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>成片差异核对</title><style>{STYLE}</style>
<main><aside><h1>成片差异核对 · {len(rows)} 处</h1><p>{escape(video.name)} · {tc(media['output']['duration_ms'])}</p>
<video controls preload="metadata" data-src="{url}"></video>
<small id="note">如未载入或路径已变，请在下方选择本次成片。</small>
<label>选择成片 <input type="file" accept="video/*"></label>
<p><a href="标记说明.html">按标记序号、时间或关键词查说明</a> · <a href="标记说明_仅审片.srt" download>审片提示字幕</a></p>
<p><label>筛选 <select><option value="">全部状态</option>{options}</select></label>
 · <a href="差异.csv" download>差异清单</a> · <a href="差异标记.srt" download>外挂标记</a>
 · <a href="剪映标记文案.csv" download>剪映标记文案（需在草稿核实）</a></p>
<small>点击定位按钮跳到成片入点。两侧时码各自从首帧起算，精度为毫秒。
图片仅供抽查，人物残留和转场仍需逐帧复核。</small></aside>
<section>{''.join(card(row) for row in rows)}</section></main><script>{SCRIPT}</script></html>"""
        (stage / "审片.html").write_text(page, encoding="utf-8")
        stage.rename(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, nargs="?", help="已导出的成片。未导出时使用 --timeline-ms")
    for param in ("csv_path", "dest"):
        parser.add_argument(param, type=Path)
    parser.add_argument("--timeline-ms", type=int, help="无成片时提供已核实的剪映时间线总毫秒数")
    parser.add_argument("--timeline-fps", type=int, help="已核实的整数时间线帧率，启用时:分:秒:帧查询")
    parser.add_argument("--source", type=Path, help="原片，用于独立时码抽帧")
    try:
        build(**vars(parser.parse_args()))
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        sys.exit(f"审片页生成失败，{exc}")

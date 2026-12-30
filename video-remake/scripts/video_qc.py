"""本地检查仿片主时间线映射并生成原片、成片画面对照。需 ffmpeg 和 ffprobe。"""
import argparse
import bisect
import csv
from html import escape
import json
import subprocess
import sys
import tempfile
from pathlib import Path


FIELDS = "shot_id,source_in_ms,source_out_ms,output_in_ms,output_out_ms,action,note".split(",")
SIDES = {"source": "原片", "output": "成片"}
FFMPEG = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n"]


def run(*args):
    proc = subprocess.run(args, capture_output=True)
    if proc.returncode or proc.stderr:
        raise ValueError(proc.stderr.decode("utf-8", "replace")[-1200:] or f"{args[0]} 执行失败")
    return proc.stdout


def probe(path, label, errors):
    info = json.loads(run("ffprobe", "-v", "error", "-show_entries",
                          "format=duration:stream=index,codec_type,codec_name,width,height,"
                          "avg_frame_rate,duration,sample_rate,channels,start_time:stream_disposition=attached_pic",
                          "-of", "json", path))
    video = [s for s in info["streams"] if s["codec_type"] == "video"
             and not s["disposition"]["attached_pic"]]
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    if not audio:
        errors.append(f"{label}缺音轨")
    if not video:
        errors.append(f"{label}缺视频轨")
    first = video[0] if video else {}
    duration = first.get("duration") or info["format"].get("duration")
    if not duration:
        raise ValueError(f"无法确定{label}时长")
    return {"path": str(path), "duration_ms": round(float(duration) * 1000),
            "duration_basis": "video" if first.get("duration") else "container",
            "video": first, "audio": audio}


def read_shots(path, media, errors, *, inserts=False, allow_empty=False):
    seen, shots = set(), []
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if rows.fieldnames != FIELDS:
            raise ValueError("CSV 表头应为 " + ",".join(FIELDS))
        for i, row in enumerate(rows, 1):
            if None in row or None in row.values():
                errors.append(f"记录 {i} 列数不符")
                continue
            name, action = row["shot_id"].strip(), row["action"].strip()
            tag = ("插入素材" if inserts else "记录") + f" {i} [{name}]"
            if not name or name in seen:
                errors.append(f"{tag} 编号为空或重复")
            seen.add(name)
            if action not in (("保留",) if inserts else ("保留", "替换", "新增", "删除")):
                errors.append(f"{tag} 动作无效")
                continue
            shot = {"row": i, "shot_id": name, "action": action, "note": row["note"]}
            valid = True
            for side, label in SIDES.items():
                pair = [row[f"{side}_{k}_ms"].strip() for k in ("in", "out")]
                if action == {"source": "新增", "output": "删除"}[side]:
                    if any(pair):
                        errors.append(f"{tag} {label}时码应留空")
                    continue
                if not all(x.isdecimal() for x in pair):
                    errors.append(f"{tag} {label}时码需为非负整数毫秒")
                    valid = False
                    continue
                start, end = map(int, pair)
                if start >= end or (side in media and end > media[side]["duration_ms"]):
                    errors.append(f"{tag} {label}时码倒置、为空或越界 {start}–{end} ms")
                    valid = False
                shot[side] = [start, end]
            if valid:
                shots.append(shot)
    if not shots and not (inserts and allow_empty):
        errors.append("无有效插入素材" if inserts else "无有效镜头")
    if inserts:
        # 插画轨不覆盖整部成片，不能把主播单独出镜的区间算作缺口。
        return shots
    for side, label in SIDES.items():
        cursor = 0
        for start, end in sorted(s[side] for s in shots if side in s):
            if start > cursor:
                errors.append(f"{label}缺口 {cursor}–{start} ms")
            elif start < cursor:
                errors.append(f"{label}重叠 {start}–{min(cursor, end)} ms")
            cursor = max(cursor, end)
        if cursor < media[side]["duration_ms"]:
            errors.append(f"{label}缺口 {cursor}–{media[side]['duration_ms']} ms")
    return shots


def timestamps(item):
    # 使用解码帧实际时间，不按平均帧率推算。每条时间线独立从首帧 0 ms 起算。
    data = json.loads(run("ffprobe", "-v", "error", "-select_streams", str(item["video"]["index"]),
                          "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", item["path"]))
    pts = [float(frame["best_effort_timestamp_time"]) for frame in data["frames"]]
    if not pts or any(a > b for a, b in zip(pts, pts[1:])):
        raise ValueError(f"帧时间戳无效 {item['path']}")
    return [round((t - pts[0]) * 1000) for t in pts]


def frame_span(pts, pair):
    return tuple(bisect.bisect_left(pts, t) for t in pair)


def frame_filter(ordered):
    # 长加法链会超过 FFmpeg 表达式深度限制，按帧号折半选择。
    if len(ordered) <= 16:
        return "+".join(f"eq(n,{i})" for i in ordered)
    mid = len(ordered) // 2
    return f"if(lt(n,{ordered[mid]}),{frame_filter(ordered[:mid])},{frame_filter(ordered[mid:])})"


def extract(item, selection, count, directory, scale=""):
    directory.mkdir()
    expr = f"select='{selection}'{scale}"
    vf = ["-vf", expr]
    if len(expr) > 24000:  # Windows 命令长度限制，较长列表从文件读取。
        spec = directory / "filter.txt"
        spec.write_text(expr, encoding="ascii")
        vf = ["-/filter:v", spec]
    run(*FFMPEG, "-i", item["path"], "-map", f"0:{item['video']['index']}", *vf,
        "-frames:v", str(count), "-fps_mode", "passthrough", directory / "%06d.png")
    if len(list(directory.glob("*.png"))) != count:
        raise ValueError(f"解码帧数与预期不符 {item['path']}")


def sheets(media, pts, shots, dest, errors):
    dest.mkdir()
    with tempfile.TemporaryDirectory(prefix="shot-qc-", dir=dest) as tmp:
        root = Path(tmp)
        blank = root / "blank.png"
        run(*FFMPEG, "-f", "lavfi", "-i", "color=black:s=480x270", "-pix_fmt", "rgb24",
            "-frames:v", "1", blank)
        images = {}
        for side, label in SIDES.items():
            selected = set()
            for s in shots:
                if side not in s:
                    continue
                a, b = frame_span(pts[side], s[side])
                if a == b:
                    errors.append(f"记录 {s['row']} {label}区间无帧时间戳")
                    continue
                indices = [a, (a + b) // 2, b - 1]
                s[f"{side}_sample_ms"] = [pts[side][i] for i in indices]
                s[f"{side}_frames"] = indices
                selected.update(indices)
            ordered = sorted(selected)
            if ordered:
                extract(media[side], frame_filter(ordered), len(ordered), root / side,
                        ",scale=480:270:force_original_aspect_ratio=decrease,pad=480:270:(ow-iw)/2:(oh-ih)/2,setsar=1,format=rgb24")
            images[side] = {n: root / side / f"{j:06d}.png" for j, n in enumerate(ordered, 1)}
        for s in shots:
            if any(side in s and f"{side}_frames" not in s for side in SIDES):
                continue
            paths = [images[side].get(n, blank) for side in SIDES
                     for n in s.get(f"{side}_frames", [None] * 3)]
            name = f"{s['row']:05d}.png"
            result = subprocess.run([*FFMPEG, "-f", "image2pipe", "-c:v", "png", "-i", "pipe:0",
                                     "-vf", "format=rgb24,tile=3x2:padding=4:color=gray",
                                     "-frames:v", "1", dest / name], capture_output=True,
                                    input=b"".join(p.read_bytes() for p in paths))
            if result.returncode or not (dest / name).is_file():
                raise ValueError(result.stderr.decode("utf-8", "replace")[-1200:] or "拼图失败")
            s["sheet"] = f"sheets/{name}"


def export_frames(item, pts, pair, dest):
    a, b = frame_span(pts, pair)
    if not 0 <= pair[0] < pair[1] <= item["duration_ms"] or a == b:
        raise ValueError("--frames 区间越界或没有帧时间戳")
    extract(item, f"between(n,{a},{b-1})", b - a, dest)
    with (dest / "frames.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(("filename", "output_frame_index_0", "output_pts_ms"))
        writer.writerows((f"{i-a+1:06d}.png", i, pts[i]) for i in range(a, b))


def insert_edges(media, pts, inserts, dest, radius, errors):
    """按两片各自的实际帧时间戳，逐个展示素材入点和出点前后的连续帧。"""
    dest.mkdir()
    files = {}
    for side, label in SIDES.items():
        timeline = pts[side]
        selected = set()
        for item in inserts:
            first, end = frame_span(timeline, item[side])
            if first >= end:
                errors.append(f"插入素材 {item['shot_id']} {label}区间无实际帧")
                item[side + "_edges"] = [[], []]
                continue
            edges = []
            for cut in (first, end):
                frames = []
                for n in range(max(0, cut - radius), min(len(timeline), cut + radius)):
                    selected.add(n)
                    frames.append(dict(index=n, pts_ms=timeline[n], offset=n-cut, inside=first <= n < end))
                edges.append(frames)
            item[side + "_edges"] = edges
        ordered = sorted(selected)
        if ordered:
            extract(media[side], frame_filter(ordered), len(ordered), dest / side,
                    ",scale=640:360:force_original_aspect_ratio=decrease,setsar=1,format=rgb24")
        files[side] = {n: f"{side}/{i:06d}.png" for i, n in enumerate(ordered, 1)}

    parts = ['''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>插入素材逐帧核查</title><style>
body{margin:2rem;color:#19353c;background:#f3f6f6;font:16px/1.55 "Microsoft YaHei",sans-serif}
section{margin:1.5rem 0;padding:1rem;background:white;border-radius:10px}
h1,h2,h3,p{margin:.3rem 0 .7rem}h2{font-size:20px}h3{font-size:16px}
.frames{display:flex;gap:5px;overflow:auto;margin:.3rem 0 1rem}
figure{flex:1 0 155px;margin:0;padding:4px;background:#eff1f3;font-size:13px}
figure.in{background:#d7f2e9}figure.cut{border-left:4px solid #be4a16}
img{width:100%;aspect-ratio:16/9;object-fit:contain;background:#10191b;display:block}
</style><h1>插入素材逐帧核查</h1>
<p>原片和成片各用本片的帧序号与毫秒。绿色为选用区间，橙线为切点。点击可打开单帧。逐张检查原人物、旧包装和转场残影。</p>''']
    for item in inserts:
        parts.append(f'<section><h2>{escape(item["shot_id"])}　{escape(item["note"])}</h2>')
        for k, point in enumerate(("入点", "出点")):
            for side, label in SIDES.items():
                parts.append(f'<h3>{point} · {label} {item[side][k]} ms</h3><div class="frames">')
                frames = item[side + "_edges"][k]
                if not frames:
                    parts.append("无帧可核验")
                for frame in frames:
                    n, off = frame["index"], frame["offset"]
                    url = files[side][n]
                    css = ("in" if frame["inside"] else "") + (" cut" if off == 0 else "")
                    parts.append(f'<figure class="{css}"><a href="{url}"><img loading="lazy" '
                                 f'src="{url}" alt="{label}帧 {n}"></a><figcaption>'
                                 f'{off:+d} 帧 · #{n} · {frame["pts_ms"]} ms</figcaption></figure>')
                parts.append("</div>")
        parts.append("</section>")
    (dest / "切点.html").write_text("".join(parts) + "</html>", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("source", "output", "shots_csv", "new_dir"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--no-sheets", action="store_true", help="仅核对表与流信息，跳过对照图")
    parser.add_argument("--frames", nargs=2, type=int, metavar=("START_MS", "END_MS"),
                        help="导出成片左闭右开区间内的全部帧，时间从首帧起算")
    parser.add_argument("--inserts", type=Path, help="保留素材 CSV，表头同镜头表，每行只填一处真实保留区间")
    parser.add_argument("--edge-frames", type=int, default=3, help="插入素材每个切点前后各取几帧，默认 3")
    args = parser.parse_args()
    dest = args.new_dir.resolve()
    if dest.exists():
        parser.error("输出目录已存在，请指定新目录")
    if args.edge_frames < 1:
        parser.error("--edge-frames 至少为 1")
    errors = []
    report = {"scope": "仅技术核对。人物残留、内容对应、字幕及声音均待人工核查。",
              "layout": "上原片下成片，左中右为首中尾帧。新增或删除的空侧为黑色。帧号从 0 开始。",
              "issues": errors}
    media = report["media"] = {side: probe(getattr(args, side).resolve(), label, errors)
                               for side, label in SIDES.items()}
    shots = report["shots"] = read_shots(args.shots_csv, media, errors)
    inserts = []
    if args.inserts:
        inserts = report["inserts"] = read_shots(args.inserts, media, errors, inserts=True)
    dest.mkdir(parents=True)
    try:
        need_sheets = not args.no_sheets and shots and all(m["video"] for m in media.values())
        need_edges = inserts and all(m["video"] for m in media.values())
        pts = {side: timestamps(m) for side, m in media.items()
               if need_sheets or need_edges or (side == "output" and args.frames and m["video"])}
        if need_sheets:
            sheets(media, pts, shots, dest / "sheets", errors)
        if need_edges:
            insert_edges(media, pts, inserts, dest / "edges", args.edge_frames, errors)
            report["edge_page"] = "edges/切点.html"
        if args.frames and "output" in pts:
            export_frames(media["output"], pts["output"], args.frames, dest / "frames")
            report["output_frame_range_ms"] = args.frames
    except (OSError, KeyError, ValueError) as exc:
        errors.append(f"复核中断 {exc}")
        raise
    finally:
        (dest / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(shots)} 条有效时段，{len(errors)} 项技术问题。内容待人工复核。{dest / 'report.json'}")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, csv.Error) as exc:
        print(f"检查失败 {exc}", file=sys.stderr)
        sys.exit(2)

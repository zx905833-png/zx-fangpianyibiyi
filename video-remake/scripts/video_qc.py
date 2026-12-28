"""本地检查仿片主时间线映射并生成原片、成片画面对照。需 ffmpeg 和 ffprobe。"""
import argparse
import bisect
import csv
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


def read_shots(path, media, errors):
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
            tag = f"记录 {i} [{name}]"
            if not name or name in seen:
                errors.append(f"{tag} 编号为空或重复")
            seen.add(name)
            if action not in ("保留", "替换", "新增", "删除"):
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
                if not start < end <= media[side]["duration_ms"]:
                    errors.append(f"{tag} {label}时码倒置、为空或越界 {start}–{end} ms")
                    valid = False
                shot[side] = [start, end]
            if valid:
                shots.append(shot)
    if not shots:
        errors.append("无有效镜头")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("source", "output", "shots_csv", "new_dir"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--no-sheets", action="store_true", help="仅核对表与流信息，跳过对照图")
    parser.add_argument("--frames", nargs=2, type=int, metavar=("START_MS", "END_MS"),
                        help="导出成片左闭右开区间内的全部帧，时间从首帧起算")
    args = parser.parse_args()
    dest = args.new_dir.resolve()
    if dest.exists():
        parser.error("输出目录已存在，请指定新目录")
    errors = []
    report = {"scope": "仅技术核对。人物残留、内容对应、字幕及声音均待人工核查。",
              "layout": "上原片下成片，左中右为首中尾帧。新增或删除的空侧为黑色。帧号从 0 开始。",
              "issues": errors}
    media = report["media"] = {side: probe(getattr(args, side).resolve(), label, errors)
                               for side, label in SIDES.items()}
    shots = report["shots"] = read_shots(args.shots_csv, media, errors)
    dest.mkdir(parents=True)
    try:
        need_sheets = not args.no_sheets and shots and all(m["video"] for m in media.values())
        pts = {side: timestamps(m) for side, m in media.items()
               if need_sheets or (side == "output" and args.frames and m["video"])}
        if need_sheets:
            sheets(media, pts, shots, dest / "sheets", errors)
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

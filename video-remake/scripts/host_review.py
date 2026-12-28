"""按最终成片准备逐帧复查图，核验原主持人复检记录及素材与实际口播的时间关系。"""
import argparse
import bisect
import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import video_qc as qc


COVER = "section first_frame end_frame start_ms end_ms".split()
REVIEW = COVER + ["visual", "audio", "note"]
CLIP = "shot_id source_in_ms source_out_ms output_in_ms output_out_ms note".split()
PLACEMENT = CLIP + "cue_in_ms cue_out_ms cue_text observed position evidence".split()
TILE = 12


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, fieldnames=fields)
        out.writeheader()
        out.writerows(rows)


def sections(pts, duration, seconds, version):
    if seconds < 1 or duration <= pts[-1]:
        raise ValueError("分段秒数或末帧时长无效")
    start = 0
    rows = []
    while start < len(pts):
        end = bisect.bisect_left(pts, pts[start] + seconds * 1000, lo=start + 1)
        end_ms = pts[end] if end < len(pts) else duration
        rows.append(dict(section=f"{version[:10]}-{len(rows)+1:04d}", first_frame=start,
                         end_frame=end, start_ms=pts[start], end_ms=end_ms))
        start = end
    return rows


def load_clips(path, source, media, pts):
    errors = []
    streams = {"output": media}
    if source:
        streams["source"] = qc.probe(source.resolve(strict=True), "原片", errors)
        if not streams["source"]["video"]:
            raise ValueError("原片缺视频轨")
    inserts = qc.read_shots(path, streams, errors, inserts=True)
    if errors:
        raise ValueError(" / ".join(errors))
    clips = []
    for item in inserts:
        a, b = qc.frame_span(pts, item["output"])
        if a == b:
            raise ValueError(f'{item["shot_id"]} 在成片中没有对应帧，请按实际帧时码核对')
        clips.append(dict(shot_id=item["shot_id"], note=item["note"],
                          source_in_ms=item["source"][0], source_out_ms=item["source"][1],
                          output_in_ms=item["output"][0], output_out_ms=item["output"][1]))
    return sorted(clips, key=lambda row: row["output_in_ms"])


def make_sheets(dest, media, pts):
    folder = dest / "sheets"
    folder.mkdir()
    # 不按固定帧率重采样，按解码顺序保留每帧。并行解码全片音轨以发现解码错误。
    qc.run(*qc.FFMPEG, "-i", media["path"], "-map", f'0:{media["video"]["index"]}',
           "-vf", "scale=384:384:force_original_aspect_ratio=decrease:force_divisible_by=2,"
           "setsar=1,format=yuvj420p,tile=4x3", "-fps_mode", "passthrough", "-q:v", "3",
           folder / "%06d.jpg", "-map", "0:a", "-f", "null", "-")
    rows = []
    for i in range(0, len(pts), TILE):
        page = folder / f"{i // TILE + 1:06d}.jpg"
        if page.stat().st_size == 0:
            raise ValueError(f"逐帧图为空 {page.name}")
        end = min(len(pts), i + TILE)
        rows.append(dict(sheet="sheets/" + page.name, first_frame=i, end_frame=end,
                         start_ms=pts[i], end_ms=pts[end] if end < len(pts) else media["duration_ms"]))
    if len(list(folder.glob("*.jpg"))) != len(rows):
        raise ValueError("逐帧图数量与实际解码帧数不符")
    write_csv(dest / "sheets.csv", ["sheet", *COVER[1:]], rows)


def prepare(video, dest, seconds, inserts, source):
    if dest.exists() or dest.is_symlink():
        raise ValueError("请使用新的终检目录，以保留原记录")
    if source and not inserts:
        raise ValueError("--source 需配合 --inserts")
    video = video.resolve(strict=True)
    errors = []
    media = qc.probe(video, "成片", errors)
    if errors:
        raise ValueError(" / ".join(errors))
    version = digest(video)
    pts = qc.timestamps(media)
    duration = media["duration_ms"]
    parts = sections(pts, duration, seconds, version)
    clips = load_clips(inserts, source, media, pts) if inserts else []
    manifest = dict(sha256=version, frames=len(pts), duration_ms=duration,
                    audio_streams=media["audio"], sections=parts, clips=clips,
                    inserts_sha256=digest(inserts) if inserts else None)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "review"
        stage.mkdir()
        make_sheets(stage, media, pts)
        write_csv(stage / "review.csv", REVIEW,
                  (dict(s, visual="待核实", audio="待核实") for s in parts))
        if clips:
            write_csv(stage / "placements.csv", PLACEMENT,
                      (dict(c, position="待核实") for c in clips))
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        stage.rename(dest)
    print(f"待复检 {len(pts)} 帧，{len(parts)} 段，{len(media['audio'])} 条音轨。"
          f"需逐处核实的插入素材 {len(clips)} 段。生成表格和缩略图不代表已检查内容。")


def read_records(path, fields, fixed, expected, problems):
    key = fixed[0]
    actual = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != fields:
            raise ValueError(f"{path.name} 表头不符")
        for i, row in enumerate(reader, 2):
            if None in row or None in row.values() or not row[key].strip():
                raise ValueError(f"{path.name} 第 {i} 行格式错误或缺少编号")
            if row[key] in actual:
                problems.append(f"重复编号 {row[key]}")
            actual[row[key]] = row
    for original in expected:
        name = original[key]
        row = actual.pop(name, None)
        if row is None:
            problems.append(f"漏检 {name}，{original[fixed[3]]}–{original[fixed[4]]} ms")
        elif any(row[k] != str(original[k]) for k in fixed):
            problems.append(f"{name} 基础信息有变，需按实际版本重新核对")
        else:
            yield row
    problems.extend(f"未知编号 {name}" for name in actual)


def check_position(row, duration):
    if any(not row[k].strip() for k in ("cue_text", "observed", "evidence")):
        return "缺实际台词、画面描述或复核依据"
    if not all(row[k].isdecimal() for k in ("cue_in_ms", "cue_out_ms")):
        return "缺对应口播的成片时码"
    left, right = int(row["cue_in_ms"]), int(row["cue_out_ms"])
    if not 0 <= left < right <= duration:
        return "口播时码无效或越界"
    start, end = int(row["output_in_ms"]), int(row["output_out_ms"])
    if row["position"] == "已确认例外" and row["evidence"].startswith("用户确认：") and row["evidence"][5:].strip():
        return None
    if start >= right or end <= left:
        return f"与口播 {left}–{right} ms 完全错位"
    drift = []
    if start < left:
        drift.append(f"提前 {left - start} ms")
    if end > right:
        drift.append(f"拖尾 {end - right} ms")
    if drift:
        return "、".join(drift)
    if row["position"] != "对位":
        return "内容、顺序或位置尚未核实为对位"
    return None


def check(video, dest, inserts):
    info = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    if digest(video) != info["sha256"]:
        raise ValueError("成片已变化，请对当前文件重新做全片终检")
    if inserts and digest(inserts) != info["inserts_sha256"]:
        raise ValueError("保留素材表已变化，请重新确认各段位置")
    parts, clips = info["sections"], info["clips"]
    if not parts or bool(clips) != bool(info["inserts_sha256"]):
        raise ValueError("终检清单不完整")
    frame = ms = 0
    for part in parts:
        if (part["first_frame"] != frame or part["start_ms"] != ms
                or part["end_frame"] <= frame or part["end_ms"] <= ms):
            raise ValueError("终检区间存在缺口或重叠")
        frame, ms = part["end_frame"], part["end_ms"]
    if (frame, ms) != (info["frames"], info["duration_ms"]):
        raise ValueError("终检未覆盖片尾")
    problems = []
    for row in read_records(dest / "review.csv", REVIEW, COVER, parts, problems):
        if row["visual"] != "未发现" or row["audio"] != "未发现" or not row["note"].strip():
            problems.append(f'{row["section"]} {row["start_ms"]}–{row["end_ms"]} ms，'
                            f'画面 {row["visual"]}，声音 {row["audio"]}，{row["note"] or "需补依据"}')
    exceptions = 0
    if clips:
        for row in read_records(dest / "placements.csv", PLACEMENT, CLIP, clips, problems):
            issue = check_position(row, ms)
            if issue:
                problems.append(f'{row["shot_id"]} {row["output_in_ms"]}–{row["output_out_ms"]} ms，{issue}')
            elif row["position"] == "已确认例外":
                exceptions += 1
    if problems:
        print("\n".join(problems))
        raise ValueError(f"终检未通过，尚有 {len(problems)} 个问题")
    print(f"原主持人复检记录完整，共 {len(parts)} 段，{frame} 帧。")
    if clips:
        print(f"素材位置记录 {len(clips)} 条，含已确认例外 {exceptions} 条。")
    else:
        print("未提供保留素材表，未核验插入位置。")
    print("仅校验记录和时码，人物、声音和语义以实际看听结果为准。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    for action in (prepare, check):
        sub = commands.add_parser(action.__name__)
        sub.set_defaults(action=action)
        sub.add_argument("video", type=Path)
        sub.add_argument("dest", type=Path)
        sub.add_argument("--inserts", type=Path, help="按成片实测的保留素材 CSV")
        if action == prepare:
            sub.add_argument("--seconds", type=int, default=30)
            sub.add_argument("--source", type=Path, help="同时校验原片时码上限")
    args = vars(parser.parse_args())
    try:
        args.pop("action")(**args)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
        sys.exit(f"检查中止，{exc}")

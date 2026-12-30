"""用边缘色差初筛素材，逐帧比对全画面并建立待清点表。不能识别人物或确认画面干净。"""
import argparse
from bisect import bisect_right
import csv
from pathlib import Path
import subprocess
import sys
import tempfile

import video_qc as qc


FIELDS = ["shot_id", "source_in_ms", "source_out_ms", "note"]
INVENTORY = FIELDS[:3] + ["layer", "decision", "note", "voice_id"]
FRAME_SIZE = 128 * 72 * 3


def references(path, pts, duration):
    selected = set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        if next(rows, None) != ["source_ms"]:
            raise ValueError("参考表应仅有 source_ms 一列")
        for n, row in enumerate(rows, 2):
            if len(row) != 1 or not row[0].strip().isdecimal() or int(row[0]) >= duration:
                raise ValueError(f"参考表第 {n} 行须为原片范围内的非负整数毫秒")
            # 所填时间落在两帧之间时，使用此刻仍在显示的画面。
            selected.add(bisect_right(pts, int(row[0])) - 1)
    if not selected:
        raise ValueError("请填写至少一处已核实的原主持人镜头")
    return sorted(selected)


def scan_scores(media, frames, change_threshold):
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError("请使用已安装 NumPy 的本地 Python 环境") from exc

    def features(data):
        rgb = np.frombuffer(data, dtype=np.uint8).reshape(-1, 72, 128, 3)
        # 避开中央人物和底部字幕。先转有符号整数，防止色差计算溢出。
        edges = np.concatenate((rgb[:, 3:49:3, 1:27:3], rgb[:, 3:49:3, 102:127:3]), axis=2)
        return edges.reshape(len(rgb), -1).astype(np.int16)

    read = [*qc.FFMPEG, "-i", media["path"], "-map", f'0:{media["video"]["index"]}']
    scale = "scale=128:72:flags=area,format=rgb24"
    raw = ["-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"]
    # 第一遍只取参考帧，第二遍按小批流式比较，避免暂存完整视频。
    selection = f"select='{qc.frame_filter(frames)}',{scale}"
    refs = qc.run(*read, "-vf", selection, "-frames:v", str(len(frames)), *raw)
    if len(refs) != len(frames) * FRAME_SIZE:
        raise ValueError("解码参考帧数量不符")
    refs = features(refs)
    scores, changes, previous = [], {}, None
    with subprocess.Popen([*read, "-vf", scale, *raw], stdout=subprocess.PIPE) as proc:
        try:
            while block := proc.stdout.read(64 * FRAME_SIZE):
                batch = features(block)
                best = np.full(len(batch), np.inf)
                for ref in refs:
                    np.minimum(best, np.abs(batch - ref).mean(axis=1), out=best)
                # 同批帧另做全画面比较。跨批保留最后一帧，防止漏掉批次交界的单帧图卡。
                rgb = np.frombuffer(block, dtype=np.uint8).reshape(-1, 72, 128, 3)
                before = previous if previous is not None else rgb[:1]
                delta = np.abs(np.diff(rgb.astype(np.int16), axis=0, prepend=before))
                tiles = delta.reshape(-1, 9, 8, 16, 8, 3).mean(axis=(2, 4, 5)).reshape(len(batch), -1)
                for i in np.flatnonzero(tiles.max(axis=1) > change_threshold):
                    tile = int(tiles[i].argmax())
                    y, x = divmod(tile, 16)
                    changes[len(scores) + int(i)] = (y+1, x+1, round(float(tiles[i, tile]), 3))
                previous = rgb[-1:].copy()
                scores.extend(best.tolist())
        except BaseException:
            proc.kill()
            raise
        if proc.wait():
            raise ValueError("原片解码失败，未生成候选表")
    return scores, changes


def scan(video, reference_csv, dest, threshold, change_threshold=64):
    if dest.exists() or dest.is_symlink():
        raise ValueError("输出目录已存在，请指定新目录")
    if not 0 <= threshold <= 255 or not 0 <= change_threshold <= 255:
        raise ValueError("阈值须在 0 到 255 之间")
    media = qc.probe(video.resolve(strict=True), "原片", [])
    if not media["video"]:
        raise ValueError("原片缺视频轨")
    pts = qc.timestamps(media)
    duration = media["duration_ms"]
    if duration <= pts[-1] or any(a >= b for a, b in zip(pts, pts[1:])):
        raise ValueError("帧时间戳无法用整数毫秒区分，请复核原片")
    selected = references(reference_csv, pts, duration)
    scores, changes = scan_scores(media, selected, change_threshold)
    if len(scores) != len(pts):
        raise ValueError("解码帧数与时间戳数量不一致")
    pts.append(duration)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "scan"
        stage.mkdir()
        def output(name):
            return (stage / name).open("x", encoding="utf-8-sig", newline="")

        with (output("windows.csv") as a, output("all_windows.csv") as b,
              output("inventory.csv") as c, output("review_changes.csv") as d):
            candidates, complete = csv.writer(a), csv.writer(b)
            inventory, review = csv.writer(c), csv.writer(d)
            candidates.writerow(FIELDS)
            complete.writerow(FIELDS + ["first_frame", "end_frame", "min_score", "max_score"])
            inventory.writerow(INVENTORY)
            review.writerow(FIELDS[:3] + ["frame_index", "block_row", "block_col", "delta", "note"])
            start = total = found = 0
            for end in range(1, len(scores) + 1):
                changed = scores[start] > threshold
                if end < len(scores) and (scores[end] > threshold) == changed:
                    continue
                total += 1
                note = "边缘差异较大，候选待逐帧核实" if changed else "边缘相似，仍需复查遗漏"
                row = [f"M{total:05d}", pts[start], pts[end], note]
                if changed:
                    candidates.writerow(row)
                    found += 1
                span = scores[start:end]
                complete.writerow(row + [start, end, round(min(span), 3), round(max(span), 3)])
                inventory.writerow(row[:3] + ["主画面", "待核实", "", ""])
                for frame in range(start, end):
                    if frame in changes:
                        review.writerow([row[0], pts[frame], pts[frame+1], frame, *changes[frame],
                                         "局部画面与前帧差异较大，回看相邻帧，核实图卡、小窗或转场"])
                start = end
        stage.rename(dest)
    print(f"按 {len(selected)} 张参考帧和阈值 {threshold:g} 扫描 {len(scores)} 帧，"
          f"共 {total} 个待清点区间，候选 {found} 个，局部变化 {len(changes)} 处。"
          "须复查全表，不判定画面是否含原主持人。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("reference_csv", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--threshold", type=float, default=15)
    parser.add_argument("--change-threshold", type=float, default=64, help="相邻帧最强分块的 RGB 平均绝对差阈值")
    try:
        scan(**vars(parser.parse_args()))
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        sys.exit(f"原片扫描中止，{exc}")

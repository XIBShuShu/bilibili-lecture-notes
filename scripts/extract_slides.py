#!/usr/bin/env python3
"""Sample frames from a local lecture video and merge near-duplicate slides.

Requires ffmpeg and Pillow. This script only reads a file already on disk;
it does not download video or talk to Bilibili.
"""

from __future__ import annotations

import argparse
import csv
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageOps, ImageStat


class SlideError(Exception):
    """User-facing error with a clear message."""


@dataclass
class SampledFrame:
    path: Path
    index: int
    time_sec: float


@dataclass
class SlideGroup:
    first: SampledFrame
    frames: list[SampledFrame] = field(default_factory=list)
    mad_from_prev: float | None = None
    selected: SampledFrame | None = None
    annotation_mad: float = 0.0

    @property
    def first_time(self) -> float:
        return self.first.time_sec


def format_hms(seconds: float) -> str:
    total_ms = int(round(float(seconds) * 1000))
    sign = "-" if total_ms < 0 else ""
    total_ms = abs(total_ms)
    s, ms = divmod(total_ms, 1000)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if ms:
        if h:
            return f"{sign}{h}:{m:02d}:{sec:02d}.{ms:03d}"
        return f"{sign}{m}:{sec:02d}.{ms:03d}"
    if h:
        return f"{sign}{h}:{m:02d}:{sec:02d}"
    return f"{sign}{m}:{sec:02d}"


def which_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise SlideError(
            "未找到 ffmpeg。请先安装 ffmpeg 并确保它在 PATH 中，"
            "然后再运行本脚本。"
        )
    return path


def probe_duration(ffmpeg: str, video: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        # ffmpeg is required; ffprobe is optional.
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        print(f"警告: 无法运行 ffprobe: {exc}", file=sys.stderr)
        return None
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text or text == "N/A":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def extract_frames(
    ffmpeg: str,
    video: Path,
    dest: Path,
    interval: float,
    quality: int,
) -> list[SampledFrame]:
    dest.mkdir(parents=True, exist_ok=True)
    # fps=1/interval: frame N (from 0) corresponds to N * interval seconds.
    fps = 1.0 / interval
    pattern = dest / "frame_%06d.jpg"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video),
        "-vf",
        f"fps={fps}",
        "-q:v",
        str(quality),
        "-start_number",
        "0",
        str(pattern),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"退出码 {proc.returncode}"
        raise SlideError(f"ffmpeg 抽帧失败: {detail}")
    frames: list[SampledFrame] = []
    for path in sorted(dest.glob("frame_*.jpg")):
        try:
            index = int(path.stem.split("_")[-1])
        except ValueError:
            continue
        frames.append(SampledFrame(path=path, index=index, time_sec=index * interval))
    if not frames:
        raise SlideError(
            "ffmpeg 没有输出任何帧。请确认输入文件包含视频流，且时间范围不为空。"
        )
    return frames


def _to_gray(image: Image.Image, width: int) -> Image.Image:
    gray = ImageOps.grayscale(image)
    if width > 0 and gray.width > width:
        height = max(1, round(gray.height * (width / gray.width)))
        gray = gray.resize((width, height), Image.Resampling.BILINEAR)
    return gray


def mean_abs_diff(a: Image.Image, b: Image.Image) -> float:
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    if a.mode != b.mode:
        b = b.convert(a.mode)
    diff = ImageChops.difference(a, b)
    stat = ImageStat.Stat(diff)
    # For grayscale this is a one-element list; average anyway.
    return float(sum(stat.mean) / len(stat.mean))


def load_cmp(path: Path, width: int) -> Image.Image:
    with Image.open(path) as im:
        return _to_gray(im.convert("RGB"), width)


def group_frames(
    frames: list[SampledFrame],
    threshold: float,
    compare_width: int,
    select_width: int,
    verbose: bool = False,
) -> list[SlideGroup]:
    if not frames:
        return []

    groups: list[SlideGroup] = []
    prev_cmp = load_cmp(frames[0].path, compare_width)
    current = SlideGroup(first=frames[0], frames=[frames[0]], mad_from_prev=None)
    groups.append(current)

    for frame in frames[1:]:
        cmp = load_cmp(frame.path, compare_width)
        mad = mean_abs_diff(prev_cmp, cmp)
        if verbose:
            print(
                f"  t={format_hms(frame.time_sec)}  MAD={mad:.2f}  "
                f"{'新页' if mad >= threshold else '合并'}",
                file=sys.stderr,
            )
        if mad >= threshold:
            current = SlideGroup(first=frame, frames=[frame], mad_from_prev=mad)
            groups.append(current)
            prev_cmp = cmp
        else:
            current.frames.append(frame)
            # Keep prev_cmp as the first frame of this printed slide so later
            # annotation still compares against the newly appeared page, not
            # against the last annotated frame (which would hide a cut).
    # Choose the most-changed / most-annotated frame in each group.
    for group in groups:
        if len(group.frames) == 1:
            group.selected = group.frames[0]
            group.annotation_mad = 0.0
            continue
        base = load_cmp(group.first.path, select_width)
        best = group.frames[0]
        best_mad = -1.0
        for frame in group.frames:
            mad = mean_abs_diff(base, load_cmp(frame.path, select_width))
            if mad > best_mad:
                best_mad = mad
                best = frame
        group.selected = best
        group.annotation_mad = max(0.0, best_mad)
    return groups


def write_outputs(
    groups: list[SlideGroup],
    out_dir: Path,
    video: Path,
    interval: float,
    threshold: float,
    image_ext: str,
) -> None:
    slides_dir = out_dir / "slides"
    if slides_dir.exists():
        shutil.rmtree(slides_dir)
    slides_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, object]] = []
    for i, group in enumerate(groups, start=1):
        selected = group.selected or group.first
        time_tag = f"{int(round(group.first_time)):06d}s"
        name = f"slide_{i:04d}_t{time_tag}{image_ext}"
        dest = slides_dir / name
        with Image.open(selected.path) as im:
            if image_ext.lower() in {".jpg", ".jpeg"}:
                im.convert("RGB").save(dest, quality=90, optimize=True)
            else:
                im.save(dest)
        rows.append(
            {
                "index": i,
                "first_time_sec": f"{group.first_time:.3f}",
                "first_time": format_hms(group.first_time),
                "selected_time_sec": f"{selected.time_sec:.3f}",
                "selected_time": format_hms(selected.time_sec),
                "n_frames": len(group.frames),
                "mad_from_prev": "" if group.mad_from_prev is None else f"{group.mad_from_prev:.2f}",
                "annotation_mad": f"{group.annotation_mad:.2f}",
                "file": f"slides/{name}",
            }
        )

    tsv_path = out_dir / "slides.tsv"
    fieldnames = [
        "index",
        "first_time_sec",
        "first_time",
        "selected_time_sec",
        "selected_time",
        "n_frames",
        "mad_from_prev",
        "annotation_mad",
        "file",
    ]
    with tsv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)

    md_path = out_dir / "slides.md"
    lines = [
        "# 课件抽帧",
        "",
        f"- 源文件: `{video}`",
        f"- 抽帧间隔: {interval} 秒",
        f"- 合并阈值 (MAD, 0–255): {threshold}",
        f"- 独特页数: {len(groups)}",
        "",
        "同一印刷页（含批注变化）会合并为一条；**首次出现**时间取该页第一帧，"
        "**选用图片**取组内相对首页变化最大的一帧（通常批注更完整）。",
        "",
        "| # | 首次出现 | 选用帧时刻 | 组内帧数 | 相对上页 MAD | 批注变化 MAD | 文件 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            "| {index} | {first_time} | {selected_time} | {n_frames} | {mad_from_prev} | {annotation_mad} | `{file}` |".format(
                **row
            )
        )
    lines.append("")
    for row in rows:
        lines.append(f"### {row['index']}. {row['first_time']}")
        lines.append("")
        lines.append(f"![slide {row['index']}]({row['file']})")
        lines.append("")
    md_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从本地课程视频按间隔抽帧，合并近似重复的课件页，并写出带时间戳的清单。",
        epilog=(
            "本脚本只处理本地文件，不会下载视频。建议对 PPT / 板书类讲座使用 1–2 秒间隔。"
        ),
    )
    parser.add_argument("video", type=Path, help="本地视频文件路径")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="输出目录（将写入 slides/、slides.tsv、slides.md）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="抽帧间隔，单位秒（默认 1；课件页变化较慢时可改为 2）",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=5.0,
        help="判定「新的一页」的灰度 MAD 阈值，范围约 0–255（默认 5.0）",
    )
    parser.add_argument(
        "--compare-width",
        type=int,
        default=320,
        help="切页比较时的缩放宽度（默认 320）",
    )
    parser.add_argument(
        "--select-width",
        type=int,
        default=640,
        help="在同一页内挑选批注最完整帧时的缩放宽度（默认 640）",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=2,
        help="ffmpeg JPEG 质量，1–31，数字越小越清晰（默认 2）",
    )
    parser.add_argument(
        "--format",
        choices=("jpg", "png"),
        default="jpg",
        help="输出图片格式（默认 jpg）",
    )
    parser.add_argument(
        "--keep-raw",
        action="store_true",
        help="在输出目录保留全部抽样帧（frames-raw/），默认抽完即删除",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每一帧的 MAD")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    video: Path = args.video.expanduser().resolve()
    out_dir: Path = args.output.expanduser().resolve()

    if args.interval <= 0:
        parser.error("--interval 必须为正数")
    if args.threshold < 0:
        parser.error("--threshold 不能为负数")
    if not (1 <= args.quality <= 31):
        parser.error("--quality 必须在 1–31 之间")
    if not video.is_file():
        print(f"错误: 找不到视频文件: {video}", file=sys.stderr)
        return 2

    try:
        ffmpeg = which_ffmpeg()
    except SlideError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    duration = probe_duration(ffmpeg, video)
    if duration is not None:
        print(f"源视频时长: {format_hms(duration)}（{duration:.3f} 秒）", flush=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "frames-raw" if args.keep_raw else Path(tempfile.mkdtemp(prefix="bili-slides-"))
    if args.keep_raw and raw_dir.exists():
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)

    try:
        print(f"正在按 {args.interval} 秒间隔抽帧…", flush=True)
        frames = extract_frames(ffmpeg, video, raw_dir, args.interval, args.quality)
        print(f"抽样帧: {len(frames)} 张（{format_hms(frames[0].time_sec)} – {format_hms(frames[-1].time_sec)}）", flush=True)
        print("正在合并近似重复页…", flush=True)
        groups = group_frames(
            frames,
            threshold=args.threshold,
            compare_width=args.compare_width,
            select_width=args.select_width,
            verbose=args.verbose,
        )
        write_outputs(
            groups,
            out_dir=out_dir,
            video=video,
            interval=args.interval,
            threshold=args.threshold,
            image_ext="." + args.format,
        )
    except SlideError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    finally:
        if not args.keep_raw:
            shutil.rmtree(raw_dir, ignore_errors=True)

    print(f"独特课件页: {len(groups)}", flush=True)
    print(f"清单: {out_dir / 'slides.tsv'}", flush=True)
    print(f"预览: {out_dir / 'slides.md'}", flush=True)
    print(f"图片: {out_dir / 'slides'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

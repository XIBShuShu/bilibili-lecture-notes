#!/usr/bin/env python3
"""Remux the audio stream from a local video/audio file without transcoding.

Requires ffmpeg. This is a thin helper around: ffmpeg -vn -c:a copy
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


class RemuxError(Exception):
    """User-facing error with a clear message."""


CODEC_TO_SUFFIX = {
    "aac": ".m4a",
    "mp3": ".mp3",
    "opus": ".opus",
    "vorbis": ".ogg",
    "flac": ".flac",
    "alac": ".m4a",
    "pcm_s16le": ".wav",
    "pcm_s24le": ".wav",
    "pcm_s32le": ".wav",
    "ac3": ".ac3",
    "eac3": ".eac3",
}


def which_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RemuxError("未找到 ffmpeg。请先安装 ffmpeg 并确保它在 PATH 中。")
    return path


def probe_audio(ffmpeg: str, src: Path) -> dict[str, object] | None:
    ffprobe = shutil.which("ffprobe") or ffmpeg
    # If only ffmpeg is present, skip detailed probe and let ffmpeg remux.
    if Path(ffprobe).name != "ffprobe":
        return None
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-select_streams",
            "a:0",
            str(src),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RemuxError(f"ffprobe 失败: {detail or f'退出码 {proc.returncode}'}")
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RemuxError(f"ffprobe 输出无法解析: {exc}") from exc
    streams = payload.get("streams") or []
    return streams[0] if streams else None


def default_output(src: Path, codec: str | None, explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    suffix = CODEC_TO_SUFFIX.get((codec or "").lower(), ".m4a")
    dest = src.with_name(f"{src.stem}-audio{suffix}")
    return dest


def remux(ffmpeg: str, src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-c:a",
        "copy",
        str(dest),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"退出码 {proc.returncode}"
        raise RemuxError(
            "ffmpeg 音轨分离失败（已使用 -c:a copy，不转码）。"
            f" 详情: {detail}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从本地视频或音视频文件中分离音轨（ffmpeg -c:a copy，不转码）。",
    )
    parser.add_argument("input", type=Path, help="本地视频或音频文件")
    parser.add_argument("-o", "--output", type=Path, help="输出路径（默认: <文件名>-audio.<按编码选择的后缀>）")
    parser.add_argument("-f", "--force", action="store_true", help="若输出文件已存在则覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    src = args.input.expanduser().resolve()
    if not src.is_file():
        print(f"错误: 找不到文件: {src}", file=sys.stderr)
        return 2
    try:
        ffmpeg = which_ffmpeg()
        stream = probe_audio(ffmpeg, src)
        if stream is None and shutil.which("ffprobe"):
            raise RemuxError("该文件没有音轨。")
        codec = None
        if stream:
            codec = str(stream.get("codec_name") or "")
            print(f"音轨编码: {codec}  采样率: {stream.get('sample_rate') or '?'}")
        dest = default_output(src, codec, args.output.expanduser().resolve() if args.output else None)
        if dest.resolve() == src:
            print("错误: 输出路径与输入文件相同，请使用 -o 指定其他文件名。", file=sys.stderr)
            return 2
        if dest.exists() and not args.force:
            print(f"错误: 输出文件已存在: {dest}（如需覆盖请加 --force）", file=sys.stderr)
            return 2
        remux(ffmpeg, src, dest)
    except RemuxError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    print(f"已写出: {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Synthetic, tag-bearing MP3 files for organiser/reconcile tests (no ffmpeg).

Writes a stream of valid MPEG-1 Layer III frame headers (128 kbps, 44.1 kHz)
padded with zeros. mutagen derives duration from the frame bitrate and the
byte length, so ``seconds`` maps to a real ``MP3(path).info.length``.
"""
from __future__ import annotations

from pathlib import Path

_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413  # 417 bytes = 1152 samples
_FRAMES_PER_SECOND = 44100 / 1152


def write_mp3(path: Path | str, *, seconds: float, title: str | None = None,
              artist: str | None = None, max_bytes: int | None = None) -> Path:
    from mutagen.id3 import ID3, TIT2, TPE1

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _FRAME * int(seconds * _FRAMES_PER_SECOND)
    if max_bytes is not None:
        data = data[:max_bytes]
    path.write_bytes(data)
    tags = ID3()
    if title is not None:
        tags.add(TIT2(encoding=3, text=title))
    if artist is not None:
        tags.add(TPE1(encoding=3, text=artist))
    tags.save(str(path))
    return path

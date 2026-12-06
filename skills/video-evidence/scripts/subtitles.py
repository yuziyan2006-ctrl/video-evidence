"""Read UTF-8 SRT / WebVTT cues without network or project dependencies."""
import html
import re
from pathlib import Path

from review_core import ReviewError

STAMP = r"(?:(\d{2,}):)?([0-5]\d):([0-5]\d)[,.](\d{3})"
LINE = re.compile(rf"^({STAMP})[ \t]+-->[ \t]+({STAMP})(?:[ \t].*)?$")


def seconds(value: str) -> float:
    hours, minutes, secs, ms = re.fullmatch(STAMP, value).groups()
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(secs)) + int(ms) / 1000


def parse_timed_text(path: Path) -> list[dict]:
    if path.suffix.lower() not in {".srt", ".vtt"} or not path.is_file():
        raise ReviewError("unsupported_subtitles", "provide an existing UTF-8 .srt or .vtt file")
    if path.stat().st_size > 16 * 1024**2:
        raise ReviewError("subtitles_too_large", "subtitle file limit is 16 MiB")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ReviewError("subtitle_encoding", "convert captions to UTF-8") from exc
    rows = []
    for block in re.split(r"\n[ \t]*\n", raw.strip()):
        lines = block.splitlines()
        if not lines or re.match(r"^(WEBVTT|NOTE|STYLE|REGION)(?:[ \t]|$)", lines[0]):
            continue
        for slot, line in enumerate(lines[:2]):
            match = LINE.fullmatch(line.strip())
            if not match:
                continue
            start, end = seconds(match[1]), seconds(match[6])
            if end <= start:
                raise ReviewError("invalid_subtitle_time", "each cue must end after it starts")
            text = " ".join(html.unescape(re.sub(r"<[^>]+>", "", " ".join(lines[slot + 1:]))).split())
            if text:
                rows.append({"start": start, "end": end, "text": text})
            break
    if not rows:
        raise ReviewError("empty_subtitles", "no usable timestamped cues found")
    return sorted(rows, key=lambda row: (row["start"], row["end"]))

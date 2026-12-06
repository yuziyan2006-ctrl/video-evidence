"""End-to-end smoke using generated media. No user video or external API."""
import html
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import av
import numpy as np

BASE = Path(__file__).resolve().parents[1]
CLI = BASE / "skills" / "video-evidence" / "scripts" / "video_review.py"
ROOT = Path(os.environ.get("VIDEO_EVIDENCE_TEST_ROOT", BASE / ".video-evidence" / "smoke")).resolve() / uuid.uuid4().hex[:10]


def invoke(*args, ok=True):
    env = {**os.environ, "VIDEO_EVIDENCE_STATE": str(ROOT / "state"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, str(CLI), *map(str, args)], env=env,
                            encoding="utf-8", capture_output=True, timeout=160)
    assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
    return result


def fixture(path):
    with av.open(str(path), "w") as media:
        stream = media.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = 320, 180, "yuv420p"
        for i in range(90):
            image = np.zeros((180, 320, 3), dtype=np.uint8)
            image[:, :, (i // 30) % 3] = 185
            x = 8 + 2 * i
            image[50:110, x:x + 75] = (245, 245, 245)
            frame = av.VideoFrame.from_ndarray(image, format="rgb24")
            for packet in stream.encode(frame):
                media.mux(packet)
        for packet in stream.encode():
            media.mux(packet)


def main():
    ROOT.mkdir(parents=True)
    demo = ROOT / "演示.mp4"
    fixture(demo)
    captions = ROOT / "demo.srt"
    probe = '<script>alert("evidence")</script>'
    captions.write_text(
        "1\n00:00:00,500 --> 00:00:02,000\n测试开始\n\n"
        "2\n00:00:04,400 --> 00:00:06,100\n镜头校准步骤 " + html.escape(probe) + "\n",
        encoding="utf-8-sig",
    )
    out = invoke("index", demo, "--subtitle", captions, "--scan-fps", "4")
    run = json.loads(out.stdout.splitlines()[0])
    path = Path(run["output"])
    cov = json.loads((path / "coverage_report.json").read_text(encoding="utf-8"))
    assert cov["duration"] >= 8.9 and cov["timeline_processing_complete"]
    assert cov["source_modalities"] == {"video": True, "audio": False}
    assert cov["evidence_counts"]["subtitle"] == 2 and cov["evidence_counts"]["storyboard"] >= 1
    assert not cov["all_audio_ranges_processed"] and not cov["viewed_count"]
    reader = (path / "evidence.html").read_text(encoding="utf-8")
    assert probe not in reader and html.escape(probe) in reader

    hits = json.loads(invoke("query", run["run_id"], "镜头校准步骤").stdout)
    assert "镜头校准步骤" in Path(hits["context"]).read_text(encoding="utf-8")
    search_rows = json.loads((path / "evidence.json").read_text(encoding="utf-8"))
    cue = next(e for e in search_rows if e["start"] == 4.4 and e["kind"] == "subtitle")
    assert cue["id"] in hits["evidence_ids"] and cue["provenance"]["not_new_inference"]
    claims = ROOT / "claims.json"
    claims.write_text(json.dumps([{"type": "observed", "evidence_ids": [cue["id"]], "time_range": [4.4, 6.1]}]))
    assert json.loads(invoke("answer-check", run["run_id"], claims).stdout)["valid"]
    claims.write_text(json.dumps([{"type": "observed", "evidence_ids": [], "time_range": [4.4, 6.1]}]))
    assert not json.loads(invoke("answer-check", run["run_id"], claims, ok=False).stdout)["valid"]
    detail = json.loads(invoke("inspect", run["run_id"], "--start", "4.4", "--end", "5.8", "--fps", "5").stdout)
    assert detail["frames"] and all(Path(f).exists() for f in detail["storyboards"])

    partial = invoke("index", demo, "--chunk-seconds", "4", "--stop-after-chunks", "1", ok=False)
    partial_id = json.loads(partial.stdout.splitlines()[0])["run_id"]
    invoke("index", "--resume", partial_id)
    resumed = json.loads(invoke("status", partial_id).stdout)
    assert resumed["last_coverage"]["timeline_processing_complete"]
    assert not resumed["last_coverage"]["all_audio_ranges_processed"]

    vtt = ROOT / "demo.vtt"
    vtt.write_text("WEBVTT\n\nNOTE not a cue\n\n00:00.500 --> 00:02.000 align:start\nCue text\n", encoding="utf-8")
    vtt_run = invoke("index", demo, "--transcript", vtt)
    vtt_path = Path(json.loads(vtt_run.stdout.splitlines()[0])["output"])
    vtt_cov = json.loads((vtt_path / "coverage_report.json").read_text(encoding="utf-8"))
    assert vtt_cov["evidence_counts"]["asr"] == 1 and not vtt_cov["all_audio_ranges_processed"]
    bad = invoke("index", "https://example.invalid/clip.mp4", ok=False)
    assert json.loads(bad.stderr)["code"] == "unsupported_source"
    model = os.environ.get("VIDEO_EVIDENCE_TEST_ASR_MODEL")
    if model:
        import wave
        audio = ROOT / "tone.wav"
        t = np.arange(32000) / 16000
        with wave.open(str(audio), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes((2000 * np.sin(2 * np.pi * 440 * t)).astype("<i2").tobytes())
        audio_run = invoke("index", audio, "--asr-model", model, "--language", "en")
        audio_path = Path(json.loads(audio_run.stdout.splitlines()[0])["output"])
        audio_cov = json.loads((audio_path / "coverage_report.json").read_text(encoding="utf-8"))
        assert audio_cov["all_audio_ranges_processed"] and not audio_cov["all_visual_ranges_scanned"]
        print("PASS: local CPU ASR inference on generated audio (not a transcription accuracy test)")
    print(f"PASS: video, SRT/VTT, evidence, query, inspect, answer-check, resume and URL rejection ({ROOT.name})")


if __name__ == "__main__":
    main()

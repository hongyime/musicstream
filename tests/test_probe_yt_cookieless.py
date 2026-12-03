"""F1: cookie-less YouTube extraction probe (read-only spike)."""
from __future__ import annotations

import json

from src.scripts import probe_yt_cookieless as probe


def _fake_extract(results):
    calls = []

    def extract(video_id, cookiefile):
        calls.append((video_id, cookiefile))
        outcome = results[(video_id, bool(cookiefile))]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return extract, calls


def test_report_counts_ok_and_bot_challenges_per_mode():
    bot = Exception("Sign in to confirm you're not a bot")
    extract, calls = _fake_extract({
        ("a", True): {"formats": [{"format_id": "251", "acodec": "opus", "vcodec": "none"}]},
        ("a", False): {"formats": [{"format_id": "251", "acodec": "opus", "vcodec": "none"}]},
        ("b", True): {"formats": [{"format_id": "140", "acodec": "mp4a", "vcodec": "none"}]},
        ("b", False): bot,
        ("c", True): bot,
        ("c", False): {"formats": [{"format_id": "251", "acodec": "opus", "vcodec": "none"}]},
    })
    report = probe.run_probe(["a", "b", "c"], "cookies.txt", extract=extract, gap_s=0)
    assert report["total"] == 3
    assert report["with_cookies_ok"] == 2 and report["without_cookies_ok"] == 2
    assert report["with_cookies_bot_challenges"] == 1
    assert report["without_cookies_bot_challenges"] == 1
    assert report["format_differences"] == 2  # b and c differ in outcome
    assert len(calls) == 6
    json.dumps(report)


def test_video_ids_from_log_dedupes_and_limits(tmp_path):
    log = tmp_path / "errors.log"
    log.write_text(
        "[DURATION_MISMATCH] x | y | tier=2 vid=AAAAAAAAAAA\n"
        "[DURATION_MISMATCH] x | y | tier=4 vid=BBBBBBBBBBB (pre-download)\n"
        "noise vid=AAAAAAAAAAA\n", encoding="utf-8")
    assert probe.video_ids_from_logs([str(log)], limit=5) == ["AAAAAAAAAAA", "BBBBBBBBBBB"]
    assert probe.video_ids_from_logs([str(log)], limit=1) == ["AAAAAAAAAAA"]


def test_main_exits_zero_and_prints_json(tmp_path, capsys, monkeypatch):
    ids = tmp_path / "ids.txt"
    ids.write_text("a\n", encoding="utf-8")
    monkeypatch.setattr(probe, "_extract", lambda vid, cookiefile: {"formats": []})
    assert probe.main(["--ids-file", str(ids), "--gap", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 1

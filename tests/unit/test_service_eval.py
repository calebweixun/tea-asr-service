from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks import dict_mine
from benchmarks.service_eval import (
    LiveSessionError,
    _append_history,
    _render_report_html,
    _render_report_md,
    build_dictionary_analysis,
    build_reference_items,
    check_live_session,
    discover_pairs,
    estimate_pair_seconds,
    normalize_steps,
    pair_sha256,
    run_services,
)
from tea_asr.config import ServiceConfig
from tea_asr.context import ContextDictionaryStore


def _write_wav(path: Path, duration_s: float = 6.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16_000)
        target.writeframes(b"\0\0" * int(16_000 * duration_s))


def _dictionary(path: Path, *, existing: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    replacements = (
        '\n[[replacements]]\nfrom = "毛文哥"\nto = "蒙恩哥"\n' if existing else ""
    )
    path.write_text('domain = "教會"\nhotwords = ["蒙恩哥"]\n' + replacements, encoding="utf-8")
    return path


def _example_files(root: Path, stem: str, examples: list[tuple[str, str]]) -> tuple[Path, dict]:
    cache = root / stem
    cache.mkdir(parents=True, exist_ok=True)
    items = []
    raw = {}
    dictionary = {}
    for index, (reference, hypothesis) in enumerate(examples, start=1):
        item_id = f"{stem}-{index:04d}"
        items.append(
            {
                "id": item_id,
                "set": stem,
                "start_s": float(index - 1),
                "end_s": float(index + 1),
                "reference": reference,
                "music": False,
                "unclear": False,
            }
        )
        raw[item_id] = hypothesis
        dictionary[item_id] = hypothesis
    answers = cache / "answers.json"
    raw_path = cache / "raw.json"
    dictionary_path = cache / "dictionary.json"
    answers.write_text(json.dumps({"set": stem, "items": items}, ensure_ascii=False), encoding="utf-8")
    raw_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    dictionary_path.write_text(json.dumps(dictionary, ensure_ascii=False), encoding="utf-8")
    return cache, {
        "complete": True,
        "input": {"stem": stem, "sha256": stem},
        "files": {
            "answers": answers.name,
            "raw": raw_path.name,
            "with_dictionary": dictionary_path.name,
        },
    }


class FakeBackend:
    def __init__(self) -> None:
        self.calls = 0
        self.closed = False
        self.responses = [
            "毛文哥今天也來了我們",
            "毛文哥今天也來了我們",
            "蒙恩哥今天也來了我們",
            "蒙恩哥今天也來了我們",
            "蒙恩哥今天也來了我們",
        ]

    def load(self) -> None:
        return None

    def transcribe(self, audio, **kwargs):
        text = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return SimpleNamespace(text=text, total_time_s=0.01)

    def close(self) -> None:
        self.closed = True


def test_pairing_and_hash_key_follow_audio_and_srt_bytes(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    audio = inbox / "20261005.m4a"
    subtitle = inbox / "20261005.srt"
    audio.write_bytes(b"audio-a")
    subtitle.write_text("caption-a", encoding="utf-8")
    (inbox / "orphan.mp3").write_bytes(b"unpaired")
    (inbox / "notes.txt").write_text("ignored extension", encoding="utf-8")

    pairs, unpaired = discover_pairs(inbox)

    assert [(pair.stem, pair.sha256) for pair in pairs] == [
        ("20261005", pair_sha256(audio, subtitle))
    ]
    assert set(unpaired) == {"orphan.mp3", "notes.txt"}
    before = pairs[0].sha256
    audio.write_bytes(b"audio-b")
    assert discover_pairs(inbox)[0][0].sha256 != before
    subtitle.write_text("caption-b", encoding="utf-8")
    assert discover_pairs(inbox)[0][0].sha256 != before


def test_srt_items_use_existing_chunker_and_widen_each_side(tmp_path: Path) -> None:
    subtitle = tmp_path / "one.srt"
    subtitle.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n蒙恩哥今天來了\n\n",
        encoding="utf-8",
    )

    answer = build_reference_items(subtitle, "20261005", 5.0)

    assert len(answer["items"]) == 1
    assert answer["items"][0]["start_s"] == 0.75
    assert answer["items"][0]["end_s"] == 2.25
    assert answer["items"][0]["reference"] == "蒙恩哥今天來了"
    assert estimate_pair_seconds(subtitle, 5.0, 1.0) == 10.0
    assert estimate_pair_seconds(subtitle, 5.0, 1.0, {"convert"}) == 0.0


def test_active_live_session_blocks_model_loading_unless_overridden(tmp_path: Path) -> None:
    settings = ServiceConfig(port=8327)
    paths = SimpleNamespace(token_file=tmp_path / "token")
    status_fetcher = lambda url, token, timeout: {"active_sessions": 1}

    with pytest.raises(LiveSessionError, match="活動 session"):
        check_live_session(settings, paths, status_fetcher=status_fetcher, progress=lambda _: None)

    status = check_live_session(
        settings,
        paths,
        allow_while_live=True,
        status_fetcher=status_fetcher,
        progress=lambda _: None,
    )
    assert status == {"active_sessions": 1}


def test_fake_backend_pipeline_caches_appends_history_and_force_reruns(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    audio = inbox / "20261005.wav"
    subtitle = inbox / "20261005.srt"
    _write_wav(audio)
    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:05,500\n蒙恩哥今天也來了我們\n\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    dictionary_path = _dictionary(tmp_path / "live" / "church.toml")
    paths = SimpleNamespace(token_file=tmp_path / "missing-token")
    backends: list[FakeBackend] = []

    def factory(_model_path: Path) -> FakeBackend:
        backend = FakeBackend()
        backends.append(backend)
        return backend

    kwargs = {
        "paths": paths,
        "settings": ServiceConfig(carry_context_s=0.0),
        "dictionary_path": dictionary_path,
        "backend_factory": factory,
        "model_path_resolver": lambda _spec: tmp_path / "fake-model",
        "status_fetcher": lambda _url, _token, _timeout: None,
        "progress": lambda _line: None,
    }
    first = run_services(inbox, work, **kwargs)
    assert len(first) == 1 and first[0]["complete"] is True
    assert len(backends) == 1 and backends[0].calls == 5 and backends[0].closed
    assert "benchmarks/dict_mine.py" in first[0]["settings"]["sources_sha256"]
    assert (work / "report.md").is_file()
    assert (work / "report.html").is_file()
    assert "R0:3⇢H0:3" in (work / "report.md").read_text(encoding="utf-8")
    assert first[0]["alignment"]["pooled_cer_by_delta"].keys() == {"-0.25", "0.0", "0.25"}
    assert len((work / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    assert first[0]["scores"]["raw"]["cer"] > first[0]["scores"]["with_dictionary"]["cer"]
    assert not (work / "proposed-church.toml").exists()

    run_services(inbox, work, propose_dictionary=True, **kwargs)
    assert (work / "proposed-church.toml").is_file()
    proposal = ContextDictionaryStore(work).snapshot("proposed-church")
    assert proposal.dictionary.name == "proposed-church"

    run_services(inbox, work, **kwargs)
    assert len(backends) == 1
    assert len((work / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 1

    result_cache = next((work / "cache").glob("*/result.json"))
    alignment_cache = result_cache.parent / "alignment.json"
    alignment_cache.unlink()
    aligned = run_services(inbox, work, steps=["align"], **kwargs)
    assert len(backends) == 2
    assert aligned[0]["alignment"] is not None

    result_cache.parent.joinpath("hypotheses-raw.json").unlink()
    partial = run_services(inbox, work, steps=["decode"], **kwargs)
    assert partial == []
    assert not result_cache.exists()
    assert (result_cache.parent / "alignment.json").is_file()
    assert len(backends) == 3
    recovered = run_services(inbox, work, **kwargs)
    assert len(recovered) == 1
    assert len(backends) == 3

    run_services(inbox, work, force="20261005", **kwargs)
    assert len(backends) == 4
    assert backends[3].calls == 5 and backends[3].closed
    assert len((work / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 1

    subtitle.write_text(
        "1\n00:00:00,000 --> 00:00:05,500\n蒙恩哥今天也來了我們大家\n\n",
        encoding="utf-8",
    )
    updated = run_services(inbox, work, **kwargs)
    assert len(updated) == 1
    assert len(backends) == 5
    assert len((work / "history.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_history_is_append_only_for_new_pair_hashes(tmp_path: Path) -> None:
    result = {
        "complete": True,
        "input": {"stem": "20261005", "sha256": "pair-hash", "date": "2026-10-05"},
        "settings": {"asr_model": "tea-1.1-mlx-4bit", "carry_context_s": 0.0},
        "model_revision": "revision",
        "audio_seconds": 12.0,
        "scores": {
            "raw": {"cer": 0.2, "folded_cer": 0.1},
            "with_dictionary": {"cer": 0.15, "folded_cer": 0.1},
        },
        "timings": {"raw": {"a": {"decode_s": 1.0, "audio_s": 2.0}}},
        "completed_at_utc": "2026-10-05T12:00:00+00:00",
    }
    path = tmp_path / "history.jsonl"

    first = _append_history(path, [result])
    second = _append_history(path, [result])

    assert len(first) == 1
    assert len(second) == 1
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_title_mishearing_candidate_is_proposed_but_harmful_rule_is_rejected(tmp_path: Path) -> None:
    safe_entry = _example_files(
        tmp_path,
        "safe",
        [("蒙恩哥來了", "毛文哥來了")],
    )
    dictionary = SimpleNamespace(replacements=(), hotwords=())
    safe = build_dictionary_analysis([safe_entry], tmp_path / "safe-work", dictionary)
    assert [(candidate.from_, candidate.to) for candidate in safe["name_candidates"]] == [
        ("毛文哥", "蒙恩哥")
    ]

    harmful_entry = _example_files(
        tmp_path,
        "harmful",
        [
            ("蒙恩哥來了", "毛文哥來了"),
            ("毛文哥也來了", "毛文哥也來了"),
        ],
    )
    harmful = build_dictionary_analysis([harmful_entry], tmp_path / "harmful-work", dictionary)
    assert not any(
        candidate.from_ == "毛文哥" and candidate.to == "蒙恩哥"
        for candidate in harmful["name_candidates"]
    )


def test_candidates_exclude_live_rules_and_number_formatting(tmp_path: Path) -> None:
    repeated_names = [
        _example_files(tmp_path, f"name-{index}", [("蒙恩哥來了", "毛文哥來了")])
        for index in range(3)
    ]
    live = SimpleNamespace(
        replacements=(SimpleNamespace(source="毛文哥", target="蒙恩哥"),),
        hotwords=("蒙恩哥",),
    )
    existing = build_dictionary_analysis(repeated_names, tmp_path / "name-work", live)
    assert all(
        not (candidate.from_ == "毛文哥" and candidate.to == "蒙恩哥")
        for candidate in existing["candidates"]
    )

    number_entries = [
        _example_files(tmp_path, f"number-{index}", [("二零二五年開始", "2025年開始")])
        for index in range(3)
    ]
    no_rules = SimpleNamespace(replacements=(), hotwords=())
    numbers = build_dictionary_analysis(number_entries, tmp_path / "number-work", no_rules)
    assert all(
        not dict_mine.is_number_rule(candidate.from_, candidate.to)
        for candidate in numbers["candidates"]
    )
    assert "Number formatting (style)" in numbers["review"]


def test_known_dictionary_terms_absent_from_reference_are_listed_with_zero_count(tmp_path: Path) -> None:
    entry = _example_files(tmp_path, "service", [("蒙恩哥今天來了", "蒙恩哥今天來了")])
    dictionary = SimpleNamespace(
        replacements=(SimpleNamespace(source="舊寫法", target="保羅弟兄"),),
        hotwords=("馬可執事",),
    )

    analysis = build_dictionary_analysis([entry], tmp_path / "work", dictionary)

    absent_rows = [
        row for row in analysis["mishearings"]
        if row["term"] in {"保羅弟兄", "馬可執事"}
    ]
    assert {(row["term"], row["variant"], row["count"], row["heard"]) for row in absent_rows} == {
        (term, variant, 0, "（參考稿未出現）")
        for term in ("保羅弟兄", "馬可執事")
        for variant in ("raw", "with_dictionary")
    }


def test_html_report_is_standalone_and_escapes_transcript_text() -> None:
    report = _render_report_html("# 報告\n\n## 結果\n\n| 詞條 | 次數 |\n| --- | ---: |\n| <蒙恩哥>\\|蒙恩 | 1 |\n")

    assert '<html lang="zh-Hant-TW">' in report
    assert "<style>" in report
    assert "&lt;蒙恩哥&gt;" in report
    assert "&lt;蒙恩哥&gt;|蒙恩" in report
    assert "<script src=" not in report
    assert "<link rel=" not in report


def test_report_flags_mixed_evaluation_settings() -> None:
    result = {
        "input": {"stem": "service", "date": None},
        "settings": {"asr_model": "tea-1.1-mlx-4bit", "dictionary_sha256": "old"},
        "scores": {
            "raw": {"cer": 0.2, "folded_cer": 0.2},
            "with_dictionary": {"cer": 0.15, "folded_cer": 0.15},
        },
    }
    other = {
        **result,
        "input": {"stem": "other-service", "date": None},
        "settings": {**result["settings"], "dictionary_sha256": "new"},
    }

    report = _render_report_md(
        [(Path("old"), result), (Path("new"), other)],
        None,
        {"candidates": [], "mishearings": [], "name_candidates": []},
        [],
    )

    assert "合併 CER 含不同模型／字典／程式或執行環境設定" in report


def test_steps_and_dry_run_do_not_write_work_files(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    audio = inbox / "20261005.wav"
    _write_wav(audio)
    (inbox / "20261005.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n蒙恩哥今天來了\n\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    messages: list[str] = []

    assert normalize_steps(["decode,score"]) >= {"convert", "prepare", "decode", "score"}
    assert run_services(
        inbox,
        work,
        paths=SimpleNamespace(
            token_file=tmp_path / "token",
            dictionaries_dir=tmp_path / "dictionaries",
        ),
        settings=ServiceConfig(),
        dry_run=True,
        progress=messages.append,
    ) == []
    assert not work.exists()
    assert any("dry-run：會執行" in message for message in messages)

"""Incremental, private-workspace evaluation for SRT/audio service recordings."""

from __future__ import annotations

import hashlib
import html
import json
import platform
import re
import shutil
import statistics
import subprocess
import sys
import urllib.error
import urllib.request
import wave
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from benchmarks import cer_eval, church_eval_align, dict_mine, gold_offline_eval, srt_gold
from tea_asr.backend import TeaMlxBackend
from tea_asr.config import AppPaths, ServiceConfig
from tea_asr.context import ContextDictionaryStore
from tea_asr.model_manager import locate_prepared_model
from tea_asr.model_spec import asr_model_spec

SUPPORTED_AUDIO = {".m4a", ".mp3", ".wav", ".mp4", ".mov"}
DEFAULT_APP_SUPPORT = Path.home() / "Library" / "Application Support" / "TEA ASR"
DEFAULT_INBOX = DEFAULT_APP_SUPPORT / "eval" / "inbox"
DEFAULT_WORK = DEFAULT_APP_SUPPORT / "eval" / "work"
WIDEN_SECONDS = 0.25
ALIGNMENT_DELTAS = (-0.25, 0.0, 0.25)
ALIGNMENT_COUNT = 30
ALIGNMENT_MIN_SECONDS = 4.0
KNOWN_STEPS = {
    "convert",
    "prepare",
    "align",
    "decode",
    "score",
    "mine",
    "names",
    "history",
    "report",
    "propose",
}
ALL_STEPS = KNOWN_STEPS - {"propose"}
TITLE_SUFFIXES = ("牧師", "牧者", "執事", "弟兄", "姊妹", "姐妹", "姊", "姐", "哥")
TITLE_PATTERN = re.compile(
    r"([\u3400-\u9fff]{2}(?:牧師|牧者|執事|弟兄|姊妹|姐妹|姊|姐|哥))"
)


class ServiceEvalError(RuntimeError):
    """An expected, user-actionable evaluation error."""


class LiveSessionError(ServiceEvalError):
    """The configured service has an active stream or cannot be inspected."""


@dataclass(frozen=True)
class ServicePair:
    stem: str
    audio: Path
    subtitle: Path
    sha256: str


def _json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _file_hash(path: Path) -> bytes:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.digest()


def pair_sha256(audio: Path, subtitle: Path) -> str:
    """Hash both input byte streams in a role-tagged, unambiguous order."""
    import hashlib

    digest = hashlib.sha256()
    digest.update(b"TEA-ASR service pair v1\0audio\0")
    digest.update(_file_hash(audio))
    digest.update(b"\0subtitle\0")
    digest.update(_file_hash(subtitle))
    return digest.hexdigest()


def discover_pairs(inbox: Path) -> tuple[list[ServicePair], list[str]]:
    """Pair one supported audio file with the same-stem SRT; report all leftovers."""
    audio_by_stem: dict[str, list[Path]] = {}
    srt_by_stem: dict[str, list[Path]] = {}
    leftovers: list[str] = []
    if not inbox.exists():
        return [], []
    for path in sorted(inbox.iterdir(), key=lambda item: item.name.casefold()):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix in SUPPORTED_AUDIO:
            audio_by_stem.setdefault(path.stem, []).append(path)
        elif suffix == ".srt":
            srt_by_stem.setdefault(path.stem, []).append(path)
        else:
            leftovers.append(path.name)

    pairs: list[ServicePair] = []
    for stem in sorted(set(audio_by_stem) | set(srt_by_stem), key=str.casefold):
        audios = audio_by_stem.get(stem, [])
        subtitles = srt_by_stem.get(stem, [])
        if len(audios) == 1 and len(subtitles) == 1:
            audio, subtitle = audios[0], subtitles[0]
            pairs.append(ServicePair(stem, audio, subtitle, pair_sha256(audio, subtitle)))
            continue
        leftovers.extend(path.name for path in audios + subtitles)
    return pairs, sorted(set(leftovers), key=str.casefold)


def normalize_steps(values: list[str] | tuple[str, ...] | None) -> set[str]:
    if not values:
        return ALL_STEPS.copy()
    requested = {part.strip().lower() for value in values for part in value.split(",") if part.strip()}
    if requested == {"all"}:
        return ALL_STEPS.copy()
    unknown = requested - KNOWN_STEPS
    if unknown:
        raise ServiceEvalError(f"不認得的 --steps：{', '.join(sorted(unknown))}")
    steps = requested
    if "prepare" in steps or "align" in steps or "decode" in steps:
        steps.update({"convert", "prepare"})
    if "align" in steps or "decode" in steps:
        steps.add("decode")
    if "score" in steps:
        steps.update({"convert", "prepare", "decode"})
    if "mine" in steps or "names" in steps or "history" in steps or "report" in steps or "propose" in steps:
        steps.update({"score", "convert", "prepare", "decode"})
    return steps


def _cache_dir(work: Path, pair: ServicePair) -> Path:
    return work / "cache" / pair.sha256


def _read_wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as source:
        if source.getframerate() != gold_offline_eval.SAMPLE_RATE or source.getnchannels() != 1:
            raise ServiceEvalError("轉出的 WAV 不是 16 kHz mono")
        if source.getsampwidth() != 2:
            raise ServiceEvalError("轉出的 WAV 不是 PCM16")
        return source.getnframes() / source.getframerate()


def _copy_or_convert(source: Path, destination: Path) -> None:
    """Reuse an already compliant WAV; otherwise use the established ffmpeg path."""
    if source.suffix.lower() == ".wav":
        try:
            with wave.open(str(source), "rb") as wav_file:
                compliant = (
                    wav_file.getframerate() == gold_offline_eval.SAMPLE_RATE
                    and wav_file.getnchannels() == 1
                    and wav_file.getsampwidth() == 2
                    and wav_file.getcomptype() == "NONE"
                )
            if compliant:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                return
        except (wave.Error, OSError):
            pass
    srt_gold.convert_to_wav(source, destination)


def build_reference_items(subtitle: Path, stem: str, audio_duration_s: float) -> dict[str, Any]:
    """Use srt_gold chunking and its midpoint-safe padding for each caption span."""
    cues = srt_gold.load_srt(subtitle)
    if not cues:
        raise ServiceEvalError(f"SRT 沒有可評估字幕：{subtitle.name}")
    return srt_gold.build_answers(
        cues,
        stem,
        pad_s=WIDEN_SECONDS,
        audio_duration_s=audio_duration_s,
    )


def fetch_status(url: str, token: str | None, timeout_s: float = 2.0) -> dict[str, Any] | None:
    """Return status, or None only when no server is listening at the target port."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            value = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise LiveSessionError(
            f"服務回 HTTP {exc.code}，無法確認 active_sessions；請檢查 token 或使用 --allow-while-live"
        ) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, OSError) and getattr(reason, "errno", None) in {61, 111, 10061}:
            return None
        raise LiveSessionError(f"無法確認服務狀態：{reason}") from exc
    except (TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LiveSessionError(f"無法確認服務狀態：{exc}") from exc
    if not isinstance(value, dict):
        raise LiveSessionError("/v1/status 沒有回傳 JSON 物件，無法確認 active_sessions")
    return value


def _status_url(host: str, port: int) -> str:
    if host in {"0.0.0.0", "::", ""}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}/v1/status"


def check_live_session(
    settings: ServiceConfig,
    paths: AppPaths,
    *,
    allow_while_live: bool = False,
    status_fetcher: Callable[[str, str | None, float], dict[str, Any] | None] = fetch_status,
    progress: Callable[[str], None] = print,
) -> dict[str, Any] | None:
    """Refuse GPU work while the configured TEA ASR server has active sessions."""
    token: str | None = None
    try:
        token = paths.token_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        pass
    except OSError as exc:
        if not allow_while_live:
            raise LiveSessionError(f"無法讀取服務 token，不能確認 GPU 是否正忙：{exc}") from exc
    try:
        status = status_fetcher(_status_url(settings.host, settings.port), token, 2.0)
    except LiveSessionError as exc:
        if not allow_while_live:
            raise
        progress(f"無法確認服務是否閒置（{exc}）；依 --allow-while-live 繼續，GPU 可能競爭。")
        return None
    if status is None:
        progress(f"port {settings.port} 沒有回應中的服務；可載入離線模型。")
        return None
    active = status.get("active_sessions")
    if isinstance(active, bool) or not isinstance(active, int) or active < 0:
        if allow_while_live:
            progress("無法解析 active_sessions；依 --allow-while-live 繼續，GPU 可能競爭。")
            return status
        raise LiveSessionError(
            "服務 /v1/status 缺少有效的 active_sessions；確認狀態前不載入第二份模型。"
        )
    if active:
        message = f"服務 port {settings.port} 有 {active} 個活動 session。"
        if not allow_while_live:
            raise LiveSessionError(message + "先停止串流再評估，或明確加 --allow-while-live。")
        progress(message + "依 --allow-while-live 繼續；GPU 記憶體與推論時間可能競爭。")
    else:
        progress(f"服務 port {settings.port} 的 active_sessions=0。")
    return status


class _SharedBackend:
    """Adapt gold_offline_eval's factory interface while loading one model once."""

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self.loaded = False

    def load(self) -> None:
        if not self.loaded:
            self.backend.load()
            self.loaded = True

    def transcribe(self, *args: Any, **kwargs: Any) -> Any:
        return self.backend.transcribe(*args, **kwargs)

    def close(self) -> None:
        # The owner closes after raw, dictionary, and alignment passes complete.
        return None


def _offline_args(
    *,
    answers: Path,
    wav: Path,
    model_path: Path,
    dictionary: Path | None,
    prompt: bool,
    settings: ServiceConfig,
) -> SimpleNamespace:
    return SimpleNamespace(
        answers=answers,
        wav=wav,
        model_path=model_path,
        output=None,
        timings=None,
        mode="carry",
        pad_s=0.0,
        carry_s=settings.carry_context_s,
        carry_max_gap_s=settings.carry_context_max_gap_s,
        dictionary=dictionary,
        prompt=prompt,
    )


def run_offline_evaluation(
    answers: Path,
    wav: Path,
    model_path: Path,
    dictionary: Path,
    settings: ServiceConfig,
    *,
    backend_factory: Callable[[Path], Any] | None = None,
    check_alignment: bool = True,
) -> dict[str, Any]:
    """Decode both variants via gold_offline_eval and optionally run the alignment check."""
    factory = backend_factory or TeaMlxBackend
    backend = factory(model_path)
    shared = _SharedBackend(backend)
    try:
        raw, raw_timings = gold_offline_eval.run_evaluation(
            _offline_args(
                answers=answers,
                wav=wav,
                model_path=model_path,
                dictionary=None,
                prompt=False,
                settings=settings,
            ),
            backend_factory=lambda _path: shared,
        )
        with_dictionary, dictionary_timings = gold_offline_eval.run_evaluation(
            _offline_args(
                answers=answers,
                wav=wav,
                model_path=model_path,
                dictionary=dictionary,
                prompt=settings.context_prompt_enabled,
                settings=settings,
            ),
            backend_factory=lambda _path: shared,
        )
        alignment = None
        if check_alignment:
            samples = gold_offline_eval.read_wav(wav)
            items = gold_offline_eval.load_items(answers)
            alignment = church_eval_align.evaluate_alignment(
                samples,
                items,
                shared,
                count=ALIGNMENT_COUNT,
                min_s=ALIGNMENT_MIN_SECONDS,
                deltas=ALIGNMENT_DELTAS,
            )
    finally:
        backend.close()
    return {
        "raw": raw,
        "with_dictionary": with_dictionary,
        "timings": {"raw": raw_timings, "with_dictionary": dictionary_timings},
        "alignment": alignment,
    }


def run_alignment_only(
    answers: Path,
    wav: Path,
    model_path: Path,
    *,
    backend_factory: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Run only the offset check when decoding outputs are already cached."""
    factory = backend_factory or TeaMlxBackend
    backend = factory(model_path)
    shared = _SharedBackend(backend)
    try:
        shared.load()
        return church_eval_align.evaluate_alignment(
            gold_offline_eval.read_wav(wav),
            gold_offline_eval.load_items(answers),
            shared,
            count=ALIGNMENT_COUNT,
            min_s=ALIGNMENT_MIN_SECONDS,
            deltas=ALIGNMENT_DELTAS,
        )
    finally:
        backend.close()


def score_hypothesis(reference: dict[str, Any], hypothesis_path: Path) -> dict[str, Any]:
    report = cer_eval.evaluate(
        reference,
        [hypothesis_path],
        fold_pronouns=True,
        bootstrap_iterations=0,
        seed=1729,
    )
    source = report["sources"][0]
    return {
        "cer": source["overall"].get("cer"),
        "folded_cer": source["pronoun_folded"]["overall"].get("cer"),
        "substitutions": source["overall"].get("substitutions"),
        "deletions": source["overall"].get("deletions"),
        "insertions": source["overall"].get("insertions"),
        "reference_chars": source["overall"].get("reference_chars"),
        "items": source["overall"].get("items"),
    }


def _duration_from_input(audio: Path) -> float | None:
    if audio.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio), "rb") as source:
                return source.getnframes() / source.getframerate()
        except (wave.Error, OSError, ZeroDivisionError):
            return None
    try:
        return srt_gold.probe_duration_s(audio)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _estimate_rtf(history: list[dict[str, Any]], model: str) -> tuple[float, int]:
    values = [
        float(item["rtf"])
        for item in history
        if item.get("model") == model and isinstance(item.get("rtf"), (int, float))
    ]
    return (statistics.median(values), len(values)) if values else (1.0, 0)


def estimate_pair_seconds(
    subtitle: Path,
    duration_s: float | None,
    rtf: float,
    steps: set[str] | None = None,
) -> float:
    cues = srt_gold.load_srt(subtitle)
    if not cues:
        return 0.0
    answers = srt_gold.build_answers(
        cues,
        subtitle.stem,
        pad_s=WIDEN_SECONDS,
        audio_duration_s=duration_s,
    )
    items = answers["items"]
    caption_audio_s = sum(item["end_s"] - item["start_s"] for item in items)
    # Estimate from total service audio minutes × observed RTF. If duration
    # probing failed, fall back to captioned span duration.
    decoded_audio_s = duration_s if duration_s is not None else caption_audio_s
    alignment_items = church_eval_align.pick_items(
        items, ALIGNMENT_COUNT, ALIGNMENT_MIN_SECONDS
    )
    alignment_audio_s = sum(item["end_s"] - item["start_s"] for item in alignment_items)
    selected = ALL_STEPS if steps is None else steps
    decode_audio_s = decoded_audio_s * 2 if "decode" in selected else 0.0
    alignment_cost_s = (
        alignment_audio_s * len(ALIGNMENT_DELTAS) if "align" in selected else 0.0
    )
    return (decode_audio_s + alignment_cost_s) * rtf


def _history_load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    history: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ServiceEvalError(f"history.jsonl 第 {line_number} 行格式錯誤") from exc
        if not isinstance(value, dict):
            raise ServiceEvalError(f"history.jsonl 第 {line_number} 行不是 JSON 物件")
        history.append(value)
    return history


def _history_entry(result: dict[str, Any]) -> dict[str, Any]:
    timings = result.get("timings", {})
    total_decode = total_audio = 0.0
    for variant in ("raw", "with_dictionary"):
        for timing in timings.get(variant, {}).values():
            total_decode += float(timing.get("decode_s", 0.0))
            total_audio += float(timing.get("audio_s", 0.0))
    settings = result.get("settings", {})
    entry = {
        "date": result["input"].get("date"),
        "service": result["input"]["stem"],
        "pair_sha256": result["input"]["sha256"],
        "recorded_at_utc": result.get("completed_at_utc"),
        "model": settings.get("asr_model"),
        "model_revision": result.get("model_revision"),
        "carry_context_s": settings.get("carry_context_s"),
        "dictionary": settings.get("dictionary_name"),
        "dictionary_sha256": settings.get("dictionary_sha256"),
        "raw_cer": result["scores"]["raw"].get("cer"),
        "raw_folded_cer": result["scores"]["raw"].get("folded_cer"),
        "dictionary_cer": result["scores"]["with_dictionary"].get("cer"),
        "dictionary_folded_cer": result["scores"]["with_dictionary"].get("folded_cer"),
        "audio_seconds": result["audio_seconds"],
        "rtf": round(total_decode / total_audio, 6) if total_audio else None,
    }
    entry["history_key"] = hashlib.sha256(
        json.dumps(
            {
                "pair_sha256": entry["pair_sha256"],
                "settings": settings,
                "model_revision": entry["model_revision"],
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    entry["source_revision"] = settings.get("git_revision")
    entry["uv_lock_sha256"] = settings.get("uv_lock_sha256")
    return entry


def _append_history(path: Path, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    history = _history_load(path)
    existing = {
        item.get("history_key") or item.get("pair_sha256")
        for item in history
    }
    appended: list[dict[str, Any]] = []
    for result in results:
        if not result.get("complete"):
            continue
        entry = _history_entry(result)
        if entry["history_key"] in existing or entry["pair_sha256"] in existing:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        existing.add(entry["history_key"])
        appended.append(entry)
    return history + appended


def _result_files(cache_dir: Path) -> dict[str, Path]:
    return {
        "wav": cache_dir / "audio-16k-mono.wav",
        "answers": cache_dir / "answers.json",
        "raw": cache_dir / "hypotheses-raw.json",
        "with_dictionary": cache_dir / "hypotheses-dictionary.json",
        "timings": cache_dir / "timings.json",
        "alignment": cache_dir / "alignment.json",
        "result": cache_dir / "result.json",
        "state": cache_dir / "state.json",
    }


def _load_state(paths: dict[str, Path], pair: ServicePair, force: bool) -> dict[str, Any]:
    if force:
        return {"sha256": pair.sha256, "wav_ready": False, "answers_ready": False}
    if not paths["state"].exists():
        return {"sha256": pair.sha256, "wav_ready": False, "answers_ready": False}
    try:
        state = json.loads(paths["state"].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"sha256": pair.sha256, "wav_ready": False, "answers_ready": False}
    if state.get("sha256") != pair.sha256:
        return {"sha256": pair.sha256, "wav_ready": False, "answers_ready": False}
    return state


def _cached_request_satisfied(
    result: dict[str, Any], files: dict[str, Path], steps: set[str]
) -> bool:
    if "convert" in steps and not files["wav"].is_file():
        return False
    if "prepare" in steps and not files["answers"].is_file():
        return False
    if "decode" in steps and not all(files[key].is_file() for key in ("raw", "with_dictionary")):
        return False
    if "align" in steps and not files["alignment"].is_file():
        return False
    if "score" in steps:
        scores = result.get("scores", {})
        if not result.get("complete") or not all(key in scores for key in ("raw", "with_dictionary")):
            return False
    return True


def _reference_manifest(settings: dict[str, Any]) -> dict[str, Any]:
    sources = settings.get("sources_sha256", {})
    return {
        "service_eval_sha256": settings.get("service_eval_sha256"),
        "srt_gold_sha256": sources.get("benchmarks/srt_gold.py"),
    }


def _source_manifest() -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[1]
    try:
        revision = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        revision = None
    source_paths = (
        "benchmarks/service_eval.py",
        "benchmarks/church_eval_align.py",
        "benchmarks/srt_gold.py",
        "benchmarks/gold_offline_eval.py",
        "benchmarks/cer_eval.py",
        "benchmarks/dict_mine.py",
        "src/tea_asr/asr.py",
        "src/tea_asr/backend.py",
        "src/tea_asr/config.py",
        "src/tea_asr/context.py",
        "src/tea_asr/model_manager.py",
        "src/tea_asr/model_spec.py",
    )
    sources = {
        relative: _file_hash(repo_root / relative).hex()
        for relative in source_paths
        if (repo_root / relative).is_file()
    }
    lock_path = repo_root / "uv.lock"
    return {
        "git_revision": revision,
        "sources_sha256": sources,
        "service_eval_sha256": sources.get("benchmarks/service_eval.py"),
        "alignment_sha256": sources.get("benchmarks/church_eval_align.py"),
        "uv_lock_sha256": _file_hash(lock_path).hex() if lock_path.is_file() else None,
        "python_version": sys.version.split()[0],
        "platform_system": platform.system(),
        "platform_release": platform.release(),
        "machine": platform.machine(),
        "ffmpeg_version": _command_version("ffmpeg"),
        "ffprobe_version": _command_version("ffprobe"),
    }


def _command_version(command: str) -> str | None:
    try:
        result = subprocess.run(
            [command, "-version"], check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first_line = result.stdout.splitlines()
    return first_line[0] if first_line else None


def _result_settings(settings: ServiceConfig, dictionary_path: Path, dictionary_hash: str) -> dict[str, Any]:
    source = _source_manifest()
    return {
        "asr_model": settings.asr_model,
        "carry_context_s": settings.carry_context_s,
        "carry_context_max_gap_s": settings.carry_context_max_gap_s,
        "context_prompt_enabled": settings.context_prompt_enabled,
        "dictionary_name": dictionary_path.stem,
        "dictionary_sha256": dictionary_hash,
        "alignment_deltas_s": list(ALIGNMENT_DELTAS),
        "alignment_sample_count": ALIGNMENT_COUNT,
        "alignment_min_seconds": ALIGNMENT_MIN_SECONDS,
        "span_widen_s_each_side": WIDEN_SECONDS,
        "pronoun_fold": "祢→你; 祂/它→他",
        "normalization": "cer_eval.normalize (NFKC; remove punctuation/space/control; lowercase Latin)",
        "aggregate_bootstrap_iterations": 1000,
        "aggregate_bootstrap_seed": 1729,
        "alignment_sample_selection": "church_eval_align.pick_items deterministic step sampling",
        "dictionary_miner_min_count": dict_mine.MIN_COUNT,
        "dictionary_miner_min_support": dict_mine.MIN_SUPPORT,
        "dictionary_miner_min_precision": dict_mine.MIN_PRECISION,
        **source,
    }


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _process_pair(
    pair: ServicePair,
    work: Path,
    settings: ServiceConfig,
    paths: AppPaths,
    dictionary_path: Path,
    dictionary_hash: str,
    dictionary: Any,
    steps: set[str],
    *,
    force: bool,
    allow_while_live: bool,
    backend_factory: Callable[[Path], Any] | None,
    status_fetcher: Callable[[str, str | None, float], dict[str, Any] | None],
    model_path_resolver: Callable[[Any], Path],
    progress: Callable[[str], None],
) -> dict[str, Any] | None:
    cache_dir = _cache_dir(work, pair)
    files = _result_files(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    if not force and files["result"].is_file():
        result = _read_json(files["result"])
        old_settings = result.get("settings", {})
        current_settings = _result_settings(settings, dictionary_path, dictionary_hash)
        if old_settings != current_settings:
            progress(
                f"快取 {pair.stem} 的模型／carry／字典設定和目前 config 不同；"
                "使用 --force <name> 才會重算。"
            )
            return result
        if _cached_request_satisfied(result, files, steps):
            progress(f"略過已快取服務：{pair.stem} ({pair.sha256[:12]})")
            return result
        progress(f"快取 {pair.stem} 缺少所選步驟的輸出，補做缺少的部分。")

    state = _load_state(files, pair, force)
    if force:
        files["result"].unlink(missing_ok=True)
    current_settings = _result_settings(settings, dictionary_path, dictionary_hash)
    if state.get("evaluation_settings") != current_settings:
        state["decoded"] = False
        state["aligned"] = False
    reference_manifest = _reference_manifest(current_settings)
    if state.get("prepare_manifest") != reference_manifest:
        state["answers_ready"] = False
    if "convert" in steps and (not state.get("wav_ready") or not files["wav"].is_file()):
        progress(f"轉換音訊：{pair.stem} → 16 kHz mono WAV")
        _copy_or_convert(pair.audio, files["wav"])
        state["wav_ready"] = True
        state["audio_seconds"] = _read_wav_duration(files["wav"])
        _json_write(files["state"], state)
    if "prepare" in steps and (not state.get("answers_ready") or not files["answers"].is_file()):
        if not state.get("wav_ready") or not files["wav"].is_file():
            raise ServiceEvalError(f"{pair.stem} 缺少 WAV；請包含 convert/prepare 步驟")
        duration = _read_wav_duration(files["wav"])
        answer = build_reference_items(pair.subtitle, pair.stem, duration)
        _json_write(files["answers"], answer)
        state["answers_ready"] = True
        state["audio_seconds"] = duration
        state["prepare_manifest"] = reference_manifest
        _json_write(files["state"], state)

    if "decode" in steps:
        if not state.get("answers_ready") or not files["answers"].is_file():
            raise ServiceEvalError(f"{pair.stem} 缺少 SRT 參考項目；請包含 prepare 步驟")
        need_decode = not (
            state.get("decoded") and files["raw"].is_file() and files["with_dictionary"].is_file()
        )
        need_alignment = "align" in steps and not (
            state.get("aligned") and files["alignment"].is_file()
        )
        if need_decode or need_alignment:
            check_live_session(
                settings,
                paths,
                allow_while_live=allow_while_live,
                status_fetcher=status_fetcher,
                progress=progress,
            )
            try:
                model_spec = asr_model_spec(settings.asr_model)
                model_path = model_path_resolver(model_spec)
            except Exception as exc:
                raise ServiceEvalError(
                    f"本機找不到可用的 {settings.asr_model} 模型；不會下載，請先在 coordinator 準備模型：{exc}"
                ) from exc
            if need_decode:
                if "score" not in steps:
                    # A partial rerun must not leave an older score marked complete.
                    files["result"].unlink(missing_ok=True)
                progress(
                    f"離線解碼：{pair.stem}（raw + dictionary，carry={settings.carry_context_s:g}s）"
                )
                decoded = run_offline_evaluation(
                    files["answers"],
                    files["wav"],
                    model_path,
                    dictionary_path,
                    settings,
                    backend_factory=backend_factory,
                    check_alignment=need_alignment,
                )
                _json_write(files["raw"], decoded["raw"])
                _json_write(files["with_dictionary"], decoded["with_dictionary"])
                _json_write(files["timings"], decoded["timings"])
                state["decoded"] = True
                if decoded["alignment"] is not None:
                    _json_write(files["alignment"], decoded["alignment"])
                    state["aligned"] = True
                elif not (state.get("aligned") and files["alignment"].is_file()):
                    files["alignment"].unlink(missing_ok=True)
                    state["aligned"] = False
            else:
                progress(f"對齊抽樣檢查：{pair.stem}")
                alignment = run_alignment_only(
                    files["answers"],
                    files["wav"],
                    model_path,
                    backend_factory=backend_factory,
                )
                _json_write(files["alignment"], alignment)
                state["aligned"] = True
            state["evaluation_settings"] = current_settings
            _json_write(files["state"], state)

            # An explicit late alignment step can enrich an already scored pair.
            if "score" not in steps and files["result"].is_file() and state.get("aligned"):
                cached_result = _read_json(files["result"])
                cached_result["alignment"] = _read_json(files["alignment"])
                cached_result.setdefault("files", {})["alignment"] = files["alignment"].name
                cached_result.setdefault("artifacts_sha256", {})["alignment"] = _file_hash(
                    files["alignment"]
                ).hex()
                cached_result["completed_at_utc"] = datetime.now(UTC).isoformat(timespec="microseconds")
                _json_write(files["result"], cached_result)

    if "score" in steps:
        if not files["answers"].is_file() or not files["raw"].is_file() or not files["with_dictionary"].is_file():
            raise ServiceEvalError(f"{pair.stem} 沒有 raw/dictionary 解碼快取，無法評分")
        reference = _read_json(files["answers"])
        scores = {
            "raw": score_hypothesis(reference, files["raw"]),
            "with_dictionary": score_hypothesis(reference, files["with_dictionary"]),
        }
        audio_seconds = _read_wav_duration(files["wav"])
        try:
            model_spec = asr_model_spec(settings.asr_model)
            revision = model_spec.revision
        except (AttributeError, ValueError):
            revision = None
        result = {
            "complete": True,
            "input": {
                "stem": pair.stem,
                "audio_name": pair.audio.name,
                "subtitle_name": pair.subtitle.name,
                "sha256": pair.sha256,
                "date": _date_from_stem(pair.stem),
            },
            "settings": _result_settings(settings, dictionary_path, dictionary_hash),
            "model_revision": revision,
            "audio_seconds": audio_seconds,
            "scores": scores,
            "timings": _read_json(files["timings"]) if files["timings"].exists() else {},
            "alignment": _read_json(files["alignment"]) if files["alignment"].exists() else None,
            "artifacts_sha256": {
                key: _file_hash(files[key]).hex()
                for key in ("wav", "answers", "raw", "with_dictionary", "timings", "alignment")
                if files[key].is_file()
            },
            "files": {key: path.name for key, path in files.items() if key in {"wav", "answers", "raw", "with_dictionary", "timings", "alignment"} and path.exists()},
            "completed_at_utc": datetime.now(UTC).isoformat(timespec="microseconds"),
        }
        _json_write(files["result"], result)
        progress(
            f"完成 {pair.stem}：raw CER {_pct(scores['raw'].get('cer'))}，"
            f"dictionary CER {_pct(scores['with_dictionary'].get('cer'))}。"
        )
        return result
    return None


def _date_from_stem(stem: str) -> str | None:
    match = re.search(r"(?<!\d)(20\d{6})(?!\d)", stem)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=UTC).date().isoformat()
    except ValueError:
        return None


def _load_complete_results(work: Path) -> list[tuple[Path, dict[str, Any]]]:
    cache_root = work / "cache"
    if not cache_root.is_dir():
        return []
    results: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(cache_root.glob("*/result.json")):
        try:
            result = _read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        if result.get("complete") and result.get("input", {}).get("sha256") == path.parent.name:
            results.append((path.parent, result))
    # Keep the newest input for each service stem; older hashes remain in cache/history.
    latest: dict[str, tuple[Path, dict[str, Any]]] = {}
    for entry in results:
        stem = entry[1].get("input", {}).get("stem", "")
        previous = latest.get(stem)
        if previous is None or entry[1].get("completed_at_utc", "") >= previous[1].get("completed_at_utc", ""):
            latest[stem] = entry
    return sorted(latest.values(), key=lambda entry: (entry[1].get("input", {}).get("date") or "", entry[1].get("input", {}).get("stem", "")))


def _combined_metrics(
    entries: list[tuple[Path, dict[str, Any]]],
    work: Path,
) -> dict[str, Any] | None:
    if not entries:
        return None
    all_items: list[dict[str, Any]] = []
    raw: dict[str, str] = {}
    with_dictionary: dict[str, str] = {}
    for cache_dir, result in entries:
        files = result["files"]
        answer = _read_json(cache_dir / files["answers"])
        raw_map = _read_json(cache_dir / files["raw"])
        dictionary_map = _read_json(cache_dir / files["with_dictionary"])
        for item in answer["items"]:
            item_id = item["id"]
            if item_id in raw or item_id in with_dictionary:
                raise ServiceEvalError(f"跨服務 item id 重複：{item_id}")
            all_items.append(item)
            raw[item_id] = raw_map.get(item_id, "")
            with_dictionary[item_id] = dictionary_map.get(item_id, "")
    analysis_dir = work / "analysis"
    reference_path = analysis_dir / "all-answers.json"
    raw_path = analysis_dir / "all-hypotheses-raw.json"
    dictionary_path = analysis_dir / "all-hypotheses-dictionary.json"
    _json_write(reference_path, {"set": "all-services", "items": all_items})
    _json_write(raw_path, raw)
    _json_write(dictionary_path, with_dictionary)
    report = cer_eval.evaluate(
        _read_json(reference_path),
        [raw_path, dictionary_path],
        fold_pronouns=True,
        bootstrap_iterations=1000,
        seed=1729,
    )
    return report


def _pct(value: Any) -> str:
    return "n/a" if not isinstance(value, (int, float)) else f"{value * 100:.2f}%"


def _pp(value: Any) -> str:
    return "n/a" if not isinstance(value, (int, float)) else f"{value * 100:+.2f} pp"


def _metric_sources(aggregate: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    if not aggregate:
        return {}, {}
    sources = aggregate.get("sources", [])
    if len(sources) < 2:
        return {}, {}
    return sources[0], sources[1]


def _make_observation(set_name: str, item: dict[str, Any], hypothesis: str) -> Any:
    reference = item["reference"]
    normalized_reference = dict_mine.normalize_with_spans(reference)
    normalized_hypothesis = dict_mine.normalize_with_spans(hypothesis)
    return dict_mine.Observation(
        set_name=set_name,
        item_id=item["id"],
        reference=reference,
        hypothesis=hypothesis,
        normalized_reference=normalized_reference,
        normalized_hypothesis=normalized_hypothesis,
        steps=dict_mine.align_characters(
            normalized_reference.value,
            normalized_hypothesis.value,
        ),
    )


def _observations_for_entry(cache_dir: Path, result: dict[str, Any], variant: str) -> list[Any]:
    files = result["files"]
    answer = _read_json(cache_dir / files["answers"])
    hypotheses = _read_json(cache_dir / files["raw" if variant == "raw" else "with_dictionary"])
    return [
        _make_observation(str(item.get("set", answer.get("set", "unknown"))), item, hypotheses.get(item["id"], ""))
        for item in answer["items"]
        if not item.get("unclear", False)
    ]


def _measure_rule(from_: str, to: str, observations: list[Any]) -> dict[str, Any]:
    source = dict_mine.normalize(from_)
    target = dict_mine.normalize(to)
    occurrences = target_count = harm = 0
    support: set[tuple[str, str]] = set()
    contexts: list[str] = []
    for observation in observations:
        hypothesis = observation.normalized_hypothesis.value
        reference = observation.normalized_reference.value
        mapping = observation.hypothesis_to_reference
        for start, end in dict_mine._find_occurrences(hypothesis, source):
            occurrences += 1
            ref_indices = mapping[start:end]
            if not ref_indices or any(index is None for index in ref_indices):
                harm += 1
                continue
            indices = [index for index in ref_indices if index is not None]
            if indices != list(range(indices[0], indices[0] + len(indices))):
                harm += 1
                continue
            ref_start, ref_end = indices[0], indices[-1] + 1
            aligned_reference = reference[ref_start:ref_end]
            if aligned_reference != target:
                harm += 1
                continue
            target_count += 1
            support.add(observation.item_key)
            context = (
                f"{observation.item_id}: "
                f"{observation.normalized_reference.surface(observation.reference, max(0, ref_start - 8), min(len(reference), ref_end + 8))}"
                f" ⇢ {observation.normalized_hypothesis.surface(observation.hypothesis, max(0, start - 8), min(len(hypothesis), end + 8))}"
            )
            if context not in contexts and len(contexts) < 3:
                contexts.append(context)
    return {
        "occurrences": occurrences,
        "count": target_count,
        "support": len(support),
        "precision_proxy": target_count / occurrences if occurrences else 0.0,
        "harm": harm,
        "contexts": contexts,
    }


def _candidate(from_: str, to: str, stats: dict[str, Any]) -> Any:
    return dict_mine.Candidate(
        from_=from_,
        to=to,
        count=stats["count"],
        support=stats["support"],
        precision_proxy=stats["precision_proxy"],
        harm=stats["harm"],
        occurrences=stats["occurrences"],
        contexts=stats["contexts"],
        hotword_exempt=False,
    )


def _title_suffix(text: str) -> str | None:
    return next((suffix for suffix in TITLE_SUFFIXES if text.endswith(suffix)), None)


def _term_alignments(observation: Any, term: str) -> list[dict[str, Any]]:
    normalized_term = dict_mine.normalize(term)
    if not normalized_term:
        return []
    ref_text = observation.normalized_reference.value
    results: list[dict[str, Any]] = []
    for ref_start, ref_end in dict_mine._find_occurrences(ref_text, normalized_term):
        hyp_indices = [
            step.hypothesis_index
            for step in observation.steps
            if step.reference_index is not None
            and ref_start <= step.reference_index < ref_end
            and step.hypothesis_index is not None
        ]
        if hyp_indices:
            hyp_start, hyp_end = min(hyp_indices), max(hyp_indices) + 1
            heard = observation.normalized_hypothesis.surface(
                observation.hypothesis, hyp_start, hyp_end
            )
        else:
            hyp_start = hyp_end = None
            heard = ""
        raw_ref_start, raw_ref_end = observation.normalized_reference.raw_bounds(ref_start, ref_end)
        if hyp_start is None or hyp_end is None:
            raw_hyp_start = raw_hyp_end = None
            hyp_context = ""
        else:
            raw_hyp_start, raw_hyp_end = observation.normalized_hypothesis.raw_bounds(hyp_start, hyp_end)
            hyp_context = observation.hypothesis[max(0, raw_hyp_start - 10) : raw_hyp_end + 10]
        results.append(
            {
                "target": observation.reference[raw_ref_start:raw_ref_end],
                "heard": heard,
                "reference_span": [raw_ref_start, raw_ref_end],
                "hypothesis_span": [raw_hyp_start, raw_hyp_end],
                "reference_context": observation.reference[max(0, raw_ref_start - 10) : raw_ref_end + 10],
                "hypothesis_context": hyp_context,
                "set": observation.set_name,
                "item_id": observation.item_id,
            }
        )
    return results


def _find_title_terms(text: str) -> set[str]:
    return {match.group(1) for match in TITLE_PATTERN.finditer(text)}


def build_dictionary_analysis(
    entries: list[tuple[Path, dict[str, Any]]],
    work: Path,
    dictionary: Any,
) -> dict[str, Any]:
    """Mine raw hypotheses cross-validated by service; check names against both variants."""
    if not entries:
        return {"candidates": [], "name_candidates": [], "mishearings": [], "review": ""}

    raw_by_service: dict[str, list[Any]] = {}
    all_by_service: dict[str, list[Any]] = {}
    answer_paths: list[Path] = []
    raw_paths: list[Path] = []
    all_observations: list[Any] = []
    title_terms: set[str] = set()
    for cache_dir, result in entries:
        name = result["input"]["stem"]
        answer_path = cache_dir / result["files"]["answers"]
        raw_path = cache_dir / result["files"]["raw"]
        answer = _read_json(answer_path)
        answer_paths.append(answer_path)
        raw_paths.append(raw_path)
        raw_observations = _observations_for_entry(cache_dir, result, "raw")
        dictionary_observations = _observations_for_entry(cache_dir, result, "with_dictionary")
        raw_by_service[name] = raw_observations
        all_by_service[name] = raw_observations + dictionary_observations
        all_observations.extend(raw_observations + dictionary_observations)
        for item in answer["items"]:
            title_terms.update(_find_title_terms(item["reference"]))

    raw_observations = [observation for values in raw_by_service.values() for observation in values]
    mined, style_counts = dict_mine.mine_candidates(raw_observations, hotwords=set(dictionary.hotwords))
    safe, low_support = dict_mine.filter_candidates(mined)
    number_formatting = [candidate for candidate in mined if dict_mine.is_number_rule(candidate.from_, candidate.to)]

    existing_pairs = {
        (dict_mine.normalize(rule.source), dict_mine.normalize(rule.target))
        for rule in dictionary.replacements
    }
    existing_by_source = {
        dict_mine.normalize(rule.source): rule.target for rule in dictionary.replacements
    }
    present: list[Any] = []
    conflicts: list[tuple[Any, str]] = []
    eligible: list[Any] = []
    cv_rows: list[dict[str, Any]] = []
    cv_blocked: list[Any] = []

    for candidate in safe:
        key = (dict_mine.normalize(candidate.from_), dict_mine.normalize(candidate.to))
        if key in existing_pairs:
            present.append(candidate)
            continue
        if key[0] in existing_by_source:
            conflicts.append((candidate, existing_by_source[key[0]]))
            cv_blocked.append(candidate)
            continue
        fold_evidence: list[dict[str, Any]] = []
        trained = tested = 0
        failed = False
        for heldout in sorted(raw_by_service):
            training = [
                observation
                for service, observations in raw_by_service.items()
                if service != heldout
                for observation in observations
            ]
            if not training:
                continue
            train_mined, _ = dict_mine.mine_candidates(training, hotwords=set(dictionary.hotwords))
            train_safe, _ = dict_mine.filter_candidates(train_mined)
            trained_candidate = next(
                (
                    item for item in train_safe
                    if dict_mine.normalize(item.from_) == key[0]
                    and dict_mine.normalize(item.to) == key[1]
                ),
                None,
            )
            if trained_candidate is None:
                continue
            trained += 1
            stats = _measure_rule(candidate.from_, candidate.to, all_by_service[heldout])
            did_test = stats["occurrences"] > 0
            passed = did_test and stats["harm"] == 0 and stats["precision_proxy"] == 1.0
            tested += int(did_test)
            failed = failed or (did_test and not passed)
            fold_evidence.append({"heldout": heldout, "trained": True, **stats, "passed": passed})
        cv_passed = trained > 0 and tested > 0 and not failed
        candidate_dict = {
            "from": candidate.from_,
            "to": candidate.to,
            "trained_folds": trained,
            "tested_folds": tested,
            "passed": cv_passed,
            "folds": fold_evidence,
        }
        cv_rows.append(candidate_dict)
        if cv_passed:
            eligible.append(candidate)
        else:
            cv_blocked.append(candidate)

    # Title anchored name rules use every raw and dictionary hypothesis for a strict harm check.
    known_terms: dict[str, str] = {}
    for rule in dictionary.replacements:
        known_terms[rule.target] = "live dictionary target"
    for hotword in dictionary.hotwords:
        known_terms[hotword] = "live dictionary hotword"
    for term in title_terms:
        known_terms.setdefault(term, "title term from reference")

    mishearing_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    observed_targets: set[tuple[str, str]] = set()
    for cache_dir, result in entries:
        service = result["input"]["stem"]
        for variant in ("raw", "with_dictionary"):
            observations = _observations_for_entry(cache_dir, result, variant)
            for observation in observations:
                for term, source in known_terms.items():
                    for mention in _term_alignments(observation, term):
                        observed_targets.add((term, variant))
                        heard = mention["heard"] or "（未辨識）"
                        key = (term, variant, heard)
                        bucket = mishearing_buckets.setdefault(
                            key,
                            {
                                "term": term,
                                "kind": source,
                                "variant": variant,
                                "heard": heard,
                                "count": 0,
                                "support": set(),
                                "spans": [],
                            },
                        )
                        bucket["count"] += 1
                        bucket["support"].add((service, mention["item_id"]))
                        mention["service"] = service
                        if len(bucket["spans"]) < 5:
                            bucket["spans"].append(mention)

    for term, source in known_terms.items():
        for variant in ("raw", "with_dictionary"):
            if (term, variant) in observed_targets:
                continue
            mishearing_buckets[(term, variant, "（參考稿未出現）")] = {
                "term": term,
                "kind": source,
                "variant": variant,
                "heard": "（參考稿未出現）",
                "count": 0,
                "support": set(),
                "spans": [],
            }

    mishearings = [
        {
            **bucket,
            "support": len(bucket["support"]),
        }
        for _, bucket in sorted(mishearing_buckets.items())
    ]
    name_candidates: list[Any] = []
    existing_sources = set(existing_by_source)
    all_name_pairs: set[tuple[str, str]] = set()
    for bucket in mishearings:
        target = bucket["term"]
        source = bucket["heard"]
        suffix = _title_suffix(target)
        if (
            bucket["kind"] != "title term from reference"
            and target not in title_terms
        ):
            continue
        if not suffix or source in {"（未辨識）", target} or _title_suffix(source) != suffix:
            continue
        pair = (dict_mine.normalize(source), dict_mine.normalize(target))
        if pair in all_name_pairs:
            continue
        all_name_pairs.add(pair)
        stats = _measure_rule(source, target, all_observations)
        if (
            stats["count"] < 1
            or stats["harm"] != 0
            or stats["precision_proxy"] != 1.0
            or pair[0] in existing_sources
            or dict_mine.is_number_rule(source, target)
        ):
            continue
        name_candidates.append(_candidate(source, target, stats))

    # Core candidate TOML contains only new, cross validated miner rules plus safe name rules.
    candidate_by_pair: dict[tuple[str, str], Any] = {}
    for candidate in eligible + name_candidates:
        pair = (dict_mine.normalize(candidate.from_), dict_mine.normalize(candidate.to))
        if pair not in existing_pairs and pair[0] not in existing_sources:
            candidate_by_pair[pair] = candidate
    output_candidates = sorted(
        candidate_by_pair.values(),
        key=lambda candidate: (-candidate.count, -candidate.support, candidate.from_, candidate.to),
    )

    review_candidates = list(low_support) + cv_blocked
    for candidate in mined:
        key = (dict_mine.normalize(candidate.from_), dict_mine.normalize(candidate.to))
        if (
            key[0] in existing_by_source
            and key not in existing_pairs
            and candidate not in review_candidates
        ):
            review_candidates.append(candidate)
    safe_review = [candidate for candidate in eligible if candidate not in present]
    review_text = dict_mine.render_review_markdown(
        safe_review,
        review_candidates,
        style_counts,
        answer_paths=answer_paths,
        hypothesis_paths=raw_paths,
        number_formatting=number_formatting,
        present=present,
        conflicts=conflicts,
    ).replace(
        "## Review: only count or distinct-item support is below threshold",
        "## Review: below support or cross-validation thresholds, or conflicts with live dictionary",
    )
    review_text += "\n## Title anchored name candidates\n\n"
    review_text += _render_candidate_table(name_candidates)
    cv_lines = [
        "\n## Leave-one-service-out cross validation\n",
        "\n| Rule | Held out | Train found | Test occurrences | Precision | Harm | Result |\n",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |\n",
    ]
    for row in cv_rows:
        for fold in row["folds"]:
            cv_lines.append(
                f"| {row['from']} → {row['to']} | {fold['heldout']} | yes | "
                f"{fold['occurrences']} | {fold['precision_proxy']:.3f} | {fold['harm']} | "
                f"{'PASS' if fold['passed'] else 'FAIL'} |\n"
            )
        if not row["folds"]:
            cv_lines.append(
                f"| {row['from']} → {row['to']} | — | no | 0 | 0.000 | 0 | no held-out evidence |\n"
            )
    review_text += "".join(cv_lines)
    return {
        "candidates": output_candidates,
        "miner_safe": eligible,
        "miner_review": review_candidates,
        "name_candidates": name_candidates,
        "mishearings": mishearings,
        "cv_rows": cv_rows,
        "review": review_text,
    }


def _markdown_cell(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r", "").replace("\n", " ↵ ")


def _render_candidate_table(candidates: list[Any]) -> str:
    if not candidates:
        return "（沒有候選規則）\n"
    lines = ["| from → to | count | support | precision | harm | contexts |", "| --- | ---: | ---: | ---: | ---: | --- |"]
    for candidate in candidates:
        contexts = _markdown_cell(" / ".join(candidate.contexts[:3]))
        lines.append(
            f"| {_markdown_cell(candidate.from_)} → {_markdown_cell(candidate.to)} | {candidate.count} | {candidate.support} | "
            f"{candidate.precision_proxy:.3f} | {candidate.harm} | {contexts} |"
        )
    return "\n".join(lines) + "\n"


def _render_mishearings(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "（沒有找到詞條對齊片段）\n"
    lines = ["| 詞條 | 類型 | 解碼版本 | ASR 聽成 | 次數 | 支援項目 | 對齊證據 |", "| --- | --- | --- | --- | ---: | ---: | --- |"]
    for row in rows:
        examples = []
        for span in row["spans"][:2]:
            reference_span = span["reference_span"]
            hypothesis_span = span["hypothesis_span"]
            ref_label = f"R{reference_span[0]}:{reference_span[1]}"
            hyp_label = (
                f"H{hypothesis_span[0]}:{hypothesis_span[1]}"
                if hypothesis_span[0] is not None
                else "H∅"
            )
            examples.append(
                f"{span['service']}/{span['item_id']} {ref_label}⇢{hyp_label}："
                f"{span['reference_context']} ⇢ {span['hypothesis_context']}"
            )
        evidence = _markdown_cell(" / ".join(examples))
        lines.append(
            f"| {_markdown_cell(row['term'])} | {_markdown_cell(row['kind'])} | {_markdown_cell(row['variant'])} | {_markdown_cell(row['heard'])} | "
            f"{row['count']} | {row['support']} | {evidence} |"
        )
    return "\n".join(lines) + "\n"


def _render_report_md(
    entries: list[tuple[Path, dict[str, Any]]],
    aggregate: dict[str, Any] | None,
    analysis: dict[str, Any],
    history: list[dict[str, Any]],
) -> str:
    raw_all, dictionary_all = _metric_sources(aggregate)
    lines = ["# 主日 SRT／音訊評估報告", "", "## 摘要", ""]
    if entries:
        lines.extend(
            [
                "| 場次 | 日期 | raw CER | raw 祈禱代名詞折疊 | 加字典 CER | 加字典折疊 | 字典改善 |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for _, result in entries:
            scores = result["scores"]
            raw = scores["raw"]
            current = scores["with_dictionary"]
            gain = None
            if isinstance(raw.get("cer"), (int, float)) and isinstance(current.get("cer"), (int, float)):
                gain = raw["cer"] - current["cer"]
            lines.append(
                f"| {_markdown_cell(result['input']['stem'])} | {_markdown_cell(result['input'].get('date') or '—')} | "
                f"{_pct(raw.get('cer'))} | {_pct(raw.get('folded_cer'))} | "
                f"{_pct(current.get('cer'))} | {_pct(current.get('folded_cer'))} | {_pp(gain)} |"
            )
        if raw_all and dictionary_all:
            raw = raw_all.get("overall", {})
            current = dictionary_all.get("overall", {})
            raw_folded = raw_all.get("pronoun_folded", {}).get("overall", {})
            dictionary_folded = dictionary_all.get("pronoun_folded", {}).get("overall", {})
            gain = None
            if isinstance(raw.get("cer"), (int, float)) and isinstance(current.get("cer"), (int, float)):
                gain = raw["cer"] - current["cer"]
            lines.append(
                f"| **所有場次合併** | — | **{_pct(raw.get('cer'))}** | "
                f"**{_pct(raw_folded.get('cer'))}** | **{_pct(current.get('cer'))}** | "
                f"**{_pct(dictionary_folded.get('cer'))}** | **{_pp(gain)}** |"
            )
        lines.extend(["", "整體 CER 為所有字幕項目合併後的字元錯誤率；字典改善 = raw CER − 加字典 CER。", ""])
        evaluation_cohorts = {
            json.dumps(
                {
                    "settings": result.get("settings", {}),
                    "model_revision": result.get("model_revision"),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            for _, result in entries
        }
        if len(evaluation_cohorts) > 1:
            lines.extend(
                [
                    "注意：合併 CER 含不同模型／字典／程式或執行環境設定的快取結果；",
                    "若要做同一設定的公平比較，請對每場逐一執行 `--force NAME` 後重看整體 CER。",
                    "",
                ]
            )
    else:
        lines.extend(["目前 work 資料夾沒有完成的服務評估。", ""])

    lines.extend(["## 與前次執行的趨勢", ""])
    if history:
        lines.extend(["| 日期 | 場次 | raw CER | 加字典 CER | 字典改善 | 模型 | carry (s) |", "| --- | --- | ---: | ---: | ---: | --- | ---: |"])
        for row in history[-8:]:
            gain = None
            if isinstance(row.get("raw_cer"), (int, float)) and isinstance(row.get("dictionary_cer"), (int, float)):
                gain = row["raw_cer"] - row["dictionary_cer"]
            lines.append(
                f"| {_markdown_cell(row.get('date') or '—')} | {_markdown_cell(row.get('service', '—'))} | {_pct(row.get('raw_cer'))} | "
                f"{_pct(row.get('dictionary_cer'))} | {_pp(gain)} | {row.get('model') or '—'} | "
                f"{row.get('carry_context_s') if row.get('carry_context_s') is not None else '—'} |"
            )
    else:
        lines.append("尚無 history.jsonl 記錄。")

    lines.extend(["", "## 新字典候選", "", _render_candidate_table(analysis["candidates"])])
    lines.extend(["", "## 已知詞與稱謂的 ASR 聽寫", "", _render_mishearings(analysis["mishearings"])])
    lines.extend(["", "### 稱謂錨定姓名候選（已通過全假設 harm 檢查）", "", _render_candidate_table(analysis["name_candidates"])])
    lines.extend(
        [
            "",
            "## 建議下一步",
            "",
            "先檢查 `candidate-review.md` 的來源片段與留一場交叉驗證，再把確認的規則匯入或貼到 Mac app「字典」頁。",
            "`candidates.toml` 與 `proposed-church.toml` 都只存於私人 work 資料夾；提案字典不會自動安裝。",
            "",
            "## 重現資料",
            "",
            "原始音訊與人工 SRT 的 SHA-256、模型版本、carry 設定、字典 SHA-256、跨度拓寬值及 alignment delta 寫在各服務快取 `result.json`；",
            "另記錄相關來源檔逐一 SHA-256、Git revision、`uv.lock` SHA-256、Python／OS／架構、ffmpeg／ffprobe 版本、fold 規則、bootstrap seed／次數與 miner 門檻；WAV、參考項目和假設輸出也有 SHA-256。",
            "候選規則由 `dict_mine.py` 的字元對齊與安全過濾產生。", "",
        ]
    )
    return "\n".join(lines)


def _render_report_html(markdown: str) -> str:
    """Render a self-contained report page without remote styles or scripts."""
    body: list[str] = []
    in_table = False
    in_list = False
    for line in markdown.splitlines():
        if line.startswith("# "):
            if in_table:
                body.append("</tbody></table>")
                in_table = False
            body.append(f"<h1>{html.escape(line[2:])}</h1>")
        elif line.startswith("## "):
            if in_table:
                body.append("</tbody></table>")
                in_table = False
            body.append(f"<h2>{html.escape(line[3:])}</h2>")
        elif line.startswith("### "):
            body.append(f"<h3>{html.escape(line[4:])}</h3>")
        elif line.startswith("| "):
            row = line.strip()
            row = row.removeprefix("|").removesuffix("|")
            cells: list[str] = []
            cell: list[str] = []
            index = 0
            while index < len(row):
                char = row[index]
                if char == "\\" and index + 1 < len(row) and row[index + 1] == "|":
                    cell.append("|")
                    index += 2
                    continue
                if char == "|":
                    cells.append("".join(cell).strip())
                    cell = []
                else:
                    cell.append(char)
                index += 1
            cells.append("".join(cell).strip())
            if all(set(cell) <= {"-", ":"} for cell in cells):
                continue
            if not in_table:
                body.append("<table><thead>")
                body.append("<tr>" + "".join(f"<th>{html.escape(cell)}</th>" for cell in cells) + "</tr>")
                body.append("</thead><tbody>")
                in_table = True
            else:
                body.append("<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in cells) + "</tr>")
        elif not line.strip():
            if in_table:
                body.append("</tbody></table>")
                in_table = False
            if in_list:
                body.append("</ul>")
                in_list = False
        elif line.startswith("- "):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append(f"<li>{html.escape(line[2:])}</li>")
        else:
            if in_table:
                body.append("</tbody></table>")
                in_table = False
            if in_list:
                body.append("</ul>")
                in_list = False
            body.append(f"<p>{html.escape(line)}</p>")
    if in_table:
        body.append("</tbody></table>")
    if in_list:
        body.append("</ul>")
    return """<!doctype html>
<html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>主日 SRT／音訊評估報告</title>
<style>
body{font:16px/1.65 system-ui,-apple-system,sans-serif;max-width:1180px;margin:2rem auto;padding:0 1.25rem;color:#17202a;background:#f7f8fa}
h1,h2,h3{line-height:1.25}h2{margin-top:2.2rem;border-bottom:1px solid #ccd3da;padding-bottom:.4rem}
table{border-collapse:collapse;width:100%;margin:1rem 0;background:white;font-size:.92rem}
th,td{border:1px solid #d8dee5;padding:.45rem .6rem;text-align:left;vertical-align:top}
th{background:#eaf0f5}td:nth-child(n+3){font-variant-numeric:tabular-nums}
</style></head><body>
""" + "\n".join(body) + "\n</body></html>\n"


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_merged_dictionary(dictionary: Any, candidates: list[Any]) -> str:
    lines = [
        "# Review before importing. Generated by tea-asr eval-services.",
        f"domain = {_toml_string(dictionary.domain)}",
        "hotwords = [" + ", ".join(_toml_string(word) for word in dictionary.hotwords) + "]",
    ]
    rules: dict[tuple[str, str], tuple[str, str]] = {}
    for rule in dictionary.replacements:
        rules[(dict_mine.normalize(rule.source), dict_mine.normalize(rule.target))] = (
            rule.source,
            rule.target,
        )
    for candidate in candidates:
        rules[(dict_mine.normalize(candidate.from_), dict_mine.normalize(candidate.to))] = (candidate.from_, candidate.to)
    for source, target in rules.values():
        lines.extend(["", "[[replacements]]", f"from = {_toml_string(source)}", f"to = {_toml_string(target)}"])
    return "\n".join(lines) + "\n"


def _write_analysis_outputs(
    work: Path,
    entries: list[tuple[Path, dict[str, Any]]],
    dictionary: Any,
    propose: bool,
    history: list[dict[str, Any]],
) -> None:
    aggregate = _combined_metrics(entries, work)
    analysis = build_dictionary_analysis(entries, work, dictionary)
    analysis_dir = work / "analysis"
    analysis_dir.mkdir(parents=True, exist_ok=True)
    _json_write(analysis_dir / "analysis.json", {
        "candidate_count": len(analysis["candidates"]),
        "name_candidate_count": len(analysis["name_candidates"]),
        "mishearing_rows": analysis["mishearings"],
        "cross_validation": analysis["cv_rows"],
    })
    (work / "candidates.toml").write_text(
        dict_mine.render_candidates_toml(analysis["candidates"]), encoding="utf-8"
    )
    (work / "candidate-review.md").write_text(analysis["review"], encoding="utf-8")
    report = _render_report_md(entries, aggregate, analysis, history)
    (work / "report.md").write_text(report, encoding="utf-8")
    (work / "report.html").write_text(_render_report_html(report), encoding="utf-8")
    if propose:
        proposed = work / "proposed-church.toml"
        proposed.write_text(_render_merged_dictionary(dictionary, analysis["candidates"]), encoding="utf-8")
        # Validate only the private proposal; the live dictionary is read-only.
        ContextDictionaryStore(work).snapshot(proposed.stem)


def _result_settings_match(result: dict[str, Any], settings: ServiceConfig, dictionary_path: Path, dictionary_hash: str) -> bool:
    return result.get("settings") == _result_settings(settings, dictionary_path, dictionary_hash)


def run_services(
    inbox: Path,
    work: Path,
    *,
    paths: AppPaths | None = None,
    settings: ServiceConfig | None = None,
    dictionary_path: Path | None = None,
    force: str | None = None,
    steps: list[str] | tuple[str, ...] | None = None,
    dry_run: bool = False,
    allow_while_live: bool = False,
    propose_dictionary: bool = False,
    backend_factory: Callable[[Path], Any] | None = None,
    model_path_resolver: Callable[[Any], Path] = locate_prepared_model,
    status_fetcher: Callable[[str, str | None, float], dict[str, Any] | None] = fetch_status,
    progress: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """Run requested evaluation steps and regenerate private reports incrementally."""
    paths = paths or AppPaths.macos_default()
    settings = settings or ServiceConfig.load(paths, env={})
    dictionary_path = dictionary_path or paths.dictionaries_dir / "church.toml"
    requested = normalize_steps(steps)
    if propose_dictionary:
        requested.update({"score", "convert", "prepare", "decode", "propose"})
    pairs, unpaired = discover_pairs(inbox)
    history_path = work / "history.jsonl"
    previous_history = _history_load(history_path) if history_path.exists() else []
    rtf, rtf_samples = _estimate_rtf(previous_history, settings.asr_model)
    progress(f"找到 {len(pairs)} 組配對；模型 {settings.asr_model}，carry={settings.carry_context_s:g}s。")
    if unpaired:
        progress("未配對／不支援檔案（保留、不影響其他服務）：" + ", ".join(unpaired))
    if rtf_samples:
        progress(f"預估 RTF={rtf:.2f}（採 {rtf_samples} 筆相同模型歷史中位數）。")
    else:
        progress("預估使用初始 RTF=1.00；完成後會以實測值更新。")
    todo: list[tuple[ServicePair, bool]] = []
    for pair in pairs:
        cache_dir = _cache_dir(work, pair)
        cache_files = _result_files(cache_dir)
        cached = cache_files["result"].is_file()
        cached_result = _read_json(cache_files["result"]) if cached else {}
        is_forced = force == pair.stem
        if force and is_forced:
            cached = False
        duration = _duration_from_input(pair.audio)
        satisfied = cached and _cached_request_satisfied(cached_result, cache_files, requested)
        if not satisfied or is_forced:
            estimate = estimate_pair_seconds(pair.subtitle, duration, rtf, requested)
            progress(
                f"{'重跑' if is_forced else '待處理'} {pair.stem}：音訊 {duration / 60:.1f} 分鐘" if duration is not None else f"{'重跑' if is_forced else '待處理'} {pair.stem}：音訊長度未知"
            )
            if requested & {"decode", "align"}:
                progress(
                    f"預估 ASR 約 {estimate / 60:.1f} 分鐘（全段音訊 × 2 個解碼版本，"
                    "另加抽樣對齊 × RTF）。"
                )
            else:
                progress("所選步驟不需要 ASR 模型；音訊轉檔時間未估算。")
        todo.append((pair, is_forced))
    if force and not any(pair.stem == force for pair in pairs):
        raise ServiceEvalError(f"--force 找不到配對服務：{force}")
    if dry_run:
        for pair, is_forced in todo:
            cache_files = _result_files(_cache_dir(work, pair))
            cached_result = _read_json(cache_files["result"]) if cache_files["result"].is_file() else {}
            cached = bool(cached_result) and _cached_request_satisfied(
                cached_result, cache_files, requested
            )
            if cached and not is_forced:
                progress(f"dry-run：略過快取 {pair.stem} ({pair.sha256[:12]})")
            else:
                progress(f"dry-run：會執行 {', '.join(sorted(requested))}：{pair.stem} ({pair.sha256[:12]})")
        return []

    needs_dictionary = bool(requested & {"decode", "mine", "names", "report", "propose"})
    dictionary = None
    dictionary_hash = ""
    if needs_dictionary:
        try:
            snapshot = ContextDictionaryStore(dictionary_path.parent).snapshot(dictionary_path.stem)
        except Exception as exc:
            raise ServiceEvalError(f"無法唯讀載入字典 {dictionary_path}: {exc}") from exc
        dictionary = snapshot.dictionary
        dictionary_hash = snapshot.revision
    outputs: list[dict[str, Any]] = []
    for pair, is_forced in todo:
        result = _process_pair(
            pair,
            work,
            settings,
            paths,
            dictionary_path,
            dictionary_hash,
            dictionary,
            requested,
            force=is_forced,
            allow_while_live=allow_while_live,
            backend_factory=backend_factory,
            status_fetcher=status_fetcher,
            model_path_resolver=model_path_resolver,
            progress=progress,
        )
        if result is not None:
            outputs.append(result)
    complete_entries = _load_complete_results(work)
    if "history" in requested or "report" in requested or "propose" in requested:
        history = _append_history(history_path, [result for _, result in complete_entries])
    else:
        history = _history_load(history_path) if history_path.exists() else []
    if "mine" in requested or "names" in requested or "report" in requested or "propose" in requested:
        if dictionary is None:
            snapshot = ContextDictionaryStore(dictionary_path.parent).snapshot(dictionary_path.stem)
            dictionary = snapshot.dictionary
        _write_analysis_outputs(
            work,
            complete_entries,
            dictionary,
            propose=propose_dictionary or "propose" in requested,
            history=history,
        )
        progress(f"報告與字典審閱輸出已更新：{work}")
    return [result for _, result in complete_entries]


def run_cli(args: Any) -> int:
    try:
        run_services(
            args.inbox.expanduser(),
            args.work.expanduser(),
            dictionary_path=args.dictionary.expanduser() if args.dictionary else None,
            force=args.force,
            steps=args.steps,
            dry_run=args.dry_run,
            allow_while_live=args.allow_while_live,
            propose_dictionary=args.propose_dictionary,
        )
    except ServiceEvalError as exc:
        print(f"評估停止：{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"評估失敗：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - keep backend errors actionable at the CLI boundary
        print(f"評估失敗：{exc}", file=sys.stderr)
        return 2
    return 0

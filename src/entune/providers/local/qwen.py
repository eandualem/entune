"""Qwen3-ASR: Alibaba's open-weight speech model (Apache-2.0) on Apple's MLX, on this machine.

Two sizes, 0.6B and 1.7B, both 8-bit MLX conversions from mlx-community. The engine is the
`mlx-audio` package and MLX, about 480 MB of libraries that only run on Apple Silicon, so
it is not part of Entune's install: the first Download installs it, pinned, into its own
environment in the models folder, shared by both sizes, and removing the last size
removes it. The model runs in a helper process inside the engine's Python, one size at a
time. Qwen3-ASR gives no word timings, so its transcripts carry no words.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from entune.audio.convert import to_wav_with_ffmpeg
from entune.audio.formats import sniff_mime
from entune.providers.contracts import Clip, Failure, TranscribeResult, Transcript
from entune.providers.local.contracts import LocalModelStatus
from entune.providers.local.downloads import DOWNLOAD_TIMEOUT, Download
from entune.providers.local.parakeet import INSTALLED, install_engine

ENGINE = ("mlx-audio==0.6.12", "mlx==0.32.5")  # what the first Download installs
ENGINE_DIR = Path("engines") / "mlx-audio"  # in the models folder
ENGINE_SIZE = "480 MB"
HELPER = Path(__file__).with_name("qwen_helper.py")
HELPER_TIMEOUT_SECONDS = 300.0
# The files mlx-audio loads; the weights' size is what the catalogue shows.
COMMON_FILES = (
    "config.json",
    "generation_config.json",
    "preprocessor_config.json",
    "chat_template.json",
    "tokenizer_config.json",
    "vocab.json",
    "merges.txt",
    "model.safetensors.index.json",
)
WEIGHTS = "model.safetensors"


@dataclass(frozen=True)
class ModelSpec:
    name: str  # the id in `qwen/<name>`, and its folder
    label: str
    repo: str  # mlx-community's conversion, pinned to the revision checked
    revision: str
    weights_bytes: int
    note: str

    def url(self, file: str) -> str:
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{file}"


# Revisions and sizes as served on 2026-12-17.
CATALOGUE: tuple[ModelSpec, ...] = (
    ModelSpec(
        "qwen3-asr-1.7b",
        "Qwen3-ASR 1.7B",
        "mlx-community/Qwen3-ASR-1.7B-8bit",
        "a8379a2e2f9e313c9292cdf1af4055ab56d50d55",
        2_463_307_541,
        "Qwen's best open model, 30 languages; Apple Silicon",
    ),
    ModelSpec(
        "qwen3-asr-0.6b",
        "Qwen3-ASR 0.6B",
        "mlx-community/Qwen3-ASR-0.6B-8bit",
        "89e96d92ba34aca20b3e29fb10cc284097d1219f",
        1_006_229_426,
        "smaller and faster, same languages; Apple Silicon",
    ),
)
# The small files together, rounded up, so progress and size include them.
COMMON_BYTES = 4_700_000


def _installed(engine: Path) -> bool:
    marker = engine / INSTALLED
    python = engine / "bin" / "python"
    return marker.exists() and marker.read_text().split() == list(ENGINE) and python.exists()


class Qwen:
    id: str = "qwen"
    name: str = "Qwen3-ASR (local)"

    def __init__(
        self,
        models_dir: Path,
        client: httpx.Client | None = None,
        engine: Path | None = None,
        install: Any = None,
    ) -> None:
        self.models_dir = models_dir
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True)
        self._engine = engine  # a given engine's Python (tests); else Entune's own
        self._install = install or partial(
            install_engine, packages=ENGINE, what="Qwen3-ASR's engine"
        )
        self._downloads: dict[str, Download] = {}
        self._helper: subprocess.Popen[str] | None = None
        self._loaded: str | None = None  # the model the helper holds
        self._lock = threading.RLock()
        self._installing = threading.Lock()  # one engine install at a time

    @property
    def models(self) -> tuple[str, ...]:
        """Only downloaded models are offered."""
        return tuple(spec.name for spec in CATALOGUE if self._ready(spec))

    def catalogue(self) -> list[LocalModelStatus]:
        statuses = []
        for spec in CATALOGUE:
            note = spec.note
            download = self._downloads.get(spec.name)
            if download is not None and download.running and download.preparing:
                note = f"installing its engine first ({ENGINE_SIZE})"
            if self._ready(spec) and self.engine() is not None:
                state, progress, error = "ready", 1.0, None
            elif download is not None and download.running:
                state, progress, error = "downloading", download.progress, None
            elif download is not None and download.error:
                state, progress, error = "error", download.progress, download.error
            else:
                state, progress, error = "absent", 0.0, None
            size = spec.weights_bytes + COMMON_BYTES
            statuses.append(
                LocalModelStatus(spec.name, spec.label, size, note, state, progress, error, self.id)
            )
        return statuses

    def download(self, name: str) -> None:
        """The model's files and, when there is none yet, the engine first."""
        spec = _spec(name)
        with self._lock:
            current = self._downloads.get(name)
            if (current is not None and current.running) or (
                self._ready(spec) and self.engine() is not None
            ):
                return
            folder = self._dir(spec)
            folder.mkdir(parents=True, exist_ok=True)
            files = [(spec.url(file), folder / file) for file in (*COMMON_FILES, WEIGHTS)]
            prepare = None
            if self.engine() is None:
                # Both sizes may be downloading: one installs the engine, the other waits
                # for it, and retries the install if that one failed.
                def prepare(cancel: threading.Event) -> None:
                    while not self._installing.acquire(timeout=0.1):
                        if cancel.is_set():  # Cancel works while waiting, too
                            raise OSError("Cancelled")
                    try:
                        if cancel.is_set():
                            raise OSError("Cancelled")
                        if self.engine() is None:
                            self._install(self.models_dir / ENGINE_DIR, cancel)
                    finally:
                        self._installing.release()

            size = spec.weights_bytes + COMMON_BYTES
            download = Download(self._client, files, size, prepare)
            self._downloads[name] = download
            download.start()

    def remove(self, name: str) -> None:
        spec = _spec(name)
        with self._lock:
            download = self._downloads.pop(name, None)
            if download is not None:
                download.close()  # cancels a download still running
            if self._loaded == name:
                self._stop_helper()
            shutil.rmtree(self._dir(spec), ignore_errors=True)
            if not any(self._ready(other) for other in CATALOGUE) and not any(
                d.running for d in self._downloads.values()
            ):
                self._stop_helper()
                shutil.rmtree(self.models_dir / ENGINE_DIR, ignore_errors=True)

    def close(self) -> None:
        # Every download is told first: one may be waiting for another's engine install.
        for download in self._downloads.values():
            download.cancel()
        for download in self._downloads.values():
            download.close()
        try:
            self.unload()
        finally:
            if self._owns_client:
                self._client.close()

    def unload(self, keep: str | None = None) -> None:
        with self._lock:
            if self._loaded is None or self._loaded != keep:
                self._stop_helper()  # the whole helper process, and its memory, goes

    def warm(self, name: str) -> None:
        spec = _spec(name)
        if self._ready(spec) and self.engine() is not None:
            answer = self._ensure_loaded(spec)
            if "error" in answer:
                raise OSError(str(answer["error"]))

    def transcribe(self, clip: Clip, model: str, api_key: str) -> TranscribeResult:
        spec = next((spec for spec in CATALOGUE if spec.name == model), None)
        if spec is None:
            return Failure(f"Unknown Qwen3-ASR model: {model}")
        if self.engine() is None:
            return Failure(
                "Qwen3-ASR's engine is not installed. Models > Local models installs it."
            )
        if not self._ready(spec):
            return Failure(f"{model} is not downloaded. Models > Local models has the button.")
        # The helper resamples itself; a WAV goes over as recorded.
        try:
            data = (
                clip.data
                if sniff_mime(clip.data) == "audio/wav"
                else to_wav_with_ffmpeg(clip.data, sample_rate=16_000)
            )
        except Exception as exc:
            return Failure(f"Could not decode the clip: {type(exc).__name__}: {exc}")
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
            handle.write(data)
            path = handle.name
        try:
            with self._lock:  # load and transcribe as one step, against unload/remove
                answer = self._ensure_loaded(spec)
                if "error" in answer:
                    return Failure(f"Could not load {model}: {answer['error']}")
                answer = self._ask_locked({"op": "transcribe", "path": path})
        except OSError as exc:
            return Failure(f"Qwen3-ASR helper: {type(exc).__name__}: {exc}")
        finally:
            Path(path).unlink(missing_ok=True)
        if "error" in answer:
            return Failure(str(answer["error"]))
        return Transcript(str(answer.get("text", "")).strip())

    # ---- the helper process

    def engine(self) -> Path | None:
        """The engine's Python: the one given, else the one Entune installed, if complete."""
        if self._engine is not None:
            return self._engine if self._engine.exists() else None
        own = self.models_dir / ENGINE_DIR
        return own / "bin" / "python" if _installed(own) else None

    def _ensure_loaded(self, spec: ModelSpec) -> dict[str, Any]:
        with self._lock:
            alive = self._helper is not None and self._helper.poll() is None
            if alive and self._loaded == spec.name:
                return {"ok": True}
            if self._loaded is not None:
                self._stop_helper()  # a fresh process: the other size's memory goes with it
            answer = self._ask_locked({"op": "load", "model": str(self._dir(spec))})
            self._loaded = None if "error" in answer else spec.name
            return answer

    def _ask_locked(self, request: dict[str, Any]) -> dict[str, Any]:
        helper = self._helper
        if helper is None or helper.poll() is not None:
            self._stop_helper()
            helper = self._helper = self._spawn()
        assert helper.stdin is not None and helper.stdout is not None
        try:
            helper.stdin.write(json.dumps(request) + "\n")
            helper.stdin.flush()
            deadline = time.monotonic() + HELPER_TIMEOUT_SECONDS
            line = bytearray()
            while b"\n" not in line:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([helper.stdout], [], [], remaining)[0]:
                    raise OSError(
                        f"the helper did not answer within {HELPER_TIMEOUT_SECONDS:g} seconds"
                    )
                # readline() can block forever after select sees only the first byte.
                chunk = os.read(helper.stdout.fileno(), 65536)
                if not chunk:
                    raise OSError("the helper process exited")
                line.extend(chunk)
            answer: Any = json.loads(line)
            if not isinstance(answer, dict) or not (
                isinstance(answer.get("error"), str)
                or (request["op"] == "load" and answer.get("ok") is True)
                or (request["op"] == "transcribe" and isinstance(answer.get("text"), str))
            ):
                raise ValueError("invalid helper answer")
        except (OSError, ValueError) as exc:
            self._stop_helper()
            raise OSError(str(exc)) from exc
        return answer

    def _spawn(self) -> subprocess.Popen[str]:
        python = self.engine()
        assert python is not None
        return subprocess.Popen(
            [str(python), str(HELPER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )

    def _stop_helper(self) -> None:
        if self._helper is not None:
            self._helper.kill()
            self._helper.wait()
            if self._helper.stdin is not None:
                self._helper.stdin.close()
            if self._helper.stdout is not None:
                self._helper.stdout.close()
            self._helper = None
        self._loaded = None

    def _dir(self, spec: ModelSpec) -> Path:
        return self.models_dir / spec.name

    def _ready(self, spec: ModelSpec) -> bool:
        return all((self._dir(spec) / file).exists() for file in (*COMMON_FILES, WEIGHTS))


def _spec(name: str) -> ModelSpec:
    for spec in CATALOGUE:
        if spec.name == name:
            return spec
    raise ValueError(f"Unknown local model: {name}")

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from entune.audio.formats import wav_bytes
from entune.providers.contracts import Clip, Failure, Transcript
from entune.providers.local import qwen_helper
from entune.providers.local.parakeet import INSTALLED
from entune.providers.local.qwen import (
    CATALOGUE,
    COMMON_FILES,
    ENGINE,
    ENGINE_DIR,
    HELPER,
    WEIGHTS,
    Qwen,
)
from tests.conftest import mock_client

# The helper's pipe is read with select(), which Windows supports for sockets alone.
posix_helper = pytest.mark.skipif(sys.platform == "win32", reason="the helper is POSIX")
LARGE, SMALL = (spec.name for spec in CATALOGUE)


def wait_until(condition: Any, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def fake_install(engine: Path, cancel: threading.Event) -> None:
    (engine / "bin").mkdir(parents=True)
    (engine / "bin" / "python").write_text("")
    (engine / INSTALLED).write_text(" ".join(ENGINE))


def downloaded(models_dir: Path, name: str) -> None:
    for file in (*COMMON_FILES, WEIGHTS):
        (models_dir / name).mkdir(parents=True, exist_ok=True)
        (models_dir / name / file).write_bytes(b"x")


def state(qwen: Qwen, name: str) -> str:
    return next(s.state for s in qwen.catalogue() if s.name == name)


def test_nothing_is_offered_before_download_and_transcribing_says_what_to_do(
    tmp_path: Path,
) -> None:
    qwen = Qwen(tmp_path)
    assert [(s.name, s.state, s.provider) for s in qwen.catalogue()] == [
        (LARGE, "absent", "qwen"),
        (SMALL, "absent", "qwen"),
    ]
    assert qwen.models == ()
    result = qwen.transcribe(Clip(wav_bytes(b"\x00\x00" * 16_000), "audio/wav"), SMALL, "")
    assert isinstance(result, Failure) and "Models > Local models installs it" in result.error


def test_both_sizes_share_one_engine_and_it_goes_with_the_last_of_them(tmp_path: Path) -> None:
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        return httpx.Response(200, content=b"x")

    installs: list[Path] = []

    def install(engine: Path, cancel: threading.Event) -> None:
        installs.append(engine)
        fake_install(engine, cancel)

    qwen = Qwen(tmp_path, client=mock_client(handler), install=install)
    qwen.download(SMALL)
    wait_until(lambda: qwen.models == (SMALL,))
    qwen.download(LARGE)
    wait_until(lambda: qwen.models == (LARGE, SMALL))
    assert installs == [tmp_path / ENGINE_DIR]  # installed once, for the first size
    pinned = {spec.repo: spec.revision for spec in CATALOGUE}
    assert all(
        any(f"/{repo}/resolve/{rev}/" in path for repo, rev in pinned.items()) for path in fetched
    )
    qwen.remove(SMALL)
    assert (tmp_path / ENGINE_DIR).exists() and state(qwen, LARGE) == "ready"
    qwen.remove(LARGE)
    assert not (tmp_path / ENGINE_DIR).exists() and qwen.models == ()


def test_the_other_sizes_download_waits_for_the_engine_and_retries_a_failed_install(
    tmp_path: Path,
) -> None:
    installs: list[Path] = []
    release = threading.Event()

    def install(engine: Path, cancel: threading.Event) -> None:
        installs.append(engine)
        if len(installs) == 1:
            release.wait(3)  # the other size's download starts meanwhile
            raise OSError("Could not install Qwen3-ASR's engine: network down")
        fake_install(engine, cancel)

    qwen = Qwen(
        tmp_path, client=mock_client(lambda r: httpx.Response(200, content=b"x")), install=install
    )
    qwen.download(SMALL)
    wait_until(lambda: installs)
    qwen.download(LARGE)
    release.set()
    wait_until(lambda: state(qwen, LARGE) == "ready" and state(qwen, SMALL) == "error")
    assert len(installs) == 2


def test_a_download_waiting_for_the_engine_can_be_cancelled(tmp_path: Path) -> None:
    installs: list[Path] = []
    release = threading.Event()

    def install(engine: Path, cancel: threading.Event) -> None:
        installs.append(engine)
        release.wait(3)
        raise OSError("Could not install Qwen3-ASR's engine: network down")

    qwen = Qwen(tmp_path, client=mock_client(lambda r: httpx.Response(200)), install=install)
    qwen.download(SMALL)
    wait_until(lambda: installs)
    qwen.download(LARGE)
    started = time.monotonic()
    qwen.remove(LARGE)  # returns without waiting for the other size's install
    assert time.monotonic() - started < 1
    release.set()
    wait_until(lambda: state(qwen, SMALL) == "error")
    assert len(installs) == 1  # the cancelled one did not try the install again
    qwen.close()


def test_the_engine_goes_with_the_last_ready_size_whatever_a_failed_one_left(
    tmp_path: Path,
) -> None:
    downloaded(tmp_path, SMALL)
    fake_install(tmp_path / ENGINE_DIR, threading.Event())
    (tmp_path / LARGE).mkdir()  # a download of the other size that failed partway
    Qwen(tmp_path).remove(SMALL)
    assert not (tmp_path / ENGINE_DIR).exists()


def test_an_engine_of_another_version_is_not_installed(tmp_path: Path) -> None:
    downloaded(tmp_path, SMALL)
    fake_install(tmp_path / ENGINE_DIR, threading.Event())
    (tmp_path / ENGINE_DIR / INSTALLED).write_text("mlx-audio==0.0.1 mlx==0.1.0\n")
    qwen = Qwen(tmp_path)
    assert qwen.engine() is None and state(qwen, SMALL) == "absent"


def test_a_failed_engine_install_is_the_download_error(tmp_path: Path) -> None:
    def install(engine: Path, cancel: threading.Event) -> None:
        raise OSError("Could not install Qwen3-ASR's engine: No solution found")

    qwen = Qwen(tmp_path, client=mock_client(lambda r: httpx.Response(200)), install=install)
    qwen.download(SMALL)
    wait_until(lambda: state(qwen, SMALL) == "error")
    error = next(s.error for s in qwen.catalogue() if s.name == SMALL)
    assert "No solution found" in (error or "")


FAKE_HELPER = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    with open(sys.argv[1], "a") as log:
        log.write(line)
    answer = {"ok": True} if request["op"] == "load" else {"text": " Hello there. "}
    print(json.dumps(answer), flush=True)
"""


@posix_helper
def test_a_transcript_is_the_helpers_text_and_choosing_the_other_size_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloaded(tmp_path, SMALL)
    downloaded(tmp_path, LARGE)
    log = tmp_path / "asked.jsonl"
    qwen = Qwen(tmp_path, engine=Path(sys.executable))
    spawned: list[subprocess.Popen[str]] = []

    def spawn() -> subprocess.Popen[str]:
        spawned.append(
            subprocess.Popen(
                [sys.executable, "-c", FAKE_HELPER, str(log)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        )
        return spawned[-1]

    monkeypatch.setattr(qwen, "_spawn", spawn)
    clip = Clip(wav_bytes(b"\x00\x00" * 16_000), "audio/wav")
    try:
        assert qwen.transcribe(clip, SMALL, "") == Transcript("Hello there.")
        assert qwen.transcribe(clip, SMALL, "") == Transcript("Hello there.")
        assert qwen.transcribe(clip, LARGE, "") == Transcript("Hello there.")
    finally:
        qwen.unload()
    asked = [json.loads(line) for line in log.read_text().splitlines()]
    loads = [Path(r["model"]).name for r in asked if r["op"] == "load"]
    assert loads == [SMALL, LARGE]  # loaded once per size, not per dictation
    assert len(spawned) == 2 and spawned[0].poll() is not None  # the other size's memory went


@posix_helper
@pytest.mark.parametrize(
    ("helper", "error"),
    [
        ("import time; time.sleep(10)", "did not answer within"),
        ("import sys\nfor _ in sys.stdin: print('[]', flush=True)", "invalid helper answer"),
    ],
)
def test_a_silent_or_garbled_helper_is_a_failure_and_its_process_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, helper: str, error: str
) -> None:
    from entune.providers.local import qwen as module

    downloaded(tmp_path, SMALL)
    qwen = Qwen(tmp_path, engine=Path(sys.executable))
    spawned: list[subprocess.Popen[str]] = []

    def spawn() -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-c", helper], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        spawned.append(process)
        return process

    monkeypatch.setattr(qwen, "_spawn", spawn)
    monkeypatch.setattr(module, "HELPER_TIMEOUT_SECONDS", 0.2)
    result = qwen.transcribe(Clip(wav_bytes(b"\x00\x00" * 16_000), "audio/wav"), SMALL, "")
    assert isinstance(result, Failure) and error in result.error
    assert spawned[0].poll() is not None and qwen._helper is None


@posix_helper
def test_the_helper_answers_over_the_pipe_and_reports_a_missing_engine(tmp_path: Path) -> None:
    # This interpreter has no mlx_audio: the helper starts, answers the load with an
    # error, and the provider turns it into a Failure instead of hanging or raising.
    downloaded(tmp_path, SMALL)
    qwen = Qwen(tmp_path, engine=Path(sys.executable))
    clip = Clip(wav_bytes(b"\x00\x00" * 48_000, sample_rate=48_000), "audio/wav")
    result = qwen.transcribe(clip, SMALL, "")
    assert isinstance(result, Failure) and "Could not load" in result.error
    assert "mlx" in result.error
    with pytest.raises(OSError, match="mlx"):
        qwen.warm(SMALL)
    qwen.remove(SMALL)  # also stops the helper
    assert qwen._helper is None


@posix_helper
def test_the_helper_keeps_stdout_for_answers(tmp_path: Path) -> None:
    # A library printing during a request must not break the one-line-per-answer pipe.
    fake = tmp_path / "mlx_audio" / "stt"
    fake.mkdir(parents=True)
    (tmp_path / "mlx_audio" / "__init__.py").write_text("")
    (fake / "__init__.py").write_text("")
    (fake / "utils.py").write_text("def load(path):\n    print('fetching', path)\n    return 1\n")
    (tmp_path / "mlx").mkdir()
    (tmp_path / "mlx" / "__init__.py").write_text("")
    (tmp_path / "mlx" / "core.py").write_text(
        "def set_cache_limit(n): pass\ndef clear_cache(): pass\n"
    )
    request = json.dumps({"op": "load", "model": "/models/x"}) + "\n"
    run = subprocess.run(
        [sys.executable, str(HELPER)],
        input=request,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(tmp_path)},
        timeout=30,
    )
    assert run.stdout.splitlines() == ['{"ok": true}']
    assert "fetching /models/x" in run.stderr


def test_the_helper_mixes_a_stereo_clip_down(tmp_path: Path) -> None:
    import wave

    import numpy as np

    stereo = np.zeros((16_000, 2), dtype=np.int16)
    stereo[:, 0] = 16_384
    path = tmp_path / "clip.wav"
    with wave.open(str(path), "wb") as clip:
        clip.setnchannels(2)
        clip.setsampwidth(2)
        clip.setframerate(16_000)
        clip.writeframes(stereo.tobytes())
    audio = qwen_helper.decode_wav(str(path), 16_000)
    assert audio.dtype == np.float32 and len(audio) == 16_000
    assert abs(float(audio[8_000]) - 0.25) < 0.001

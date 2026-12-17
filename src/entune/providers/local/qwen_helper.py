"""Runs inside the mlx-audio engine environment, not inside Entune: one JSON request per
line on stdin, one JSON answer per line on stdout. One Qwen3-ASR model is loaded at a time.

Kept free of Entune imports on purpose; Entune starts it with the engine's own Python.
The audio is decoded here from the WAV Entune writes rather than by mlx-audio's loader,
so no ffmpeg is needed, and resampled to the model's rate with SciPy, which mlx-audio
installs.
"""

import json
import sys
import wave
from contextlib import redirect_stdout
from math import gcd
from typing import Any

CACHE_BYTES = 64 * 1024 * 1024


def decode_wav(path: str, target_rate: int):  # type: ignore[no-untyped-def]
    import numpy as np

    with wave.open(path, "rb") as clip:
        channels, width, rate = clip.getnchannels(), clip.getsampwidth(), clip.getframerate()
        frames = clip.readframes(clip.getnframes())
    if width != 2:
        raise ValueError(f"{width * 8}-bit WAV; only 16-bit is supported")
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != target_rate:
        from scipy.signal import resample_poly

        common = gcd(rate, target_rate)
        samples = resample_poly(samples, target_rate // common, rate // common)
    return samples.astype(np.float32)


def main() -> None:
    model: Any = None
    mlx: Any = None
    answers = sys.stdout
    for line in sys.stdin:
        request = json.loads(line)
        answer: dict[str, object]
        try:
            # mlx-audio prints progress and warnings: stdout carries only the answers.
            with redirect_stdout(sys.stderr):
                if request["op"] == "load":
                    import mlx.core as mx
                    from mlx_audio.stt.utils import load

                    mlx = mx
                    mx.set_cache_limit(CACHE_BYTES)
                    model = load(request["model"])
                    answer = {"ok": True}
                elif request["op"] == "transcribe":
                    if model is None:
                        raise RuntimeError("model not loaded")
                    audio = decode_wav(request["path"], model.sample_rate)
                    # Greedy, the language detected; no prompt or hotwords: the speech
                    # model hears the raw speech, the dictionary is applied afterwards.
                    answer = {"text": str(model.generate(audio).text)}
                else:
                    answer = {"error": f"unknown op {request['op']}"}
        except Exception as exc:  # the answer carries it; the process stays up
            answer = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            # Weights stay loaded; temporary GPU buffers do not stay resident between
            # dictations, including when loading or inference fails.
            if mlx is not None:
                mlx.clear_cache()
        print(json.dumps(answer), file=answers, flush=True)


if __name__ == "__main__":
    main()

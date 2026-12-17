# Adding a speech-to-text provider

A provider implements the Provider protocol in
src/entune/providers/contracts.py, plus one entry in default_providers()
in providers/registry.py. Cloud adapters live in providers/cloud/;
local engines live in providers/local/. Common audio/result contracts do
not import HTTP clients or neural engines.

```python
class Provider(Protocol):
    id: str  # "assemblyai": used in settings keys and model ids
    name: str  # "AssemblyAI": shown in the UI

    @property
    def models(self) -> tuple[str, ...]: ...  # the model ids offered right now

    def transcribe(self, clip: Clip, model: str, api_key: str) -> TranscribeResult: ...
```

`Clip` carries the audio bytes, its MIME type and a filename. The result
is either `Transcript(text, words)` or `Failure(error)`. `words` is optional:
each `Word` has its text, start and end in seconds into the clip, and the
model's confidence from 0 to 1, each `None` when the provider does not give
it. Give them when the API returns them: Entune keeps them with the
transcription, moved onto the recording's own timeline. Parakeet and
AssemblyAI give them today.
Nothing from the dictionary goes to the provider: it transcribes the raw
speech, and the dictionary is applied to what comes back (see
[the dictionary file](dictionary.md)).

Fast mode needs nothing from an adapter: it cuts a dictation at pauses
and sends each piece through `transcribe` as a WAV clip of its own, up to four at
once, so an adapter may be called from several threads.

Two optional capabilities, without an adapter inheritance hierarchy:

- cloud/contracts.py defines Preconnects: `preconnect()` opens the
  connection while the clip is still being recorded.
- local/contracts.py defines Downloadable: catalogue(), download(name), remove(name),
  `warm(name)`, `unload(keep)`. A provider whose models are files on this
  machine, fetched with a button, no key. local/whisper.py (WhisperCpp,
  through pywhispercpp in-process) and local/parakeet.py (a helper process inside the
  `parakeet-mlx` engine its download installs, Apple Silicon) and local/qwen.py (the same
  pattern with the `mlx-audio` engine, two Qwen3-ASR sizes) implement it. `models`
  lists only the downloaded ones.

Shared cloud response helpers live in cloud/http.py. Local engines share
resumable downloads in local/downloads.py; FFmpeg conversion is in
entune/audio/convert.py; the caller explicitly supplies the conversion sample rate.
Parakeet's WAV decoder and resampling remain in its external helper.

Whisper's saved provider ID remains "local", even though its display name
is now Whisper.cpp. Parakeet keeps "parakeet"; model names and download
paths are unchanged. These IDs scope saved settings, history and learned
dictionaries and must not follow Python module or display-name changes.

Whisper imports its engine only when loading a model. Parakeet is available
on Apple Silicon macOS; its download installs the pinned parakeet-mlx engine
into the models folder before the weights, and a `uv tool install parakeet-mlx`
is used when there is none. The packaged
local/parakeet_helper.py is executed by that engine's Python and must
remain a real script in both the wheel and desktop bundle.

Qwen3-ASR ("qwen") is available on Apple Silicon macOS too. The first of its two
sizes downloaded installs the pinned `mlx-audio` engine into the models folder,
shared by both and removed with the last; the weights are mlx-community's 8-bit
conversions, pinned to a revision. local/qwen_helper.py runs in that engine like
Parakeet's helper, one size loaded at a time. Qwen3-ASR returns no word timings,
and nothing (no context or hotwords) is sent to it beyond the audio.

The contract, from AGENTS.md: audio in, either a transcript or the
provider's error verbatim. `failure_from_response()` formats an HTTP error
as its status line plus body. No adapter falls back to another provider,
retries silently, or guesses a model. Use the provider's synchronous or file
endpoint, never its streaming socket. If the provider keeps uploads, attempt
deletion afterwards, as the Soniox and AssemblyAI long-form paths do. Cleanup
can fail; a deletion request does not establish the provider's retention policy.

Tests use `httpx.MockTransport` to assert the request shape and the
verbatim error; see `tests/test_providers.py`.

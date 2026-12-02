# Optional local speech on CoreELEC

The maintained Kodi 21.3 Linux host originally links a speech stub returning no
provider. The keyboard alternatives patch alone cannot perform recognition.
This candidate adds a Linux provider which starts an isolated Python worker
after the user presses the keyboard's **Speech to text** button or uses Kodi's
voice action. The worker uses Vosk's C API and ALSA capture. Kodi does not load
Vosk's native libraries into its own process.

Build with `native/tests/build_ce_local_speech.py`. Its predecessor is the
complete `7c149cd6` paused-position host; the overlay retains its other archive
replacements. The older parity build entry remains useful for rebuilding that
earlier generation. Neither build authorizes installation or release.

The worker must be installed with `script.module.bobbi.platform`. Recognition
is optional. A compatible Vosk native library and language model are supplied
by the owner, outside the add-on. The official 0.3.45 armv7l wheel contains a
32-bit ARM EABI hard-float `libvosk.so`; its runtime dependencies must be present
on the target. An x64 test of this worker does not certify that target runtime.
Do not substitute a library for a different userspace architecture.

Create this explicit opt-in file in the active Kodi profile:

```text
special://profile/addon_data/script.module.bobbi.platform/voice-vosk.json
```

```json
{
  "enabled": true,
  "library": "/absolute/owner/path/libvosk.so",
  "model": "/absolute/owner/path/vosk-language-model",
  "capture_device": "explicit-ALSA-capture-device",
  "start_timeout": 8,
  "max_seconds": 15
}
```

No default capture device is selected. Missing, disabled or invalid
configuration, unavailable hardware, or a model failure leaves the keyboard
open and shows Kodi's speech-service-unavailable notification. The config path
is resolved again for each request, so a different profile does not reuse the
previous profile's config.

The keyboard's speech button appears only when this native host reports a
registered provider and an enabled current-profile configuration with readable
library/model paths and an explicit capture device. Stock hosts never set that
capability, so the button stays hidden there. Disabled or missing configuration
also hides it, and password input always hides it. Configuration checks do not
open audio; device/model runtime failures can still occur after a user request.

Audio stays in memory. The worker stops after an utterance, a start timeout, or
the configured duration. Closing the keyboard or starting another request
terminates that request's worker. Password input refuses speech. There is no
background microphone service, cloud recognizer, audio upload, transcript log,
or automatic model download in this implementation.

Vosk returns up to eight actual alternative hypotheses. Kodi filters them,
shows its own selection dialog, and writes the confirmed choice back into the
same keyboard. Cancelling the selector preserves the original text; **Done**
still controls submitting the search. A result is discarded if its keyboard
closed, its request was replaced, the user edited the input, or focus moved.

For an isolated decoder check, run the worker with `--config` and `--wav` pointing
to a legal fixed mono 16 kHz S16_LE WAV. That mode never opens ALSA and is never
passed by the native provider. It proves software recognition and its IPC
path, not physical microphone capture or a complete Kodi GUI session. The
R9 evidence records the official sample, model, native library hashes, actual
alternatives, and the separate modeled GUI-handler checks.

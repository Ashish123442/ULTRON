"""Piper TTS with the Ultron voice effects (deep, clear, lightly metallic).

Piper runs several times faster than real time on an ordinary CPU, which the
Kokoro backend cannot do on older machines. The plain Piper voice is then
reshaped with the same effect chain that was tuned by ear (``ultron_mix.py``).

Setup: ``pip install piper-tts scipy`` and download the voice with
``python -m piper.download_voices en_US-ryan-medium --download-dir <voices dir>``.
The voice lives in ``~/.openjarvis/voices``.
"""

from __future__ import annotations

import io
import logging
import os
import threading
import wave
from pathlib import Path
from typing import Any, List

from openjarvis.core.registry import TTSRegistry
from openjarvis.speech.tts import TTSBackend, TTSResult

logger = logging.getLogger(__name__)

VOICE_NAME = "en_US-ryan-medium"

# ---- Ultron effect settings (tuned by ear; higher PITCH = higher voice) ----
PITCH = 0.86
BASS = 0.55
BASS_HZ = 140
CLARITY = 0.5
SUB = 0.15
RING_MIX = 0.05
COMB_FB = 0.15
DRIVE = 1.2
SPEED = 1.005  # 0.5% faster than Piper's natural pace


def _voices_dir() -> Path:
    override = os.environ.get("ULTRON_VOICES_DIR")
    return Path(override) if override else Path.home() / ".openjarvis" / "voices"


def _import_piper() -> Any:
    try:
        from piper_tts import PiperVoice  # newer package name

        return PiperVoice
    except ImportError:
        from piper import PiperVoice

        return PiperVoice


def _synthesis_config(length_scale: float) -> Any:
    try:
        from piper_tts.config import SynthesisConfig
    except ImportError:
        from piper import SynthesisConfig
    return SynthesisConfig(length_scale=length_scale)


def apply_ultron_effects(x, sr: int):
    """Reshape a mono float32 signal into the Ultron voice."""
    import numpy as np
    from scipy.signal import butter, lfilter, resample_poly, sosfilt

    x = np.asarray(x, dtype=np.float32)
    n = int(round(PITCH * 1000))
    x = resample_poly(x, 1000, n).astype(np.float32)  # lower the pitch
    x = x + sosfilt(butter(2, BASS_HZ, "low", fs=sr, output="sos"), x) * BASS
    x = x + sosfilt(butter(2, 2500, "high", fs=sr, output="sos"), x) * CLARITY
    s = np.sign(x)
    sq = ((np.cumsum(np.diff(s, prepend=s[0]) != 0) % 2) * 2 - 1).astype(np.float32)
    x = x + sosfilt(butter(2, 180, "low", fs=sr, output="sos"), sq * np.abs(x)) * SUB
    d = int(sr * 5.5 / 1000)
    b = np.zeros(d + 1, dtype=np.float32)
    b[0] = 1
    a = np.zeros(d + 1, dtype=np.float32)
    a[0] = 1
    a[d] = -COMB_FB
    y = lfilter(b, a, x).astype(np.float32)  # metallic ring
    t = np.arange(len(y)) / sr
    x = y * (1 - RING_MIX) + y * np.sin(2 * np.pi * 65 * t) * RING_MIX
    x = np.tanh(x * DRIVE)
    return (x / (np.max(np.abs(x)) + 1e-9) * 0.9).astype(np.float32)


@TTSRegistry.register("piper_ultron")
class PiperUltronTTSBackend(TTSBackend):
    """Piper voice plus Ultron effects. Fast on CPU, no GPU needed."""

    backend_id = "piper_ultron"

    def __init__(self, *, model_path: str = "") -> None:
        self._model_path = Path(model_path) if model_path else (
            _voices_dir() / f"{VOICE_NAME}.onnx"
        )
        self._voice: Any | None = None
        self._lock = threading.RLock()

    def _ensure_voice(self) -> Any:
        with self._lock:
            if self._voice is None:
                self._voice = _import_piper().load(str(self._model_path))
            return self._voice

    def synthesize(
        self,
        text: str,
        *,
        voice_id: str = "",
        speed: float = 1.0,
        output_format: str = "wav",
    ) -> TTSResult:
        # ``voice_id`` and ``speed`` are Kokoro-tuned settings and are ignored:
        # the Ultron voice has its own fixed tuning above.
        import numpy as np

        with self._lock:
            voice = self._ensure_voice()
            cfg = _synthesis_config(1.0 / SPEED)
            parts = []
            sr = 22050
            for chunk in voice.synthesize(text, syn_config=cfg):
                sr = chunk.sample_rate
                parts.append(np.asarray(chunk.audio_float_array, dtype=np.float32))
        if not parts:
            return TTSResult(audio=b"", format="wav", voice_id="ultron",
                             metadata={"backend": "piper_ultron"})
        audio = apply_ultron_effects(np.concatenate(parts), sr)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        return TTSResult(
            audio=buf.getvalue(),
            format="wav",
            voice_id="ultron",
            sample_rate=sr,
            duration_seconds=len(audio) / sr,
            metadata={"backend": "piper_ultron"},
        )

    def available_voices(self) -> List[str]:
        return ["ultron"]

    def health(self) -> bool:
        try:
            _import_piper()
            import scipy.signal  # noqa: F401
        except Exception:
            return False
        return self._model_path.exists() and self._model_path.with_suffix(
            ".onnx.json"
        ).exists()


__all__ = ["PiperUltronTTSBackend", "apply_ultron_effects"]

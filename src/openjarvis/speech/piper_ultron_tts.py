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
import json
import logging
import os
import re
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
NOISE_SCALE = 0.667  # how much the pitch/tone varies (higher = livelier but can jump about)
NOISE_W = 0.8  # how much the rhythm varies
SENTENCE_PAUSE = 0.1  # seconds of silence between sentences
QUALITY = "medium"  # "medium" or "high" (high sounds smoother but is slower to make)

# Settings in ~/.openjarvis/voice_tuning.json override the numbers above and are re-read
# whenever the file changes, so the voice can be tuned without restarting the backend.
_TUNING_KEYS = {
    "pitch": "PITCH", "bass": "BASS", "bass_hz": "BASS_HZ", "clarity": "CLARITY", "sub": "SUB",
    "ring_mix": "RING_MIX", "comb_fb": "COMB_FB", "drive": "DRIVE", "speed": "SPEED",
    "noise_scale": "NOISE_SCALE", "noise_w": "NOISE_W", "sentence_pause": "SENTENCE_PAUSE", "quality": "QUALITY",
}
_tuning_mtime = None


def _load_tuning() -> None:
    global _tuning_mtime
    path = Path.home() / ".openjarvis" / "voice_tuning.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return
    if mtime == _tuning_mtime:
        return
    _tuning_mtime = mtime
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for key, name in _TUNING_KEYS.items():
            if key in data:
                current = globals()[name]
                globals()[name] = str(data[key]) if isinstance(current, str) else type(current)(data[key])
        logger.info("Ultron voice tuning loaded from %s", path)
    except Exception:
        logger.warning("Could not read %s", path, exc_info=True)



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
    return SynthesisConfig(
        length_scale=length_scale,
        noise_scale=NOISE_SCALE,
        noise_w_scale=NOISE_W,
        sentence_silence=SENTENCE_PAUSE,
    )


# ---- Spoken-form clean-up: symbols, units and times the voice would otherwise misread ----
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
         "fifteen sixteen seventeen eighteen nineteen").split()
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty"}


def _num_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    t, o = divmod(n, 10)
    return _TENS[t] + ("-" + _ONES[o] if o else "")


def _say_time(h: int, m: int, suffix: bool = True) -> str:
    if suffix and h == 0 and m == 0:
        return "midnight"
    if suffix and h == 12 and m == 0:
        return "noon"
    h12 = h % 12 or 12
    mer = (" AM" if h < 12 else " PM") if suffix else ""
    if m == 0:
        return _num_words(h12) + mer
    if m < 10:
        return "%s oh %s%s" % (_num_words(h12), _num_words(m), mer)
    return "%s %s%s" % (_num_words(h12), _num_words(m), mer)


_TIME_PAT = r"(?<![\d:.])(?:[01]?\d|2[0-3]):[0-5]\d(?!\d|:\d)"
_RANGE_RE = re.compile(r"(%s)\s*[-–—]\s*(%s)" % (_TIME_PAT, _TIME_PAT))
_ONE_TIME_RE = re.compile(r"((?<![\d:.])(?:[01]?\d|2[0-3])):([0-5]\d)(?!\d|:\d)(\s*[ap]\.?m\b\.?)?", re.I)
_DAYS = {"mon": "Monday", "tue": "Tuesday", "tues": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
         "thur": "Thursday", "thurs": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}
_MONTHS_FULL = {"jan": "January", "feb": "February", "mar": "March", "apr": "April", "jun": "June",
                "jul": "July", "aug": "August", "sep": "September", "sept": "September",
                "oct": "October", "nov": "November", "dec": "December"}
_UNITS = (("km/h", "kilometres per hour"), ("kph", "kilometres per hour"), ("mph", "miles per hour"),
          ("km", "kilometres"), ("kg", "kilograms"), ("cm", "centimetres"), ("mm", "millimetres"),
          ("ml", "millilitres"), ("GB", "gigabytes"), ("MB", "megabytes"), ("KB", "kilobytes"))


def _time_sub(m: "re.Match[str]") -> str:
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3):  # already has am/pm: say the number part only
        return _say_time(h, mi, suffix=False) + " " + re.sub(r"[.\s]", "", m.group(3)).upper()
    return _say_time(h, mi)


def speakable(text: str) -> str:
    """Rewrite *text* the way it should be spoken (audio only; the screen text is unchanged)."""
    s = text or ""
    s = re.sub(r"[*`#_]{1,3}", "", s)  # markdown marks
    s = re.sub(r"(?m)^\s*(?:[-•●]\s+)", "", s)  # bullet dashes
    s = re.sub(r"(-?\d+(?:[.,]\d+)?)\s*°\s*C\b", r"\1 degrees Celsius", s)
    s = re.sub(r"(-?\d+(?:[.,]\d+)?)\s*°\s*F\b", r"\1 degrees Fahrenheit", s)
    s = re.sub(r"(-?\d+(?:[.,]\d+)?)\s*°", r"\1 degrees", s)
    s = re.sub(r"(\d+(?:[.,]\d+)?)\s*%", r"\1 percent", s)
    s = re.sub(r"(?<![A-Za-z])R\s?(\d{1,3}(?:[ ,]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)", r"\1 rand", s)
    s = re.sub(r"\$\s?(\d[\d,]*(?:\.\d+)?)", r"\1 dollars", s)
    for sym, word in _UNITS:
        s = re.sub(r"(?<=\d)\s*%s\b" % re.escape(sym), " " + word, s)
    s = _RANGE_RE.sub(lambda m: _ONE_TIME_RE.sub(_time_sub, m.group(1)) + " to " + _ONE_TIME_RE.sub(_time_sub, m.group(2)), s)
    s = _ONE_TIME_RE.sub(_time_sub, s)
    s = re.sub(r"\b(%s)\.?(?=\s+\d)" % "|".join(_DAYS), lambda m: _DAYS[m.group(1).lower()], s, flags=re.I)
    s = re.sub(r"(?<=\d\s)\b(%s)\b|\b(%s)\b(?=\s+\d)" % ("|".join(_MONTHS_FULL), "|".join(_MONTHS_FULL)),
               lambda m: _MONTHS_FULL[(m.group(1) or m.group(2)).lower()], s, flags=re.I)
    s = re.sub(r"\b(Mr|Mrs|Ms|Dr|Prof)\.(?=\s+[A-Z])", lambda m: {"mr": "Mister", "mrs": "Missus", "ms": "Miss", "dr": "Doctor", "prof": "Professor"}[m.group(1).lower()], s)
    s = re.sub(r"\be\.g\.,?", "for example,", s, flags=re.I)
    s = re.sub(r"\bi\.e\.,?", "that is,", s, flags=re.I)
    s = re.sub(r"\betc\.", "et cetera.", s, flags=re.I)
    s = re.sub(r"\bvs\.?(?=\s)", "versus", s, flags=re.I)
    s = s.replace("&", " and ").replace("@", " at ").replace("+", " plus ").replace("=", " equals ")
    s = re.sub(r"\s*[→➔]\s*", " to ", s)
    s = re.sub(r"~\s*(?=\d)", "about ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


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
            want = self._model_path
            if QUALITY == "high":
                high = want.with_name(want.name.replace("-medium", "-high"))
                if high.exists():
                    want = high
            if self._voice is None or getattr(self, "_loaded_model", None) != want:
                self._voice = _import_piper().load(str(want))
                self._loaded_model = want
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
            _load_tuning()
            voice = self._ensure_voice()
            text = speakable(text)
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

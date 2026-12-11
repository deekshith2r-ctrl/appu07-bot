"""Background music for clips:
1. Checks ~/StreamClips/music/ (and ~/StreamClips/music/<type>/ like reaction/, skill/, funny/,
   reveal/, take/, tip/, story/) for user-provided tracks (.mp3, .wav, .m4a, .ogg, .flac, .aac).
2. If no custom tracks exist yet, automatically synthesizes clean, loopable, copyright-free
   ambient/lo-fi/hype backing tracks tailored to the clip's moment type using pure NumPy
   (so it works offline with zero copyright claims).
"""

import random
import wave
from pathlib import Path

import numpy as np

from .common import DATA

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"}
MUSIC_DIR = DATA / "music"

MOOD_PROFILES = {
    "hype": {
        "types": {"reaction", "skill", "funny"},
        "bpm": 118,
        "freqs": [130.81, 164.81, 196.00, 246.94],  # Cmaj7 pulse
        "pad": 0.25,
        "pulse": 0.35,
    },
    "tension": {
        "types": {"reveal", "take"},
        "bpm": 96,
        "freqs": [110.00, 130.81, 164.81, 196.00],  # Am7 suspense
        "pad": 0.35,
        "pulse": 0.22,
    },
    "chill": {
        "types": {"tip", "story"},
        "bpm": 84,
        "freqs": [146.83, 174.61, 220.00, 261.63],  # Dm7 warm lo-fi
        "pad": 0.38,
        "pulse": 0.14,
    },
}


def _mood_for(clip_type):
    t = (clip_type or "").strip().lower()
    for mood, spec in MOOD_PROFILES.items():
        if t in spec["types"]:
            return mood, spec
    return "chill", MOOD_PROFILES["chill"]


def _synth_bed(mood, spec, out_wav: Path, seconds=36.0, rate=44100):
    """Generate a smooth, seamless copyright-free synth/lo-fi bed as a stereo WAV."""
    if out_wav.exists() and out_wav.stat().st_size > 10_000:
        return out_wav
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    n = int(seconds * rate)
    t = np.arange(n, dtype=np.float32) / rate

    pad = np.zeros(n, dtype=np.float32)
    for i, f in enumerate(spec["freqs"]):
        detune = 1.0 + (0.0025 if i % 2 == 0 else -0.0025)
        pad += np.sin(2.0 * np.pi * f * t)
        pad += 0.45 * np.sin(2.0 * np.pi * (f * detune) * t)
        pad += 0.20 * np.sin(2.0 * np.pi * (f * 2.0) * t)
    pad /= max(1.0, len(spec["freqs"]) * 1.4)

    lfo = 0.78 + 0.22 * np.sin(2.0 * np.pi * 0.25 * t)
    pad *= lfo * spec["pad"]

    beat_hz = spec["bpm"] / 60.0
    beat_phase = (t * beat_hz) % 1.0
    env = np.exp(-beat_phase * 7.5)
    root = spec["freqs"][0] / 2.0
    pulse = np.sin(2.0 * np.pi * root * t) * env * spec["pulse"]

    left = pad + pulse
    right = np.roll(pad, int(0.012 * rate)) + pulse

    fade = min(int(0.5 * rate), n // 4)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        left[:fade] *= ramp
        right[:fade] *= ramp
        left[-fade:] *= ramp[::-1]
        right[-fade:] *= ramp[::-1]

    stereo = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(stereo))) or 1.0
    stereo = np.clip(stereo / peak * 0.65, -1.0, 1.0)
    pcm = (stereo * 32767.0).astype("<i2")

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return out_wav


def pick_track(clip_type, work_dir: Path, custom_path=None):
    """Return (track_path, label) for this clip."""
    if custom_path:
        p = Path(custom_path).expanduser()
        if p.exists() and p.is_file():
            return p, p.name

    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    t = (clip_type or "").strip().lower()

    # 1. Check mood/type subfolder in ~/StreamClips/music/<type>/
    if t and (MUSIC_DIR / t).is_dir():
        sub_tracks = [f for f in (MUSIC_DIR / t).iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS]
        if sub_tracks:
            chosen = random.choice(sub_tracks)
            return chosen, f"{t}/{chosen.name}"

    # 2. Check general tracks in ~/StreamClips/music/
    top_tracks = [f for f in MUSIC_DIR.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXTS]
    if top_tracks:
        chosen = random.choice(top_tracks)
        return chosen, chosen.name

    # 3. Built-in copyright-free synthesized bed matched to moment type
    mood, spec = _mood_for(t)
    bed = _synth_bed(mood, spec, work_dir / f"bg_{mood}.wav")
    return bed, f"built-in {mood} bed"

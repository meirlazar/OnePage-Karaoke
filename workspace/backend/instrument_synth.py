"""Pure-Python instrument synthesizer.

Turns Instrument Timing note data (the same JSON the browser stores per song)
into a 16-bit mono PCM WAV "bed" that FFmpeg can mix into the rendered karaoke
audio. It mirrors the browser Web Audio preview: identical instrument
definitions, drum voices, MIDI->frequency mapping, and envelope shapes, so what
the user hears in the editor is what lands in the exported video.

No third-party dependencies: numpy is optional in this project and may be
absent, so synthesis is done with the stdlib ``array``/``wave`` modules only.
"""

from __future__ import annotations

import math
import random
import wave
from array import array
from pathlib import Path

# Instrument bed sample rate. Kept below 44.1k to halve the pure-Python sample
# work; FFmpeg resamples to 44.1k when it mixes the bed into the song audio.
SR = 22050

# Mirrors INSTRUMENT_DEFS in the frontend (app.js). gain/attack/release/wave
# are matched so the rendered bed sounds like the in-browser preview.
_DEFS = {
    "bass": {"wave": "triangle", "gain": 0.9, "attack": 0.005, "release": 0.18},
    "guitar": {"wave": "sawtooth", "gain": 0.5, "attack": 0.004, "release": 0.25},
    "keyboard": {"wave": "square", "gain": 0.42, "attack": 0.008, "release": 0.30},
    "violin": {"wave": "sawtooth", "gain": 0.38, "attack": 0.08, "release": 0.20},
    "synth": {"wave": "sawtooth", "gain": 0.40, "attack": 0.01, "release": 0.20},
}
_DRUM_GAIN = 0.95
_DRUM_VOICES = {36: "kick", 38: "snare", 42: "hat", 46: "openhat", 49: "crash"}

# Safety caps so a malformed/hostile payload can't make synthesis run unbounded.
_MAX_INSTRUMENTS = 64
_MAX_NOTES_PER_INSTRUMENT = 20000

_NOISE: "array[float] | None" = None


def _noise_table() -> "array[float]":
    """One deterministic second of white noise, reused across drum hits with a
    random read offset per hit so repeated drums don't sound identical."""
    global _NOISE
    if _NOISE is None:
        rnd = random.Random(1234)
        _NOISE = array("d", [rnd.random() * 2.0 - 1.0 for _ in range(SR)])
    return _NOISE


def _midi_to_freq(m: float) -> float:
    return 440.0 * (2.0 ** ((float(m) - 69.0) / 12.0))


def _add_pitched(buf, total, start_i, dur, freq, wave_type, attack, release, peak):
    """Render one oscillator note into ``buf`` with a linear AR envelope."""
    n = int(dur * SR)
    if n <= 0:
        return
    atk = max(1, int(attack * SR))
    rel = max(1, int(release * SR))
    sus_end = max(atk, n - rel)
    inv_sr = 1.0 / SR
    floor = math.floor
    # No trig in the hot loop: every wave shape we use derives from a cheap
    # phase ramp (bass=triangle, guitar/violin/synth=sawtooth, keyboard=square).
    end = min(n, total - start_i)
    if end <= 0:
        return
    for i in range(end):
        if i < atk:
            env = i / atk
        elif i < sus_end:
            env = 1.0
        else:
            env = (n - i) / rel
            if env < 0.0:
                env = 0.0
        x = freq * (i * inv_sr)
        if wave_type == "sawtooth":
            s = 2.0 * (x - floor(x + 0.5))
        elif wave_type == "square":
            s = 1.0 if (x - floor(x)) < 0.5 else -1.0
        else:  # triangle (also the safe default)
            saw = 2.0 * (x - floor(x + 0.5))
            s = 2.0 * (saw if saw >= 0.0 else -saw) - 1.0
        buf[start_i + i] += s * env * peak


def _add_drum(buf, total, start_i, voice, amp):
    """Render one percussion hit into ``buf`` (kick = pitched sine sweep, the
    rest = enveloped noise, high-passed for hats/cymbals, plus a body tone for
    the snare)."""
    inv_sr = 1.0 / SR
    if voice == "kick":
        n = int(0.18 * SR)
        end = min(n, total - start_i)
        if end <= 0:
            return
        sin = math.sin
        two_pi = 2.0 * math.pi
        decay = math.exp(-1.0 / (0.05 * SR))
        env = 1.0
        phase = 0.0
        for i in range(end):
            t = i * inv_sr
            f = 150.0 * ((45.0 / 150.0) ** (t / 0.12 if t < 0.12 else 1.0))
            phase += two_pi * f * inv_sr
            buf[start_i + i] += sin(phase) * env * amp
            env *= decay
        return

    table = _noise_table()
    tlen = len(table)
    off = random.randint(0, tlen - 1)
    if voice == "snare":
        dur, g = 0.18, amp * 0.9
    elif voice == "crash":
        dur, g = 0.5, amp * 0.5
    elif voice == "openhat":
        dur, g = 0.22, amp * 0.5
    else:  # hat
        dur, g = 0.05, amp * 0.5
    n = int(dur * SR)
    end = min(n, total - start_i)
    if end <= 0:
        return
    highpass = voice in ("hat", "openhat", "crash")
    decay = math.exp(-1.0 / (max(1e-4, dur * 0.4) * SR))
    env = 1.0
    prev = 0.0
    for i in range(end):
        raw = table[(off + i) % tlen]
        if highpass:
            val = raw - prev  # crude 1-pole high-pass -> sizzle, not rumble
            prev = raw
        else:
            val = raw
        buf[start_i + i] += val * env * g
        env *= decay
    if voice == "snare":
        n2 = int(0.12 * SR)
        end2 = min(n2, total - start_i)
        floor = math.floor
        decay2 = math.exp(-1.0 / (0.05 * SR))
        env2 = 1.0
        for i in range(end2):
            x = 180.0 * (i * inv_sr)
            saw = 2.0 * (x - floor(x + 0.5))
            tri = 2.0 * (saw if saw >= 0.0 else -saw) - 1.0
            buf[start_i + i] += tri * env2 * amp * 0.5
            env2 *= decay2


def synthesize_bed(project: dict, duration: float, out_path: Path) -> bool:
    """Synthesize all instruments in ``project`` into a mono WAV at ``out_path``.

    Returns True only when a non-silent bed was written, so callers can cheaply
    skip mixing when there is nothing to add.
    """
    if not isinstance(project, dict):
        return False
    instruments = project.get("instruments")
    if not isinstance(instruments, list) or not instruments:
        return False
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        return False
    if duration <= 0:
        return False

    total = int(duration * SR) + SR  # +1s tail so note releases aren't clipped
    buf = array("d", bytes(8 * total))
    any_notes = False

    for inst in instruments[:_MAX_INSTRUMENTS]:
        if not isinstance(inst, dict) or inst.get("muted"):
            continue
        itype = str(inst.get("type") or "").lower()
        notes = inst.get("notes")
        if not isinstance(notes, list) or not notes:
            continue
        try:
            vol = float(inst.get("volume"))
        except (TypeError, ValueError):
            vol = 0.8
        vol = max(0.0, min(1.5, vol))
        is_drums = itype == "drums"
        d = None if is_drums else _DEFS.get(itype)
        if not is_drums and d is None:
            continue
        gain_total = (_DRUM_GAIN if is_drums else d["gain"]) * vol
        if gain_total <= 0:
            continue

        for nt in notes[:_MAX_NOTES_PER_INSTRUMENT]:
            if not isinstance(nt, dict):
                continue
            try:
                t = float(nt.get("t", 0.0))
                pitch = int(nt.get("pitch", 60))
                vel = float(nt.get("vel", 0.85))
            except (TypeError, ValueError):
                continue
            if t < 0:
                continue
            start_i = int(t * SR)
            if start_i >= total:
                continue
            peak = max(0.0001, vel * gain_total)
            if is_drums:
                voice = _DRUM_VOICES.get(pitch, "hat")
                _add_drum(buf, total, start_i, voice, peak)
            else:
                try:
                    dur = float(nt.get("dur", 0.2))
                except (TypeError, ValueError):
                    dur = 0.2
                dur = max(0.05, min(30.0, dur))
                _add_pitched(
                    buf, total, start_i, dur, _midi_to_freq(pitch),
                    d["wave"], d["attack"], d["release"], peak,
                )
            any_notes = True

    if not any_notes:
        return False

    # Peak-normalize with headroom (min/max are C-level, so no Python loop here).
    hi = max(buf)
    lo = min(buf)
    peak = hi if hi >= -lo else -lo
    if peak <= 1e-6:
        return False
    scale = (0.89 / peak) if peak > 0.89 else 1.0

    out = array("h", bytes(2 * total))
    for i, v in enumerate(buf):
        x = v * scale
        if x > 0.999:
            x = 0.999
        elif x < -0.999:
            x = -0.999
        out[i] = int(x * 32767.0)

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(out.tobytes())
    return True

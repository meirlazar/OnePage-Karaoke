"""Track Insights: audiophile-oriented analysis of a loaded song.

Everything is derived with ffmpeg/ffprobe plus numpy (no extra dependencies):

    format    -> container, codec, bitrate, sample rate, bit depth, tags, cover art
    loudness  -> EBU R128 integrated loudness, loudness range, true peak (ffmpeg ebur128)
    levels    -> sample peak, RMS, crest factor, DC offset, effective bit depth (ffmpeg astats)
    dynamics  -> DR estimate, PLR, clipping hints, streaming normalisation
    rhythm    -> BPM (onset autocorrelation), pulse clarity, tempo steadiness, onset rate
    tonality  -> musical key (Krumhansl-Kessler), Camelot / Open Key, tuning reference
    spectrum  -> brightness, roll-off, tonal balance, effective bandwidth (lossy/upsample hints)
    stereo    -> L/R correlation, width, balance, mono compatibility
    vocals    -> vocal range / tessitura and vocal-to-band level (only when stems exist)
    character -> heuristic style descriptors (tempo marking, energy, mood, master style)

Results are cached next to the audio as ``<stem>.trackinfo`` and invalidated when
the audio (or its vocal stem) changes.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from core import FFMPEG_BIN, _find_project_stems, logger

ANALYSIS_VERSION = 1
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "/usr/bin/ffprobe")
ANALYSIS_SR = 22050
MAX_ANALYSIS_SECONDS = 600
CACHE_SUFFIX = ".trackinfo"

# Analysis is CPU heavy; cap concurrent runs and de-duplicate per file.
_ANALYSIS_SLOTS = threading.BoundedSemaphore(2)
_FILE_LOCKS: dict[str, threading.Lock] = {}
_FILE_LOCKS_GUARD = threading.Lock()

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MAJOR_NAMES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
MINOR_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "G#", "A", "Bb", "B"]
# Krumhansl-Kessler key profiles (index 0 = tonic).
KK_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
KK_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]
LOSSLESS_CODECS = {"flac", "alac", "wavpack", "ape", "tta", "mlp", "truehd", "shorten", "tak"}
TONAL_BANDS = [
    ("Sub", 20, 60),
    ("Bass", 60, 250),
    ("Low-mid", 250, 500),
    ("Mid", 500, 2000),
    ("Upper-mid", 2000, 4000),
    ("Presence", 4000, 6000),
    ("Air", 6000, 11000),
]
TAG_FIELDS = [
    ("title", "Title"),
    ("artist", "Artist"),
    ("album", "Album"),
    ("album_artist", "Album artist"),
    ("date", "Date"),
    ("year", "Date"),
    ("genre", "Genre"),
    ("track", "Track"),
    ("disc", "Disc"),
    ("composer", "Composer"),
    ("lyricist", "Lyricist"),
    ("publisher", "Label"),
    ("label", "Label"),
    ("copyright", "Copyright"),
    ("isrc", "ISRC"),
    ("bpm", "BPM (tag)"),
    ("tbpm", "BPM (tag)"),
    ("initialkey", "Key (tag)"),
    ("tkey", "Key (tag)"),
    ("key", "Key (tag)"),
    ("replaygain_track_gain", "ReplayGain track"),
    ("replaygain_album_gain", "ReplayGain album"),
    ("language", "Language"),
    ("encoder", "Encoder"),
    ("encoded_by", "Encoded by"),
    ("comment", "Comment"),
]
STREAMING_TARGETS = [
    ("Spotify", -14.0, True),
    ("YouTube", -14.0, False),
    ("Tidal", -14.0, True),
    ("Amazon Music", -14.0, True),
    ("Apple Music", -16.0, True),
]


# ---------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------


def _finite(value, digits: int | None = None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits) if digits is not None else number


def _int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _clean_json(obj):
    """Convert numpy scalars and drop NaN/inf so the payload is strict JSON."""
    if isinstance(obj, dict):
        return {str(key): _clean_json(val) for key, val in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_json(val) for val in obj]
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, int):
        return obj
    try:
        import numpy as np

        if isinstance(obj, np.bool_):
            return bool(obj)
        if isinstance(obj, np.integer):
            return int(obj)
    except ImportError:
        pass
    return _finite(obj)


def _run(cmd: list[str], timeout: int, binary: bool = False):
    kwargs = {} if binary else {"text": True, "encoding": "utf-8", "errors": "replace"}
    try:
        return subprocess.run(
            cmd, capture_output=True, timeout=timeout, check=False, **kwargs
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required binary not found: {cmd[0]}") from exc


def _stderr_tail(res) -> str:
    err = res.stderr
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return str(err or "").strip()[-300:]


def _note_name(midi: float) -> str:
    m = int(round(midi))
    return f"{NOTE_NAMES[m % 12]}{m // 12 - 1}"


def _frame(x, n_fft: int, hop: int):
    """Strided (read-only) frame view of a 1-D float32 signal."""
    import numpy as np

    x = np.ascontiguousarray(x, dtype=np.float32)
    if x.size < n_fft:
        x = np.pad(x, (0, n_fft - x.size))
    count = 1 + (x.size - n_fft) // hop
    stride = x.strides[0]
    return np.lib.stride_tricks.as_strided(
        x, shape=(count, n_fft), strides=(stride * hop, stride), writeable=False
    )


def _decode_pcm(path: Path, sr: int, channels: int, start: float = 0.0, duration: float | None = None):
    """Decode the first audio stream to float32 PCM shaped (samples, channels)."""
    import numpy as np

    cmd = [FFMPEG_BIN, "-nostdin", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-map", "0:a:0", "-ac", str(channels), "-ar", str(sr), "-f", "f32le", "pipe:1"]
    res = _run(cmd, 600, binary=True)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"ffmpeg decode failed: {_stderr_tail(res)}")
    data = np.frombuffer(res.stdout, dtype=np.float32)
    usable = (data.size // channels) * channels
    return np.nan_to_num(data[:usable]).reshape(-1, channels)


# ---------------------------------------------------------------
# Format & metadata (ffprobe)
# ---------------------------------------------------------------


def _probe(path: Path) -> dict:
    res = _run(
        [FFPROBE_BIN, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        60,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {_stderr_tail(res)}")
    return json.loads(res.stdout or "{}")


def _format_section(probe: dict, path: Path) -> dict:
    fmt = probe.get("format") or {}
    streams = probe.get("streams") or []
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio is None:
        raise RuntimeError("No audio stream found in this file.")

    def _is_art(stream: dict) -> bool:
        return bool((stream.get("disposition") or {}).get("attached_pic"))

    codec = str(audio.get("codec_name") or "").lower()
    sample_rate = _int(audio.get("sample_rate"))
    bits = _int(audio.get("bits_per_raw_sample")) or _int(audio.get("bits_per_sample"))
    duration = _finite(audio.get("duration")) or _finite(fmt.get("duration")) or 0.0
    size = _int(fmt.get("size")) or path.stat().st_size
    stream_kbps = _int(audio.get("bit_rate")) / 1000 or None
    lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_")

    raw_tags: dict[str, str] = {}
    for source in (fmt.get("tags") or {}, audio.get("tags") or {}):
        for key, val in source.items():
            raw_tags.setdefault(str(key).lower(), str(val).strip())
    tags: dict[str, str] = {}
    for key, label in TAG_FIELDS:
        val = raw_tags.get(key, "")
        if val and label not in tags:
            tags[label] = val[:300]

    return {
        "file_name": path.name,
        "file_size_mb": round(size / (1024 * 1024), 2),
        "container": str(fmt.get("format_long_name") or fmt.get("format_name") or ""),
        "codec": codec,
        "codec_long": str(audio.get("codec_long_name") or ""),
        "codec_profile": str(audio.get("profile") or ""),
        "lossless": lossless,
        "sample_rate": sample_rate,
        "channels": _int(audio.get("channels")),
        "channel_layout": str(audio.get("channel_layout") or ""),
        "bit_depth": bits or None,
        "sample_format": str(audio.get("sample_fmt") or ""),
        "bitrate_kbps": round(stream_kbps, 1) if stream_kbps else None,
        "avg_bitrate_kbps": round(size * 8 / duration / 1000, 1) if duration else None,
        "duration": round(duration, 3),
        "hi_res": bool(sample_rate > 48000 or (lossless and bits > 16)),
        "has_cover_art": any(s.get("codec_type") == "video" and _is_art(s) for s in streams),
        "has_video": any(s.get("codec_type") == "video" and not _is_art(s) for s in streams),
        "tags": tags,
    }


# ---------------------------------------------------------------
# Loudness & levels (ffmpeg ebur128 + astats)
# ---------------------------------------------------------------


def _ffmpeg_levels(path: Path) -> dict:
    base = [FFMPEG_BIN, "-nostdin", "-hide_banner", "-nostats", "-i", str(path), "-map", "0:a:0"]
    tail = ["-f", "null", "-"]
    res = _run(base + ["-af", "astats,ebur128=peak=true:framelog=verbose"] + tail, 900)
    if res.returncode != 0:
        # Older ffmpeg builds lack ``framelog``; the per-frame log is just noisier.
        res = _run(base + ["-af", "astats,ebur128=peak=true"] + tail, 900)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg loudness scan failed: {_stderr_tail(res)}")
    err = res.stderr or ""

    summary = err[err.rfind("Summary:"):] if "Summary:" in err else ""

    def grab(pattern: str):
        match = re.search(pattern, summary)
        return _finite(match.group(1)) if match else None

    num = r"(-?inf|-?\d+(?:\.\d+)?)"
    loudness = {
        "integrated_lufs": grab(rf"I:\s*{num}\s*LUFS"),
        "lra_lu": grab(rf"LRA:\s*{num}\s*LU\b"),
        "lra_low_lufs": grab(rf"LRA low:\s*{num}"),
        "lra_high_lufs": grab(rf"LRA high:\s*{num}"),
        "true_peak_dbtp": grab(rf"True peak:\s*Peak:\s*{num}"),
    }

    overall: dict[str, str] = {}
    channels: list[dict[str, str]] = []
    current = None
    for line in err.splitlines():
        match = re.match(r"\[Parsed_astats_\d+ @ [^\]]+\]\s*(.*)$", line)
        if not match:
            continue
        body = match.group(1).strip()
        if body.startswith("Channel:"):
            current = {}
            channels.append(current)
            continue
        if body == "Overall":
            current = overall
            continue
        if current is not None and ":" in body:
            key, val = body.split(":", 1)
            current[key.strip().lower()] = val.strip()

    crest_values = [_finite(ch.get("crest factor")) for ch in channels]
    crest_values = [c for c in crest_values if c and c > 0]
    crest_db = 20 * math.log10(sum(crest_values) / len(crest_values)) if crest_values else None
    bit_depth_raw = overall.get("bit depth", "")
    effective_bits = _int(bit_depth_raw.split("/")[0]) if bit_depth_raw else 0
    dc = _finite(overall.get("dc offset"))

    levels = {
        "sample_peak_dbfs": _finite(overall.get("peak level db"), 2),
        "rms_dbfs": _finite(overall.get("rms level db"), 2),
        "rms_peak_dbfs": _finite(overall.get("rms peak db"), 2),
        "crest_factor_db": _finite(crest_db, 2),
        "dc_offset_pct": _finite(dc * 100, 4) if dc is not None else None,
        "peak_count": _int(overall.get("peak count")),
        "flat_factor": _finite(overall.get("flat factor"), 2),
        "noise_floor_dbfs": _finite(overall.get("noise floor db"), 1),
        "effective_bits": effective_bits or None,
    }
    return {"loudness": loudness, "levels": levels}


# ---------------------------------------------------------------
# Signal-domain analysis (numpy)
# ---------------------------------------------------------------


def _dynamics_and_timeline(stereo, sr: int) -> dict:
    import numpy as np

    mono = stereo.mean(axis=1)
    duration = mono.size / sr

    # Leading / trailing silence (50 ms RMS windows below -60 dBFS).
    win = max(1, int(sr * 0.05))
    count = mono.size // win
    silence = {"leading_s": 0.0, "trailing_s": 0.0}
    if count:
        rms = np.sqrt(np.mean(mono[: count * win].reshape(count, win) ** 2, axis=1))
        loud = np.nonzero(rms > 10 ** (-60 / 20))[0]
        if loud.size:
            silence = {
                "leading_s": round(loud[0] * win / sr, 2),
                "trailing_s": round(max(0.0, duration - (loud[-1] + 1) * win / sr), 2),
            }
        else:
            silence = {"leading_s": round(duration, 2), "trailing_s": 0.0}

    # Loudness timeline (~200 points of short-term RMS).
    step = max(int(sr * 0.5), int(math.ceil(mono.size / 200)))
    points = mono.size // step
    timeline = []
    if points:
        blocks = mono[: points * step].reshape(points, step)
        block_rms = np.sqrt(np.mean(blocks.astype(np.float64) ** 2, axis=1))
        timeline = np.round(np.maximum(20 * np.log10(block_rms + 1e-12), -60), 1).tolist()

    # Pleasurize-Music-style DR estimate: 3 s blocks, 2nd-highest peak vs loudest 20% RMS.
    block = sr * 3
    dr_values = []
    for ch in range(stereo.shape[1]):
        sig = stereo[:, ch]
        n_blocks = sig.size // block
        if n_blocks < 1:
            continue
        blk = sig[: n_blocks * block].reshape(n_blocks, block).astype(np.float64)
        blk_rms = np.sqrt(2 * np.mean(blk**2, axis=1))
        blk_peak = np.sort(np.max(np.abs(blk), axis=1))[::-1]
        peak2 = blk_peak[1] if blk_peak.size > 1 else blk_peak[0]
        top = np.sort(blk_rms)[::-1][: max(1, int(round(n_blocks * 0.2)))]
        rms_top = math.sqrt(float(np.mean(top**2)))
        if rms_top > 0 and peak2 > 0:
            dr_values.append(20 * math.log10(peak2 / rms_top))
    dr = round(sum(dr_values) / len(dr_values)) if dr_values else None

    return {
        "silence": silence,
        "timeline": {"step_s": round(step / sr, 3), "rms_db": timeline},
        "dr_estimate": dr,
    }


def _stereo_section(stereo, source_channels: int) -> dict:
    import numpy as np

    if source_channels < 2 or stereo.shape[1] < 2:
        return {"mode": "Mono", "correlation": 1.0, "width_pct": 0.0, "balance_db": 0.0}
    left = stereo[:, 0].astype(np.float64)
    right = stereo[:, 1].astype(np.float64)
    el, er = float(np.sum(left**2)), float(np.sum(right**2))
    if el <= 0 and er <= 0:
        return {"mode": "Silent", "correlation": None, "width_pct": None, "balance_db": None}
    corr = float(np.sum(left * right) / math.sqrt(max(el * er, 1e-20)))
    mid = (left + right) / 2
    side = (left - right) / 2
    e_mid, e_side = float(np.sum(mid**2)), float(np.sum(side**2))
    width = 100 * math.sqrt(e_side / e_mid) if e_mid > 0 else None
    balance = 10 * math.log10(max(el, 1e-20) / max(er, 1e-20))

    # Worst short-term correlation (5th percentile of 1 s blocks) flags phase problems.
    block = ANALYSIS_SR
    n_blocks = left.size // block
    worst = None
    if n_blocks >= 3:
        lb = left[: n_blocks * block].reshape(n_blocks, block)
        rb = right[: n_blocks * block].reshape(n_blocks, block)
        num = np.sum(lb * rb, axis=1)
        den = np.sqrt(np.sum(lb**2, axis=1) * np.sum(rb**2, axis=1))
        valid = den > 1e-9
        if valid.any():
            worst = float(np.percentile(num[valid] / den[valid], 5))

    if e_side < e_mid * 1e-5:
        mode = "Dual mono (L = R)"
    elif corr < 0:
        mode = "Out of phase"
    elif width is not None and width < 15:
        mode = "Narrow stereo"
    elif width is not None and width < 45:
        mode = "Normal stereo"
    else:
        mode = "Wide stereo"
    if corr >= 0.5:
        mono_compat = "Good"
    elif corr >= 0.2:
        mono_compat = "Fair"
    elif corr >= 0:
        mono_compat = "Weak"
    else:
        mono_compat = "Poor (phase cancellation)"
    return {
        "mode": mode,
        "correlation": round(corr, 3),
        "worst_correlation": round(worst, 3) if worst is not None else None,
        "width_pct": round(width, 1) if width is not None else None,
        "balance_db": round(balance, 2),
        "mono_compatibility": mono_compat,
    }


def _onset_envelope(mono, sr: int):
    import numpy as np

    n_fft, hop, n_bands = 1024, 256, 40
    freqs = np.fft.rfftfreq(n_fft, 1 / sr)
    edges = np.geomspace(30, min(8000, sr / 2 * 0.95), n_bands + 1)
    band_idx = np.digitize(freqs, edges) - 1
    valid = (band_idx >= 0) & (band_idx < n_bands)
    mapper = np.zeros((freqs.size, n_bands), dtype=np.float32)
    mapper[np.nonzero(valid)[0], band_idx[valid]] = 1.0
    window = np.hanning(n_fft).astype(np.float32)

    frames = _frame(mono, n_fft, hop)
    rows = []
    for i in range(0, frames.shape[0], 1024):
        mag = np.abs(np.fft.rfft(frames[i : i + 1024] * window, axis=1)).astype(np.float32)
        rows.append(10 * np.log10((mag**2) @ mapper + 1e-10))
    band_db = np.concatenate(rows)
    band_db = np.maximum(band_db, band_db.max() - 80)
    flux = np.concatenate([[0.0], np.maximum(0, np.diff(band_db, axis=0)).mean(axis=1)])

    fps = sr / hop
    k = int(fps * 0.5) | 1
    trend = np.convolve(flux, np.ones(k) / k, mode="same")
    return np.maximum(0.0, flux - trend).astype(np.float64), fps


def _acf_tempo(env, fps: float, lo: float, hi: float, center: float):
    import numpy as np

    n = env.size
    if n < fps * 6 or hi <= lo:
        return None
    x = env - env.mean()
    nfft = 1 << int(math.ceil(math.log2(2 * n)))
    spec = np.fft.rfft(x, nfft)
    acf = np.fft.irfft(spec * np.conj(spec), nfft)[:n]
    if acf[0] <= 0:
        return None
    acf = acf / acf[0]
    lag_axis = np.arange(n)
    bpms = np.arange(lo, hi, 0.05)
    lags = 60.0 * fps / bpms
    score = np.zeros_like(bpms)
    # Harmonic comb: a real beat period also shows peaks at 2x, 3x, 4x the lag.
    for mult, weight in ((1, 1.0), (2, 0.5), (3, 0.33), (4, 0.25)):
        lk = lags * mult
        ok = lk < n - 1
        score[ok] += weight * np.interp(lk[ok], lag_axis, acf)
    prior = np.exp(-0.5 * (np.log2(bpms / center) / 0.9) ** 2)
    best = int(np.argmax(score * prior))
    return {
        "bpm": float(bpms[best]),
        "pulse": float(np.interp(lags[best], lag_axis, acf)),
    }


def _rhythm_section(mono, sr: int) -> dict | None:
    import numpy as np

    env, fps = _onset_envelope(mono, sr)
    result = _acf_tempo(env, fps, 55, 215, 120)
    if not result:
        return None
    bpm = result["bpm"]

    local = []
    win, hop = int(30 * fps), int(15 * fps)
    for start in range(0, env.size - win + 1, hop):
        seg = _acf_tempo(env[start : start + win], fps, bpm * 0.94, bpm * 1.06, bpm)
        if seg:
            local.append(seg["bpm"])
    drift = float(np.std(local)) if len(local) >= 2 else None
    if drift is None:
        steadiness = "Unknown (track too short)"
    elif drift < 0.35:
        steadiness = "Rock steady (grid / click)"
    elif drift < 1.0:
        steadiness = "Steady"
    elif drift < 3.0:
        steadiness = "Natural drift (live feel)"
    else:
        steadiness = "Variable tempo"

    # Onset density: local maxima above an adaptive threshold, >= 100 ms apart.
    thr = env.mean() + 0.5 * env.std()
    cand = np.nonzero((env[1:-1] > env[:-2]) & (env[1:-1] >= env[2:]) & (env[1:-1] > thr))[0] + 1
    min_gap = int(fps * 0.1)
    onsets, last = 0, -min_gap
    for idx in cand:
        if idx - last >= min_gap:
            onsets += 1
            last = idx
    seconds = env.size / fps

    pulse = result["pulse"]
    if pulse >= 0.35:
        clarity = "Strong"
    elif pulse >= 0.18:
        clarity = "Moderate"
    else:
        clarity = "Weak"
    rounded = round(bpm) if abs(bpm - round(bpm)) < 0.15 else round(bpm, 1)
    return {
        "bpm": rounded,
        "bpm_precise": round(bpm, 2),
        "half_time": round(bpm / 2, 1),
        "double_time": round(bpm * 2, 1),
        "pulse_clarity": round(pulse, 3),
        "pulse_label": clarity,
        "tempo_drift_bpm": round(drift, 2) if drift is not None else None,
        "steadiness": steadiness,
        "onsets_per_sec": round(onsets / seconds, 2) if seconds else None,
    }


def _camelot(tonic: int, mode: str) -> tuple[int, str]:
    major_pc = tonic if mode == "major" else (tonic + 3) % 12
    number = (7 * major_pc + 8) % 12 or 12
    return number, ("B" if mode == "major" else "A")


def _key_label(tonic: int, mode: str) -> str:
    return f"{(MAJOR_NAMES if mode == 'major' else MINOR_NAMES)[tonic]} {mode}"


def _tonal_section(mono, sr: int) -> dict:
    import numpy as np

    n_fft, hop = 8192, 2048
    freqs = np.fft.rfftfreq(n_fft, 1 / sr)
    window = np.hanning(n_fft).astype(np.float32)
    chroma_sel = (freqs >= 80) & (freqs <= 5000)
    t_lo = int(np.searchsorted(freqs, 100))
    t_hi = int(np.searchsorted(freqs, 2000))
    band_masks = [(freqs >= lo) & (freqs < hi) for _, lo, hi in TONAL_BANDS]
    audible = freqs >= 20

    chroma_acc = np.zeros(int(chroma_sel.sum()))
    band_power = np.zeros(len(TONAL_BANDS))
    total_power = 0.0
    centroids, rolloffs = [], []
    tune_c = tune_s = tune_w = 0.0

    frames = _frame(mono, n_fft, hop)
    gate = 10 ** (-55 / 20)
    for i in range(0, frames.shape[0], 96):
        blk = frames[i : i + 96]
        keep = np.sqrt(np.mean(blk.astype(np.float64) ** 2, axis=1)) > gate
        if not keep.any():
            continue
        mag = np.abs(np.fft.rfft(blk[keep] * window, axis=1))
        power = mag**2

        mag_sum = mag.sum(axis=1) + 1e-12
        centroids.append((mag * freqs).sum(axis=1) / mag_sum)
        cum = np.cumsum(power, axis=1)
        rolloffs.append(freqs[np.argmax(cum >= 0.85 * cum[:, -1:], axis=1)])
        for b, mask in enumerate(band_masks):
            band_power[b] += float(power[:, mask].sum())
        total_power += float(power[:, audible].sum())

        sub = mag[:, chroma_sel]
        chroma_acc += np.log1p(100 * sub / (sub.max(axis=1, keepdims=True) + 1e-9)).sum(axis=0)

        # Tuning: parabolic-interpolated spectral peaks, circular mean of cent offsets.
        seg = mag[:, t_lo - 1 : t_hi + 1]
        lg = np.log(seg + 1e-9)
        a, b, c = lg[:, :-2], lg[:, 1:-1], lg[:, 2:]
        centre = seg[:, 1:-1]
        peaks = (b > a) & (b >= c) & (centre > 0.1 * seg.max(axis=1, keepdims=True))
        if peaks.any():
            denom = a - 2 * b + c
            safe = np.where(np.abs(denom) > 1e-12, denom, 1.0)
            offset = np.where(np.abs(denom) > 1e-12, 0.5 * (a - c) / safe, 0.0)
            bins = np.arange(t_lo, t_hi)[None, :] + offset
            cents = 1200 * np.log2(bins[peaks] * sr / n_fft / 440.0)
            dev = cents - 100 * np.round(cents / 100)
            weight = centre[peaks]
            angle = 2 * np.pi * dev / 100
            tune_c += float(np.sum(weight * np.cos(angle)))
            tune_s += float(np.sum(weight * np.sin(angle)))
            tune_w += float(np.sum(weight))

    if not centroids:
        raise RuntimeError("Track is effectively silent; no tonal content to analyse.")

    # Tuning reference.
    tuning_cents = math.atan2(tune_s, tune_c) * 100 / (2 * math.pi) if tune_w else 0.0
    tuning_strength = math.hypot(tune_c, tune_s) / tune_w if tune_w else 0.0
    a4 = 440.0 * 2 ** (tuning_cents / 1200)
    tuning_note = ""
    if abs(a4 - 432.0) < 1.5:
        tuning_note = "Close to 432 Hz tuning"
    elif abs(tuning_cents) <= 5:
        tuning_note = "Standard concert pitch"
    elif tuning_strength < 0.15:
        tuning_note = "Unclear (weak tonal peaks)"
    else:
        tuning_note = "Off standard pitch (vintage tape / varispeed / alt tuning)"

    # Tuning-aware chroma with soft (25-cent) pitch-class assignment.
    sel_freqs = freqs[chroma_sel]
    midi = 69 + 12 * np.log2(sel_freqs / a4)
    nearest = np.round(midi)
    weight = np.exp(-0.5 * ((midi - nearest) / 0.25) ** 2)
    chroma = np.bincount((nearest.astype(int) % 12), weights=chroma_acc * weight, minlength=12)

    scores = []
    for mode, profile in (("major", KK_MAJOR), ("minor", KK_MINOR)):
        prof = np.array(profile)
        for tonic in range(12):
            r = float(np.corrcoef(chroma, np.roll(prof, tonic))[0, 1])
            scores.append((r if math.isfinite(r) else -1.0, tonic, mode))
    scores.sort(reverse=True)
    best_r, tonic, mode = scores[0]
    margin = best_r - scores[1][0]
    if best_r >= 0.75 and margin >= 0.04:
        confidence = "High"
    elif best_r >= 0.6:
        confidence = "Medium"
    else:
        confidence = "Low"

    cam_num, cam_letter = _camelot(tonic, mode)
    open_key = f"{(cam_num - 8) % 12 + 1}{'d' if mode == 'major' else 'm'}"
    other = "A" if cam_letter == "B" else "B"
    compatible = [
        f"{cam_num}{other}",
        f"{(cam_num - 2) % 12 + 1}{cam_letter}",
        f"{cam_num % 12 + 1}{cam_letter}",
    ]
    relative_tonic = (tonic + 9) % 12 if mode == "major" else (tonic + 3) % 12
    relative_mode = "minor" if mode == "major" else "major"
    chroma_norm = chroma / chroma.max() if chroma.max() > 0 else chroma

    # Spectrum descriptors.
    centroid = float(np.median(np.concatenate(centroids)))
    rolloff = float(np.median(np.concatenate(rolloffs)))
    if centroid < 1200:
        brightness = "Dark"
    elif centroid < 2000:
        brightness = "Warm"
    elif centroid < 3000:
        brightness = "Balanced"
    elif centroid < 4000:
        brightness = "Bright"
    else:
        brightness = "Very bright"
    bands = []
    for (name, lo, hi), energy in zip(TONAL_BANDS, band_power):
        share = energy / total_power if total_power > 0 else 0.0
        bands.append(
            {
                "name": name,
                "range": f"{lo}-{hi} Hz" if hi < 1000 else f"{lo / 1000:g}-{hi / 1000:g} kHz" if lo >= 1000 else f"{lo} Hz-{hi / 1000:g} kHz",
                "share_pct": round(100 * share, 2),
                "db": round(10 * math.log10(share), 1) if share > 0 else None,
            }
        )

    return {
        "key": {
            "tonic": MAJOR_NAMES[tonic] if mode == "major" else MINOR_NAMES[tonic],
            "mode": mode,
            "label": _key_label(tonic, mode),
            "short": f"{(MAJOR_NAMES if mode == 'major' else MINOR_NAMES)[tonic]}{'' if mode == 'major' else 'm'}",
            "camelot": f"{cam_num}{cam_letter}",
            "open_key": open_key,
            "compatible_camelot": compatible,
            "relative": _key_label(relative_tonic, relative_mode),
            "confidence": confidence,
            "correlation": round(best_r, 3),
            "alternatives": [
                {"label": _key_label(t, m), "correlation": round(r, 3)} for r, t, m in scores[1:4]
            ],
            "chroma": [round(float(v), 3) for v in chroma_norm],
            "chroma_labels": NOTE_NAMES,
        },
        "tuning": {
            "a4_hz": round(a4, 1),
            "offset_cents": round(tuning_cents, 1),
            "strength": round(tuning_strength, 3),
            "note": tuning_note,
        },
        "spectrum": {
            "centroid_hz": round(centroid),
            "rolloff_hz": round(rolloff),
            "brightness": brightness,
            "bands": bands,
        },
    }


def _bandwidth_section(path: Path, sample_rate: int, duration: float, lossless: bool) -> dict | None:
    import numpy as np

    sr = min(sample_rate or 44100, 192000)
    excerpt = 30.0
    start = max(0.0, duration / 2 - excerpt / 2) if duration > excerpt else 0.0
    x = _decode_pcm(path, sr, 1, start, excerpt)[:, 0]
    n_fft = 8192 if sr <= 48000 else 16384
    if x.size < n_fft:
        return None
    window = np.hanning(n_fft).astype(np.float32)
    frames = _frame(x, n_fft, n_fft // 2)
    psd = np.zeros(n_fft // 2 + 1)
    for i in range(0, frames.shape[0], 64):
        psd += np.sum(np.abs(np.fft.rfft(frames[i : i + 64] * window, axis=1)) ** 2, axis=0)
    psd /= frames.shape[0]
    freqs = np.fft.rfftfreq(n_fft, 1 / sr)
    bin_hz = sr / n_fft
    k = max(3, int(200 / bin_hz))
    db = 10 * np.log10(psd + 1e-20)
    kernel = np.ones(k)
    smooth = np.convolve(db, kernel, mode="same") / np.convolve(np.ones_like(db), kernel, mode="same")
    nyquist = sr / 2

    # Compare the level just below Nyquist with the musical band. Only a large drop
    # (> 20 dB) means the spectrum actually stops somewhere; otherwise it is full band.
    top = (freqs >= nyquist * 0.96) & (freqs <= nyquist * 0.995)
    ref = (freqs >= 1000) & (freqs <= min(8000, nyquist * 0.4))
    if not top.any() or not ref.any():
        return None
    floor = float(np.median(smooth[top]))
    drop = float(np.median(smooth[ref])) - floor
    cutoff = nyquist
    if drop > 20:
        above = np.nonzero((smooth > floor + 15) & (freqs >= 1000))[0]
        if above.size:
            cutoff = float(freqs[above[-1]])

    # A steep cliff (> 25 dB within ~1.5 kHz) is the signature of an encoder low-pass.
    ci = int(np.searchsorted(freqs, cutoff))
    lo_i = int(np.searchsorted(freqs, max(1000.0, cutoff - 1000)))
    hi_i = min(freqs.size - 1, int(np.searchsorted(freqs, cutoff + 500)))
    sharp = bool(ci < freqs.size - 1 and smooth[lo_i] - smooth[hi_i] > 25)

    if sr > 48000 and cutoff <= 24500:
        verdict = "No content above ~24 kHz: likely upsampled from a 44.1/48 kHz source"
    elif cutoff >= min(nyquist * 0.9, 19500):
        verdict = "Full bandwidth"
    elif lossless and cutoff < 19500 and sharp:
        verdict = "Sharp cut-off: possibly transcoded from a lossy source (MP3/AAC)"
    elif not lossless and sharp:
        verdict = "Encoder low-pass (normal for lossy formats)"
    elif cutoff < 16000:
        verdict = "Limited high-frequency content"
    else:
        verdict = "Natural high-frequency roll-off"
    return {
        "cutoff_hz": round(cutoff),
        "nyquist_hz": round(nyquist),
        "sharp_cutoff": sharp,
        "verdict": verdict,
        "excerpt": f"{start:.0f}-{start + excerpt:.0f}s",
    }


def _vocal_range(vocals, sr: int) -> dict | None:
    """YIN pitch tracking on the isolated vocal stem."""
    import numpy as np

    width, hop = 1024, 320
    tau_min, tau_max = int(sr / 1000), int(sr / 70)
    wp = width - tau_max
    frames = _frame(vocals, width, hop)
    rms = np.sqrt(np.mean(frames[:, :wp].astype(np.float64) ** 2, axis=1))
    if not rms.size or rms.max() <= 0:
        return None
    voiced_idx = np.nonzero(rms > max(rms.max() * 10 ** (-35 / 20), 1e-4))[0]
    nfft = 2048
    taus = np.arange(tau_max + 1)
    midi_values = []
    for i in range(0, voiced_idx.size, 512):
        f = frames[voiced_idx[i : i + 512]].astype(np.float64)
        rows = np.arange(f.shape[0])
        corr = np.fft.irfft(
            np.conj(np.fft.rfft(f[:, :wp], nfft)) * np.fft.rfft(f, nfft), nfft
        )[:, : tau_max + 1]
        cs = np.concatenate([np.zeros((f.shape[0], 1)), np.cumsum(f**2, axis=1)], axis=1)
        diff = cs[:, wp : wp + 1] + (cs[:, taus + wp] - cs[:, taus]) - 2 * corr
        diff[:, 0] = 0.0
        cmnd = np.ones_like(diff)
        running = np.cumsum(diff[:, 1:], axis=1)
        cmnd[:, 1:] = diff[:, 1:] * taus[1:] / np.maximum(running, 1e-12)
        sub = cmnd[:, tau_min:]
        below = sub < 0.15
        has = below.any(axis=1)
        pos = np.argmax(below, axis=1)
        last = sub.shape[1] - 1
        for _ in range(24):
            nxt = np.minimum(pos + 1, last)
            pos = np.where(sub[rows, nxt] < sub[rows, pos], nxt, pos)
        left = sub[rows, np.maximum(pos - 1, 0)]
        mid = sub[rows, pos]
        right = sub[rows, np.minimum(pos + 1, last)]
        denom = left - 2 * mid + right
        shift = np.where(np.abs(denom) > 1e-12, 0.5 * (left - right) / np.where(np.abs(denom) > 1e-12, denom, 1.0), 0.0)
        tau = pos + tau_min + np.clip(shift, -1, 1)
        f0 = sr / np.maximum(tau, 1.0)
        ok = has & (mid < 0.15) & (f0 >= 70) & (f0 <= 1000)
        if ok.any():
            midi_values.append(69 + 12 * np.log2(f0[ok] / 440.0))
    if not midi_values:
        return None
    midi = np.concatenate(midi_values)
    if midi.size < 50:
        return None
    low, high = np.percentile(midi, [3, 97])
    tess_lo, tess_hi = np.percentile(midi, [25, 75])
    span = int(round(high) - round(low))
    return {
        "lowest": _note_name(low),
        "highest": _note_name(high),
        "lowest_hz": round(440 * 2 ** ((round(low) - 69) / 12), 1),
        "highest_hz": round(440 * 2 ** ((round(high) - 69) / 12), 1),
        "span_semitones": span,
        "span_label": f"{span // 12} oct + {span % 12} st" if span >= 12 else f"{span} semitones",
        "tessitura": f"{_note_name(tess_lo)}-{_note_name(tess_hi)}",
        "median_note": _note_name(float(np.median(midi))),
        "voiced_seconds": round(midi.size * hop / sr, 1),
    }


def _vocal_section(stems_dir: Path | None) -> dict | None:
    import numpy as np

    if not stems_dir:
        return None
    vocals_path = stems_dir / "vocals.wav"
    if not vocals_path.is_file():
        return None
    sr = 16000
    vocals = _decode_pcm(vocals_path, sr, 1, duration=MAX_ANALYSIS_SECONDS)[:, 0]
    result = _vocal_range(vocals, sr) or {}
    band_path = stems_dir / "no_vocals.wav"
    if band_path.is_file():
        band = _decode_pcm(band_path, 8000, 1, duration=MAX_ANALYSIS_SECONDS)[:, 0]
        v_rms = math.sqrt(float(np.mean(vocals.astype(np.float64) ** 2))) if vocals.size else 0.0
        b_rms = math.sqrt(float(np.mean(band.astype(np.float64) ** 2))) if band.size else 0.0
        if v_rms > 0 and b_rms > 0:
            result["vocal_to_band_db"] = round(20 * math.log10(v_rms / b_rms), 1)
    return result or None


# ---------------------------------------------------------------
# Character / style heuristics
# ---------------------------------------------------------------


def _tempo_marking(bpm: float) -> str:
    for limit, name in (
        (60, "Largo"),
        (66, "Larghetto"),
        (76, "Adagio"),
        (108, "Andante"),
        (120, "Moderato"),
        (156, "Allegro"),
        (176, "Vivace"),
        (200, "Presto"),
    ):
        if bpm < limit:
            return name
    return "Prestissimo"


def _character_section(report: dict) -> dict:
    rhythm = report.get("rhythm") or {}
    key = (report.get("tonality") or {}).get("key") or {}
    spectrum = report.get("spectrum") or {}
    loud = report.get("loudness") or {}
    dyn = report.get("dynamics") or {}
    stereo = report.get("stereo") or {}
    tags = (report.get("format") or {}).get("tags") or {}

    bpm = rhythm.get("bpm")
    lufs = loud.get("integrated_lufs")
    centroid = spectrum.get("centroid_hz")
    pulse = rhythm.get("pulse_clarity")
    onset_rate = rhythm.get("onsets_per_sec")
    dr = dyn.get("dr_estimate")
    descriptors: list[str] = []

    feel = None
    if bpm:
        if bpm < 90:
            feel = "Downtempo / ballad"
        elif bpm < 115:
            feel = "Mid-tempo"
        elif bpm < 135:
            feel = "Upbeat"
        elif bpm < 160:
            feel = "Fast"
        else:
            feel = "Very fast (or half-time feel)"
        descriptors.append(feel)

    energy = None
    if lufs is not None:
        loud_n = min(1.0, max(0.0, (lufs + 30) / 24))
        onset_n = min(1.0, (onset_rate or 0) / 6)
        bright_n = min(1.0, max(0.0, ((centroid or 2000) - 800) / 3500))
        energy = round(100 * (0.5 * loud_n + 0.3 * onset_n + 0.2 * bright_n))
        descriptors.append("High energy" if energy >= 70 else "Low energy" if energy < 40 else "Medium energy")

    dance = None
    if bpm and pulse is not None:
        tempo_fit = math.exp(-0.5 * (math.log2(bpm / 120) / 0.35) ** 2)
        dance = round(100 * min(1.0, pulse / 0.5) * (0.4 + 0.6 * tempo_fit))

    mood = None
    if key.get("mode") == "major":
        mood = "Major key - typically bright / uplifting"
        descriptors.append("Major")
    elif key.get("mode") == "minor":
        mood = "Minor key - typically darker / moodier"
        descriptors.append("Minor")
    if spectrum.get("brightness"):
        descriptors.append(f"{spectrum['brightness']} tone")
    if stereo.get("mode"):
        descriptors.append(stereo["mode"])

    master = None
    if dr is not None:
        if dr >= 14:
            master = "Very dynamic (audiophile / classical style master)"
        elif dr >= 10:
            master = "Dynamic master"
        elif dr >= 7:
            master = "Modern loud master"
        else:
            master = "Heavily compressed (loudness-war master)"
        descriptors.append(master.split(" (")[0])

    return {
        "genre_tag": tags.get("Genre", ""),
        "tempo_marking": _tempo_marking(bpm) if bpm else None,
        "tempo_feel": feel,
        "mood": mood,
        "energy": energy,
        "danceability": dance,
        "master_style": master,
        "descriptors": descriptors,
    }


# ---------------------------------------------------------------
# Orchestration & caching
# ---------------------------------------------------------------


def analyze_track(path: Path, stems_dir: Path | None = None) -> dict:
    started = time.time()
    warnings: list[str] = []

    def attempt(label: str, fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            logger.warning("[TRACK INSIGHTS] %s failed for %s: %s", label, path.name, exc)
            warnings.append(f"{label} unavailable: {exc}")
            return None

    fmt = _format_section(_probe(path), path)
    report: dict = {"format": fmt}

    lv = attempt("Loudness scan", _ffmpeg_levels, path) or {}
    report["loudness"] = lv.get("loudness") or {}
    report["levels"] = lv.get("levels") or {}

    stereo = attempt("Decode", _decode_pcm, path, ANALYSIS_SR, 2, 0.0, MAX_ANALYSIS_SECONDS)
    if stereo is not None and stereo.shape[0] >= ANALYSIS_SR * 2:
        if fmt["duration"] > MAX_ANALYSIS_SECONDS:
            warnings.append(f"Signal analysis covers the first {MAX_ANALYSIS_SECONDS // 60} minutes.")
        mono = stereo.mean(axis=1).astype("float32")
        report["dynamics"] = attempt("Dynamics", _dynamics_and_timeline, stereo, ANALYSIS_SR) or {}
        report["stereo"] = attempt("Stereo", _stereo_section, stereo, fmt["channels"]) or {}
        report["rhythm"] = attempt("Tempo", _rhythm_section, mono, ANALYSIS_SR) or {}
        tonal = attempt("Key/spectrum", _tonal_section, mono, ANALYSIS_SR) or {}
        report["tonality"] = {"key": tonal.get("key"), "tuning": tonal.get("tuning")}
        report["spectrum"] = tonal.get("spectrum") or {}
        del stereo, mono
    elif stereo is not None:
        warnings.append("Track is too short for signal analysis.")
    report["spectrum"] = report.get("spectrum") or {}
    report["spectrum"]["bandwidth"] = attempt(
        "Bandwidth", _bandwidth_section, path, fmt["sample_rate"], fmt["duration"], fmt["lossless"]
    )
    report["vocals"] = attempt("Vocal analysis", _vocal_section, stems_dir)

    # Derived dynamics: PLR, clipping, streaming normalisation.
    dyn = report.setdefault("dynamics", {})
    lufs = report["loudness"].get("integrated_lufs")
    tp = report["loudness"].get("true_peak_dbtp")
    peak = report["levels"].get("sample_peak_dbfs")
    dyn["plr_db"] = round(tp - lufs, 1) if tp is not None and lufs is not None else None
    dyn["true_peak_over"] = bool(tp is not None and tp > 0.0)
    peak_count = report["levels"].get("peak_count") or 0
    dyn["clipping_suspected"] = bool(
        peak is not None and peak >= -0.1 and (peak_count >= 8 or (report["levels"].get("flat_factor") or 0) > 0)
    )
    if lufs is not None:
        normalisation = []
        for service, target, boosts in STREAMING_TARGETS:
            change = target - lufs
            if change > 0 and not boosts:
                change = 0.0
            elif change > 0 and tp is not None:
                change = min(change, max(0.0, -1.0 - tp))
            normalisation.append({"service": service, "target_lufs": target, "change_db": round(change, 1)})
        dyn["streaming"] = normalisation

    report["character"] = _character_section(report)
    report["warnings"] = warnings
    report["analysis_seconds"] = round(time.time() - started, 2)
    report["analysis_version"] = ANALYSIS_VERSION
    return _clean_json(report)


def _signature(path: Path, stems_dir: Path | None) -> dict:
    st = path.stat()
    sig = {"version": ANALYSIS_VERSION, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    vocals = stems_dir / "vocals.wav" if stems_dir else None
    if vocals and vocals.is_file():
        sig["vocals_mtime_ns"] = vocals.stat().st_mtime_ns
    return sig


def _read_cache(cache: Path, sig: dict) -> dict | None:
    try:
        payload = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict) and payload.get("signature") == sig and isinstance(payload.get("report"), dict):
        return payload["report"]
    return None


def analyze_track_cached(path: Path, refresh: bool = False) -> dict:
    stems_dir = _find_project_stems(path.parent, path.stem)
    cache = path.with_name(f"{path.stem}{CACHE_SUFFIX}")
    key = str(path.resolve())
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        sig = _signature(path, stems_dir)
        if not refresh:
            cached = _read_cache(cache, sig)
            if cached is not None:
                return {**cached, "cached": True}
        with _ANALYSIS_SLOTS:
            report = analyze_track(path, stems_dir)
        try:
            tmp = cache.with_name(cache.name + ".tmp")
            tmp.write_text(json.dumps({"signature": sig, "report": report}), encoding="utf-8")
            os.replace(tmp, cache)
        except OSError as exc:
            logger.warning("[TRACK INSIGHTS] could not write cache %s: %s", cache.name, exc)
        return {**report, "cached": False}

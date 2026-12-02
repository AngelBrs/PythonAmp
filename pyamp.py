#!/usr/bin/env python3
"""
PyAmp Pro — System-Wide Ubuntu Bass Booster, Audio Amp & Real-Time DSP Rack
============================================================================
Single-file real-time system audio processor for Ubuntu (PipeWire & PulseAudio).
Creates a virtual system audio sink so ALL PC audio (browsers, Spotify, games,
videos) pipes into PyAmp, gets processed in real time (parametric bass boost,
subharmonic octaver, 10-band EQ, analog warmth, stereo widener, dynamics
compressor, safety limiter), and outputs cleanly to your Bluetooth speaker.

Dependencies (Ubuntu):
    sudo apt update && sudo apt install -y python3-tk python3-numpy python3-scipy pulseaudio-utils
"""

from __future__ import annotations

import atexit
import dataclasses
import json
import math
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Dependency Verification
# ---------------------------------------------------------------------------
def _check_dependencies() -> None:
    missing_py = []
    missing_sys = []
    try:
        import tkinter  # noqa: F401
    except ImportError:
        missing_py.append("python3-tk")
    try:
        import numpy  # noqa: F401
    except ImportError:
        missing_py.append("python3-numpy")

    for cmd in ("pactl", "parec", "pacat"):
        if shutil.which(cmd) is None:
            missing_sys.append(cmd)

    if missing_py or missing_sys:
        pkgs = list(missing_py)
        if missing_sys:
            pkgs.append("pulseaudio-utils")
        pkgs_str = " ".join(sorted(set(pkgs)))
        msg = (
            "PyAmp Pro is missing required Ubuntu dependencies:\n"
            f"  Missing Python modules: {missing_py or 'none'}\n"
            f"  Missing audio CLI tools: {missing_sys or 'none'}\n\n"
            "Install them on Ubuntu with:\n"
            f"  sudo apt update && sudo apt install -y {pkgs_str} python3-scipy\n"
        )
        print(msg, file=sys.stderr)
        if "python3-tk" not in missing_py:
            try:
                import tkinter as tk
                from tkinter import messagebox
                root = tk.Tk()
                root.withdraw()
                messagebox.showerror("PyAmp Pro — Missing Dependencies", msg)
                root.destroy()
            except Exception:
                pass
        sys.exit(1)


if __name__ == "__main__":
    _check_dependencies()

import numpy as np
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

try:
    from scipy import signal as scipy_signal
    HAS_SCIPY = True
except ImportError:
    scipy_signal = None
    HAS_SCIPY = False


# ---------------------------------------------------------------------------
# Constants & Styling Palette
# ---------------------------------------------------------------------------
APP_NAME = "PyAmp Pro"
SAMPLE_RATE = 48000
CHANNELS = 2
VIRTUAL_SINK_NAME = "pyamp_virtual_input"
VIRTUAL_SINK_DESC = "PyAmp_Virtual_Speaker"
PACAT_CLIENT_NAME = "PyAmp_Output"
PACAT_STREAM_NAME = "PyAmp_DSP_Out"
CONFIG_DIR = Path.home() / ".config" / "pyamp"
STATE_FILE = CONFIG_DIR / "state.json"

EQ_FREQS = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
EQ_LABELS = ["31", "62", "125", "250", "500", "1K", "2K", "4K", "8K", "16K"]

TEST_SIGNALS = [
    "OFF",
    "40 Hz Sub",
    "55 Hz Deep",
    "70 Hz Punch",
    "90 Hz Kick",
    "Bass Sweep (25-150Hz)",
    "Pink Noise",
]

# Dark Anodized Studio Rack Theme
C_BG = "#090C11"
C_PANEL = "#121722"
C_PANEL_ALT = "#161C29"
C_WELL = "#07090E"
C_BORDER = "#242E42"
C_BORDER_HI = "#364663"
C_TEXT = "#E8EEF8"
C_MUTED = "#7D8CA6"
C_DIM = "#4D5B75"

C_CYAN = "#23D5FF"
C_ORANGE = "#FF7A1A"
C_AMBER = "#FFB020"
C_GREEN = "#22E58A"
C_RED = "#FF3B5C"
C_MAGENTA = "#D946EF"
C_BLUE = "#3B82F6"


# ---------------------------------------------------------------------------
# DSP Parameter Model & Presets
# ---------------------------------------------------------------------------
@dataclass
class DSPParams:
    # Bass Engine
    input_gain_db: float = 0.0        # -24 .. +18
    bass_boost_db: float = 6.5        # 0 .. +18
    bass_freq_hz: float = 65.0        # 35 .. 160
    bass_q: float = 1.05              # 0.5 .. 2.5
    sub_synth: float = 25.0           # 0 .. 100 (%)
    subsonic_hpf_hz: float = 28.0     # 0 (OFF), 20, 28, 36, 45

    # Color, Space & Tone
    warmth: float = 15.0              # 0 .. 100 (%)
    loudness: float = 15.0            # 0 .. 100 (%)
    treble_db: float = 1.5            # -12 .. +12
    stereo_width: float = 115.0       # 0 .. 200 (%)
    balance: float = 0.0              # -100 (L) .. +100 (R)

    # Dynamics & Master
    comp_thresh_db: float = -16.0     # -36 .. 0
    comp_ratio: float = 2.5           # 1.0 .. 12.0
    comp_makeup_db: float = 1.5       # 0 .. +15
    master_gain_db: float = 0.0       # -40 .. +12

    # 10-Band EQ (-12 .. +12 dB)
    eq_bands: List[float] = field(default_factory=lambda: [1.5, 2.5, 1.0, -0.5, 0.0, 0.0, 0.5, 1.0, 1.5, 1.5])

    # Switches
    bypass: bool = False
    mute: bool = False
    bass_mono: bool = True
    auto_gain_comp: bool = False
    limiter_on: bool = True
    mono_sum: bool = False
    phase_invert: bool = False
    swap_lr: bool = False

    # Test Signal
    test_signal: str = "OFF"
    test_level_db: float = -16.0

    def clone(self) -> "DSPParams":
        d = dataclasses.asdict(self)
        return DSPParams(**d)


BUILTIN_PRESETS: Dict[str, dict] = {
    "WARM BASS (Default)": {
        "input_gain_db": 0.0, "bass_boost_db": 6.5, "bass_freq_hz": 65.0,
        "bass_q": 1.05, "sub_synth": 25.0, "subsonic_hpf_hz": 28.0,
        "warmth": 15.0, "loudness": 15.0, "treble_db": 1.5,
        "stereo_width": 115.0, "balance": 0.0, "comp_thresh_db": -16.0,
        "comp_ratio": 2.5, "comp_makeup_db": 1.5, "master_gain_db": 0.0,
        "eq_bands": [1.5, 2.5, 1.0, -0.5, 0.0, 0.0, 0.5, 1.0, 1.5, 1.5],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "FLAT (Pure)": {
        "input_gain_db": 0.0, "bass_boost_db": 0.0, "bass_freq_hz": 65.0,
        "bass_q": 0.9, "sub_synth": 0.0, "subsonic_hpf_hz": 0.0,
        "warmth": 0.0, "loudness": 0.0, "treble_db": 0.0,
        "stereo_width": 100.0, "balance": 0.0, "comp_thresh_db": 0.0,
        "comp_ratio": 1.0, "comp_makeup_db": 0.0, "master_gain_db": 0.0,
        "eq_bands": [0.0] * 10,
        "bass_mono": False, "auto_gain_comp": False, "limiter_on": True,
    },
    "BASS HEAD": {
        "input_gain_db": 1.5, "bass_boost_db": 12.5, "bass_freq_hz": 60.0,
        "bass_q": 1.25, "sub_synth": 55.0, "subsonic_hpf_hz": 28.0,
        "warmth": 25.0, "loudness": 20.0, "treble_db": 2.0,
        "stereo_width": 120.0, "balance": 0.0, "comp_thresh_db": -14.0,
        "comp_ratio": 3.5, "comp_makeup_db": 2.5, "master_gain_db": 0.0,
        "eq_bands": [3.5, 4.5, 2.5, -1.0, -1.0, 0.0, 0.5, 1.5, 2.0, 1.5],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "SUB QUAKE": {
        "input_gain_db": 2.0, "bass_boost_db": 16.0, "bass_freq_hz": 50.0,
        "bass_q": 1.45, "sub_synth": 85.0, "subsonic_hpf_hz": 20.0,
        "warmth": 35.0, "loudness": 25.0, "treble_db": 1.0,
        "stereo_width": 110.0, "balance": 0.0, "comp_thresh_db": -15.0,
        "comp_ratio": 4.2, "comp_makeup_db": 3.5, "master_gain_db": 0.0,
        "eq_bands": [6.0, 5.0, 2.0, -1.5, -1.5, 0.0, 0.5, 1.0, 1.5, 1.0],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "CLUB / EDM": {
        "input_gain_db": 1.0, "bass_boost_db": 10.5, "bass_freq_hz": 72.0,
        "bass_q": 1.35, "sub_synth": 40.0, "subsonic_hpf_hz": 36.0,
        "warmth": 20.0, "loudness": 30.0, "treble_db": 3.5,
        "stereo_width": 145.0, "balance": 0.0, "comp_thresh_db": -18.0,
        "comp_ratio": 4.0, "comp_makeup_db": 3.5, "master_gain_db": 0.0,
        "eq_bands": [3.0, 4.5, 3.0, -1.5, -1.0, 0.5, 1.5, 2.5, 3.5, 3.0],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "PUNCHY ROCK": {
        "input_gain_db": 1.0, "bass_boost_db": 7.5, "bass_freq_hz": 85.0,
        "bass_q": 1.4, "sub_synth": 15.0, "subsonic_hpf_hz": 36.0,
        "warmth": 35.0, "loudness": 10.0, "treble_db": 2.5,
        "stereo_width": 125.0, "balance": 0.0, "comp_thresh_db": -16.0,
        "comp_ratio": 3.2, "comp_makeup_db": 2.5, "master_gain_db": 0.0,
        "eq_bands": [1.0, 3.0, 3.5, 1.0, -1.5, 0.5, 2.0, 2.5, 2.0, 1.5],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "TUBE WARMTH": {
        "input_gain_db": 0.5, "bass_boost_db": 8.0, "bass_freq_hz": 75.0,
        "bass_q": 0.85, "sub_synth": 20.0, "subsonic_hpf_hz": 28.0,
        "warmth": 65.0, "loudness": 20.0, "treble_db": -1.0,
        "stereo_width": 115.0, "balance": 0.0, "comp_thresh_db": -20.0,
        "comp_ratio": 2.8, "comp_makeup_db": 2.5, "master_gain_db": 0.0,
        "eq_bands": [2.0, 3.0, 2.5, 1.5, 0.5, 0.0, -0.5, 0.0, 0.5, -1.0],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
    "NIGHT MODE": {
        "input_gain_db": 2.0, "bass_boost_db": 7.0, "bass_freq_hz": 70.0,
        "bass_q": 0.9, "sub_synth": 25.0, "subsonic_hpf_hz": 36.0,
        "warmth": 15.0, "loudness": 65.0, "treble_db": 2.0,
        "stereo_width": 110.0, "balance": 0.0, "comp_thresh_db": -28.0,
        "comp_ratio": 6.5, "comp_makeup_db": 7.5, "master_gain_db": -4.0,
        "eq_bands": [2.5, 3.0, 1.5, 0.0, 0.5, 1.0, 1.5, 1.5, 2.0, 2.0],
        "bass_mono": True, "auto_gain_comp": True, "limiter_on": True,
    },
    "CRYSTAL WIDE": {
        "input_gain_db": 0.0, "bass_boost_db": 5.0, "bass_freq_hz": 65.0,
        "bass_q": 0.95, "sub_synth": 15.0, "subsonic_hpf_hz": 28.0,
        "warmth": 5.0, "loudness": 15.0, "treble_db": 4.5,
        "stereo_width": 170.0, "balance": 0.0, "comp_thresh_db": -16.0,
        "comp_ratio": 2.0, "comp_makeup_db": 1.0, "master_gain_db": 0.0,
        "eq_bands": [1.5, 2.0, 0.5, -1.0, 0.0, 0.5, 1.5, 3.0, 4.0, 4.5],
        "bass_mono": True, "auto_gain_comp": False, "limiter_on": True,
    },
}


# ---------------------------------------------------------------------------
# Biquad Filter Designers (Audio EQ Cookbook)
# ---------------------------------------------------------------------------
def _db_to_lin(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def _lin_to_db(lin: float, floor_db: float = -90.0) -> float:
    if lin <= 1e-9:
        return floor_db
    return max(floor_db, float(20.0 * math.log10(lin)))


def biquad_identity() -> List[float]:
    return [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]


def biquad_highpass(f0: float, q: float = 0.70710678, fs: int = SAMPLE_RATE) -> List[float]:
    if f0 <= 5.0:
        return biquad_identity()
    f0 = max(10.0, min(f0, fs * 0.45))
    w0 = 2.0 * math.pi * f0 / fs
    cos_w = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.2, q))
    b0 = (1.0 + cos_w) * 0.5
    b1 = -(1.0 + cos_w)
    b2 = (1.0 + cos_w) * 0.5
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w
    a2 = 1.0 - alpha
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def biquad_lowpass(f0: float, q: float = 0.70710678, fs: int = SAMPLE_RATE) -> List[float]:
    f0 = max(10.0, min(f0, fs * 0.45))
    w0 = 2.0 * math.pi * f0 / fs
    cos_w = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.2, q))
    b0 = (1.0 - cos_w) * 0.5
    b1 = 1.0 - cos_w
    b2 = (1.0 - cos_w) * 0.5
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w
    a2 = 1.0 - alpha
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def biquad_bandpass(f_low: float, f_high: float, fs: int = SAMPLE_RATE) -> np.ndarray:
    hp = biquad_highpass(f_low, 0.7071, fs)
    lp = biquad_lowpass(f_high, 0.7071, fs)
    return np.array([hp, lp], dtype=np.float64)


def biquad_peaking(f0: float, gain_db: float, q: float = 1.414, fs: int = SAMPLE_RATE) -> List[float]:
    if abs(gain_db) < 0.02:
        return biquad_identity()
    f0 = max(15.0, min(f0, fs * 0.45))
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    cos_w = math.cos(w0)
    alpha = math.sin(w0) / (2.0 * max(0.2, q))
    b0 = 1.0 + alpha * A
    b1 = -2.0 * cos_w
    b2 = 1.0 - alpha * A
    a0 = 1.0 + alpha / A
    a1 = -2.0 * cos_w
    a2 = 1.0 - alpha / A
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def biquad_lowshelf(f0: float, gain_db: float, slope: float = 0.9, fs: int = SAMPLE_RATE) -> List[float]:
    if abs(gain_db) < 0.02:
        return biquad_identity()
    f0 = max(15.0, min(f0, fs * 0.45))
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    alpha = (sin_w / 2.0) * math.sqrt(max(0.05, (A + 1.0 / A) * (1.0 / max(0.2, slope) - 1.0) + 2.0))
    sqA2a = 2.0 * math.sqrt(A) * alpha
    b0 = A * ((A + 1.0) - (A - 1.0) * cos_w + sqA2a)
    b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cos_w)
    b2 = A * ((A + 1.0) - (A - 1.0) * cos_w - sqA2a)
    a0 = (A + 1.0) + (A - 1.0) * cos_w + sqA2a
    a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cos_w)
    a2 = (A + 1.0) + (A - 1.0) * cos_w - sqA2a
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def biquad_highshelf(f0: float, gain_db: float, slope: float = 0.85, fs: int = SAMPLE_RATE) -> List[float]:
    if abs(gain_db) < 0.02:
        return biquad_identity()
    f0 = max(100.0, min(f0, fs * 0.45))
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    alpha = (sin_w / 2.0) * math.sqrt(max(0.05, (A + 1.0 / A) * (1.0 / max(0.2, slope) - 1.0) + 2.0))
    sqA2a = 2.0 * math.sqrt(A) * alpha
    b0 = A * ((A + 1.0) + (A - 1.0) * cos_w + sqA2a)
    b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w)
    b2 = A * ((A + 1.0) + (A - 1.0) * cos_w - sqA2a)
    a0 = (A + 1.0) - (A - 1.0) * cos_w + sqA2a
    a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w)
    a2 = (A + 1.0) - (A - 1.0) * cos_w - sqA2a
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def eval_sos_complex(sos: np.ndarray, freqs: np.ndarray, fs: int = SAMPLE_RATE) -> np.ndarray:
    """Compute exact complex frequency response H(e^{jw}) of an SOS cascade."""
    w = 2.0 * math.pi * freqs / fs
    z1 = np.exp(-1j * w)
    z2 = z1 * z1
    H = np.ones_like(z1, dtype=np.complex128)
    for row in sos:
        b0, b1, b2, a0, a1, a2 = row
        num = b0 + b1 * z1 + b2 * z2
        den = a0 + a1 * z1 + a2 * z2
        H *= num / den
    return H


# ---------------------------------------------------------------------------
# Telemetry Snapshot (Audio -> GUI Lock-Free Transfer)
# ---------------------------------------------------------------------------
@dataclass
class MeterSnapshot:
    in_rms_l: float = -90.0
    in_rms_r: float = -90.0
    in_peak_l: float = -90.0
    in_peak_r: float = -90.0

    out_rms_l: float = -90.0
    out_rms_r: float = -90.0
    out_peak_l: float = -90.0
    out_peak_r: float = -90.0

    sub_bass_db: float = -90.0       # 20 - 60 Hz
    punch_bass_db: float = -90.0     # 60 - 150 Hz
    total_bass_db: float = -90.0     # 20 - 150 Hz
    bass_delta_db: float = 0.0       # Out bass - In bass

    comp_gr_db: float = 0.0          # <= 0
    limiter_gr_db: float = 0.0       # <= 0
    clip_in: bool = False
    clip_out: bool = False

    fft_out_db: Optional[np.ndarray] = None   # shape (48,)
    fft_in_db: Optional[np.ndarray] = None    # shape (48,)
    scope_in: Optional[np.ndarray] = None     # shape (256,)
    scope_out: Optional[np.ndarray] = None    # shape (256,)
    scope_sub: Optional[np.ndarray] = None    # shape (256,)
    scope_l: Optional[np.ndarray] = None      # shape (256,)
    scope_r: Optional[np.ndarray] = None      # shape (256,)

    cpu_pct: float = 0.0
    timestamp: float = 0.0


# ---------------------------------------------------------------------------
# Real-Time Audio DSP Engine
# ---------------------------------------------------------------------------
class AudioDSP:
    """
    8-Stage Stereo Audio Processor at 48,000 Hz, 32-bit float.
    Uses SciPy C-compiled `sosfilt` when available, with an automatic
    4096-pt NumPy overlap-save frequency-domain fallback if SciPy is absent.
    """

    NUM_FFT_BANDS = 48
    FFT_SIZE = 4096

    def __init__(self, sample_rate: int = SAMPLE_RATE) -> None:
        self.fs = sample_rate
        self._lock = threading.Lock()
        self.params = DSPParams()
        self._dirty = True

        # Main Tone/EQ SOS cascade:
        # 1 HPF (Subsonic) + 2 Bass (Shelf + Bell) + 2 Loudness (Lo/Hi) + 1 Treble + 10 EQ = 16 biquads
        self._n_main_sos = 16
        self._main_sos = np.tile(np.array(biquad_identity(), dtype=np.float64), (self._n_main_sos, 1))
        self._main_zi = np.zeros((self._n_main_sos, 2, 2), dtype=np.float64)

        # Fallback FFT Overlap-Save buffer for systems without SciPy
        self._fft_eq_hist = np.zeros((3072, 2), dtype=np.float64)
        self._fft_eq_H = np.ones(self.FFT_SIZE // 2 + 1, dtype=np.complex128)

        # Bass Mono crossover (120 Hz 2nd-order LP & HP)
        self._bm_lp_sos = np.array([biquad_lowpass(120.0, 0.7071, self.fs)] * 2, dtype=np.float64)
        self._bm_hp_sos = np.array([biquad_highpass(120.0, 0.7071, self.fs)] * 2, dtype=np.float64)
        self._bm_lp_zi = np.zeros((2, 2, 2), dtype=np.float64)
        self._bm_hp_zi = np.zeros((2, 2, 2), dtype=np.float64)

        # Subharmonic Synthesizer filters (mono)
        self._sub_bp_sos = biquad_bandpass(55.0, 130.0, self.fs)
        self._sub_bp_zi = np.zeros((2, 2), dtype=np.float64)
        self._sub_env_lp = np.array([biquad_lowpass(25.0, 0.7071, self.fs)], dtype=np.float64)
        self._sub_env_zi = np.zeros((1, 2), dtype=np.float64)
        self._sub_out_sos = np.array([
            biquad_highpass(22.0, 0.7071, self.fs),
            biquad_lowpass(85.0, 0.7071, self.fs),
            biquad_lowpass(85.0, 0.7071, self.fs),
        ], dtype=np.float64)
        self._sub_out_zi = np.zeros((3, 2), dtype=np.float64)
        self._sub_prev_bp = 0.0
        self._sub_parity = 0

        # DC Blocker after saturation (10 Hz HPF stereo)
        self._dc_sos = np.array([biquad_highpass(10.0, 0.7071, self.fs)], dtype=np.float64)
        self._dc_zi = np.zeros((1, 2, 2), dtype=np.float64)

        # Dedicated Meter Filters (instantaneous transient Sub & Punch bass energy!)
        self._mtr_sub_sos = np.array([
            biquad_highpass(18.0, 0.7071, self.fs),
            biquad_lowpass(60.0, 0.7071, self.fs),
            biquad_lowpass(60.0, 0.7071, self.fs),
        ], dtype=np.float64)
        self._mtr_punch_sos = np.array([
            biquad_highpass(60.0, 0.7071, self.fs),
            biquad_lowpass(150.0, 0.7071, self.fs),
        ], dtype=np.float64)
        self._mtr_sub_out_zi = np.zeros((3, 2), dtype=np.float64)
        self._mtr_punch_out_zi = np.zeros((2, 2), dtype=np.float64)
        self._mtr_bass_in_zi = np.zeros((3, 2), dtype=np.float64)

        # Smooth scalar states to prevent knob-zipper noise
        self._prev_in_gain = 1.0
        self._prev_out_gain = 1.0
        self._prev_width = 1.15
        self._prev_sub_mix = 0.25

        # Compressor & Limiter envelope followers
        self._comp_env = 0.0
        self._lim_gain = 1.0

        # Test Signal phase accumulators
        self._test_phase = 0.0
        self._sweep_t = 0.0
        self._pink_b = np.zeros(7, dtype=np.float64)

        # Spectrum Analyzer 4096-pt sliding ringbuffers (mono)
        self._fft_in_ring = np.zeros(self.FFT_SIZE, dtype=np.float64)
        self._fft_out_ring = np.zeros(self.FFT_SIZE, dtype=np.float64)
        self._fft_win = np.hanning(self.FFT_SIZE)
        self._fft_win_norm = float(np.sum(self._fft_win)) * 0.5
        self._fft_freqs = np.fft.rfftfreq(self.FFT_SIZE, 1.0 / self.fs)
        self._band_edges = np.geomspace(20.0, 20000.0, self.NUM_FFT_BANDS + 1)
        self._band_centers = np.sqrt(self._band_edges[:-1] * self._band_edges[1:])
        self._band_bin_idx = self._build_fft_band_map()

        # Curve evaluation grid (128 log points 20Hz..20kHz)
        self.curve_freqs = np.geomspace(20.0, 20000.0, 128)
        self._curve_db = np.zeros(128, dtype=np.float64)

        # Latest lock-free meter output
        self.latest_meters = MeterSnapshot()
        self._rebuild_filters(self.params)

    def _build_fft_band_map(self) -> List[np.ndarray]:
        mapping: List[np.ndarray] = []
        for i in range(self.NUM_FFT_BANDS):
            lo, hi = self._band_edges[i], self._band_edges[i + 1]
            idx = np.where((self._fft_freqs >= lo) & (self._fft_freqs < hi))[0]
            if len(idx) == 0:
                nearest = int(np.argmin(np.abs(self._fft_freqs - self._band_centers[i])))
                idx = np.array([nearest], dtype=np.int64)
            mapping.append(idx)
        return mapping

    def update_params(self, new_params: DSPParams) -> None:
        with self._lock:
            self.params = new_params.clone()
            self._dirty = True

    def get_curve_db(self) -> np.ndarray:
        return self._curve_db.copy()

    def _rebuild_filters(self, p: DSPParams) -> None:
        rows: List[List[float]] = []

        # 0: Subsonic HPF
        rows.append(biquad_highpass(p.subsonic_hpf_hz, 0.7071, self.fs))

        # 1 & 2: Parametric Bass Boost (Low-Shelf + Focus Punch Bell)
        shelf_db = p.bass_boost_db * 0.52
        bell_db = p.bass_boost_db * 0.62
        rows.append(biquad_lowshelf(p.bass_freq_hz * 1.18, shelf_db, slope=0.95, fs=self.fs))
        rows.append(biquad_peaking(p.bass_freq_hz, bell_db, q=p.bass_q, fs=self.fs))

        # 3 & 4: Fletcher-Munson Loudness Contour (warm low + sparkling air)
        loud_frac = max(0.0, min(1.0, p.loudness / 100.0))
        rows.append(biquad_lowshelf(85.0, loud_frac * 6.5, slope=0.75, fs=self.fs))
        rows.append(biquad_highshelf(9500.0, loud_frac * 5.0, slope=0.75, fs=self.fs))

        # 5: Treble / Air Shelf
        rows.append(biquad_highshelf(6500.0, p.treble_db, slope=0.85, fs=self.fs))

        # 6..15: 10-Band Graphic EQ
        for freq, gdb in zip(EQ_FREQS, p.eq_bands):
            rows.append(biquad_peaking(float(freq), float(gdb), q=1.414, fs=self.fs))

        sos = np.array(rows, dtype=np.float64)
        self._main_sos = sos

        # Precompute exact frequency response for GUI overlay & NumPy FFT fallback
        H_curve = eval_sos_complex(sos, self.curve_freqs, self.fs)
        mag_curve = np.maximum(np.abs(H_curve), 1e-6)
        self._curve_db = 20.0 * np.log10(mag_curve)

        if not HAS_SCIPY:
            self._fft_eq_H = eval_sos_complex(sos, self._fft_freqs, self.fs)

        self._dirty = False

    def _generate_test_signal(self, n_frames: int, kind: str, level_db: float) -> np.ndarray:
        amp = _db_to_lin(level_db)
        if kind == "Pink Noise":
            white = np.random.randn(n_frames)
            out = np.empty(n_frames, dtype=np.float64)
            b0, b1, b2, b3, b4, b5, b6 = self._pink_b
            for i in range(n_frames):
                w = white[i]
                b0 = 0.99886 * b0 + w * 0.0555179
                b1 = 0.99332 * b1 + w * 0.0750759
                b2 = 0.96900 * b2 + w * 0.1538520
                b3 = 0.86650 * b3 + w * 0.3104856
                b4 = 0.55000 * b4 + w * 0.5329522
                b5 = -0.7616 * b5 - w * 0.0168980
                out[i] = (b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362) * 0.11
                b6 = w * 0.115926
            self._pink_b[:] = [b0, b1, b2, b3, b4, b5, b6]
            mono = out * amp
            return np.column_stack((mono, mono))

        if kind == "Bass Sweep (25-150Hz)":
            period_s = 6.0
            t_arr = (self._sweep_t + np.arange(n_frames) / self.fs) % period_s
            self._sweep_t = (self._sweep_t + n_frames / self.fs) % period_s
            f0, f1 = 25.0, 150.0
            ratio = f1 / f0
            freqs = f0 * (ratio ** (t_arr / period_s))
            dphi = 2.0 * math.pi * freqs / self.fs
            phases = self._test_phase + np.cumsum(dphi)
            self._test_phase = float(phases[-1] % (2.0 * math.pi))
            mono = np.sin(phases) * amp
            return np.column_stack((mono, mono))

        freq_map = {
            "40 Hz Sub": 40.0,
            "55 Hz Deep": 55.0,
            "70 Hz Punch": 70.0,
            "90 Hz Kick": 90.0,
        }
        freq = freq_map.get(kind, 60.0)
        dphi = 2.0 * math.pi * freq / self.fs
        phases = self._test_phase + dphi * np.arange(1, n_frames + 1)
        self._test_phase = float(phases[-1] % (2.0 * math.pi))
        mono = np.sin(phases) * amp
        return np.column_stack((mono, mono))

    def process_block(self, raw_in: np.ndarray) -> np.ndarray:
        """Process (N, 2) float32/float64 audio block and return (N, 2) float32."""
        t0 = time.perf_counter()

        with self._lock:
            p = self.params.clone()
            if self._dirty:
                self._rebuild_filters(p)

        n_frames = raw_in.shape[0]
        if p.test_signal != "OFF":
            x_in = self._generate_test_signal(n_frames, p.test_signal, p.test_level_db)
        else:
            x_in = raw_in.astype(np.float64, copy=True)

        # Input metering
        in_peak_l = float(np.max(np.abs(x_in[:, 0])))
        in_peak_r = float(np.max(np.abs(x_in[:, 1])))
        in_rms_l = float(np.sqrt(np.mean(x_in[:, 0] ** 2)))
        in_rms_r = float(np.sqrt(np.mean(x_in[:, 1] ** 2)))
        clip_in = (in_peak_l >= 0.995) or (in_peak_r >= 0.995)

        # Input bass energy for Delta comparison
        in_mono = 0.5 * (x_in[:, 0] + x_in[:, 1])
        if HAS_SCIPY:
            in_sub_band, self._mtr_bass_in_zi = scipy_signal.sosfilt(
                self._mtr_sub_sos, in_mono, zi=self._mtr_bass_in_zi
            )
            in_bass_rms = float(np.sqrt(np.mean(in_sub_band ** 2)))
        else:
            in_bass_rms = self._fft_band_rms(self._fft_in_ring, 18.0, 60.0)

        # Update input FFT ringbuffer
        if n_frames < self.FFT_SIZE:
            self._fft_in_ring = np.roll(self._fft_in_ring, -n_frames)
            self._fft_in_ring[-n_frames:] = in_mono
        else:
            self._fft_in_ring[:] = in_mono[-self.FFT_SIZE:]

        if p.mute:
            out = np.zeros_like(x_in, dtype=np.float32)
            self._emit_meters(
                x_in, out.astype(np.float64), in_rms_l, in_rms_r, in_peak_l, in_peak_r,
                0.0, 0.0, 0.0, 0.0, clip_in, False, 0.0, 0.0, in_bass_rms, t0, n_frames,
                sub_rms_override=0.0, punch_rms_override=0.0,
            )
            return out

        if p.bypass:
            out_f64 = np.clip(x_in, -1.0, 1.0)
            out = out_f64.astype(np.float32)
            sub_rms, punch_rms, sub_wave = self._measure_out_bass(out_f64)
            self._emit_meters(
                x_in, out_f64, in_rms_l, in_rms_r, in_peak_l, in_peak_r,
                in_rms_l, in_rms_r, in_peak_l, in_peak_r,
                clip_in, clip_in, 0.0, 0.0, in_bass_rms, t0, n_frames,
                sub_rms_override=sub_rms, punch_rms_override=punch_rms, sub_wave_override=sub_wave,
            )
            return out

        # ------------------------------------------------------------------
        # Stage 1: Input Gain, Balance, Routing switches
        # ------------------------------------------------------------------
        target_in_gain = _db_to_lin(p.input_gain_db)
        if p.auto_gain_comp and p.bass_boost_db > 0.5:
            target_in_gain *= _db_to_lin(-0.42 * p.bass_boost_db)

        in_ramp = np.linspace(self._prev_in_gain, target_in_gain, n_frames)[:, None]
        self._prev_in_gain = target_in_gain
        y = x_in * in_ramp

        if p.swap_lr:
            y = y[:, ::-1].copy()
        if p.phase_invert:
            y = -y
        if p.mono_sum:
            m = 0.5 * (y[:, 0] + y[:, 1])
            y[:, 0] = m
            y[:, 1] = m
        elif abs(p.balance) > 0.5:
            bal = p.balance / 100.0
            gl = 1.0 - max(0.0, bal)
            gr = 1.0 + min(0.0, bal)
            y[:, 0] *= gl
            y[:, 1] *= gr

        # ------------------------------------------------------------------
        # Stage 2: Main Biquad Tone / Bass Boost / Loudness / 10-Band EQ
        # ------------------------------------------------------------------
        if HAS_SCIPY:
            y, self._main_zi = scipy_signal.sosfilt(self._main_sos, y, axis=0, zi=self._main_zi)
        else:
            # 4096-pt Overlap-Save FFT EQ fallback
            hist_need = self.FFT_SIZE - n_frames
            if hist_need > 0:
                if self._fft_eq_hist.shape[0] != hist_need:
                    self._fft_eq_hist = np.zeros((hist_need, 2), dtype=np.float64)
                blk = np.vstack((self._fft_eq_hist, y))
                self._fft_eq_hist = blk[n_frames:, :].copy()
            else:
                blk = y[-self.FFT_SIZE:, :]
            X_fft = np.fft.rfft(blk, axis=0)
            y_full = np.fft.irfft(X_fft * self._fft_eq_H[:, None], n=blk.shape[0], axis=0)
            y = y_full[-n_frames:, :]

        # ------------------------------------------------------------------
        # Stage 3: Subharmonic Synthesizer (Octave-Down Sub Weight)
        # ------------------------------------------------------------------
        target_sub_mix = max(0.0, min(1.0, p.sub_synth / 100.0)) * 0.85
        if (target_sub_mix > 0.002 or self._prev_sub_mix > 0.002) and HAS_SCIPY:
            mono_src = 0.5 * (y[:, 0] + y[:, 1])
            bp, self._sub_bp_zi = scipy_signal.sosfilt(self._sub_bp_sos, mono_src, zi=self._sub_bp_zi)
            env, self._sub_env_zi = scipy_signal.sosfilt(self._sub_env_lp, np.abs(bp), zi=self._sub_env_zi)
            rising = np.empty(n_frames, dtype=bool)
            rising[0] = (self._sub_prev_bp <= 0.0) and (bp[0] > 0.0)
            rising[1:] = (bp[:-1] <= 0.0) & (bp[1:] > 0.0)
            self._sub_prev_bp = float(bp[-1])
            parity = (np.cumsum(rising) + self._sub_parity) & 1
            self._sub_parity = int(parity[-1])
            sq = 1.0 - 2.0 * parity
            gated_env = np.maximum(env * 2.1 - 0.003, 0.0)
            sub_raw = sq * gated_env
            sub_clean, self._sub_out_zi = scipy_signal.sosfilt(self._sub_out_sos, sub_raw, zi=self._sub_out_zi)
            sub_ramp = np.linspace(self._prev_sub_mix, target_sub_mix, n_frames)
            y[:, 0] += sub_clean * sub_ramp
            y[:, 1] += sub_clean * sub_ramp
        self._prev_sub_mix = target_sub_mix

        # ------------------------------------------------------------------
        # Stage 4: Bass Mono Tightener (< 120 Hz summed to mono)
        # ------------------------------------------------------------------
        if p.bass_mono and not p.mono_sum and HAS_SCIPY:
            low, self._bm_lp_zi = scipy_signal.sosfilt(self._bm_lp_sos, y, axis=0, zi=self._bm_lp_zi)
            high, self._bm_hp_zi = scipy_signal.sosfilt(self._bm_hp_sos, y, axis=0, zi=self._bm_hp_zi)
            low_m = 0.5 * (low[:, 0] + low[:, 1])
            y[:, 0] = high[:, 0] + low_m
            y[:, 1] = high[:, 1] + low_m

        # ------------------------------------------------------------------
        # Stage 5: Tube / Analog Warmth Saturation ("Drive")
        # ------------------------------------------------------------------
        drive = max(0.0, min(1.0, p.warmth / 100.0))
        if drive > 0.005:
            g = 1.0 + drive * 3.8
            bias = 0.14 * drive
            sat = (np.tanh(y * g + bias) - math.tanh(bias)) / math.tanh(g)
            wet = 0.35 + 0.65 * drive
            y = (1.0 - wet) * y + wet * sat
            if HAS_SCIPY:
                y, self._dc_zi = scipy_signal.sosfilt(self._dc_sos, y, axis=0, zi=self._dc_zi)
            else:
                y -= np.mean(y, axis=0, keepdims=True) * 0.05

        # ------------------------------------------------------------------
        # Stage 6: Stereo Widener (Mid-Side Processing)
        # ------------------------------------------------------------------
        target_width = max(0.0, min(2.0, p.stereo_width / 100.0))
        if not p.mono_sum and (abs(target_width - 1.0) > 0.005 or abs(self._prev_width - 1.0) > 0.005):
            w_ramp = np.linspace(self._prev_width, target_width, n_frames)
            mid = 0.5 * (y[:, 0] + y[:, 1])
            side = 0.5 * (y[:, 0] - y[:, 1]) * w_ramp
            y[:, 0] = mid + side
            y[:, 1] = mid - side
        self._prev_width = target_width

        # ------------------------------------------------------------------
        # Stage 7: Stereo-Linked Dynamic Compressor
        # ------------------------------------------------------------------
        comp_gr_db = 0.0
        if p.comp_ratio > 1.02:
            thresh_lin = _db_to_lin(p.comp_thresh_db)
            makeup_lin = _db_to_lin(p.comp_makeup_db)
            slope = 1.0 - (1.0 / max(1.0, p.comp_ratio))
            sub_blk = 32
            n_chunks = max(1, n_frames // sub_blk)
            att_coeff = math.exp(-sub_blk / (0.004 * self.fs))
            rel_coeff = math.exp(-sub_blk / (0.095 * self.fs))

            det_abs = np.maximum(np.abs(y[:, 0]), np.abs(y[:, 1]))
            chunk_gains = np.empty(n_chunks + 1, dtype=np.float64)
            chunk_gains[0] = self._get_comp_gain(self._comp_env, thresh_lin, slope)
            min_g = 1.0

            for ci in range(n_chunks):
                s0 = ci * sub_blk
                s1 = n_frames if ci == n_chunks - 1 else (ci + 1) * sub_blk
                seg_pk = float(np.max(det_abs[s0:s1]))
                if seg_pk > self._comp_env:
                    self._comp_env = att_coeff * self._comp_env + (1.0 - att_coeff) * seg_pk
                else:
                    self._comp_env = rel_coeff * self._comp_env + (1.0 - rel_coeff) * seg_pk
                g_c = self._get_comp_gain(self._comp_env, thresh_lin, slope)
                chunk_gains[ci + 1] = g_c
                if g_c < min_g:
                    min_g = g_c

            sample_idx = np.linspace(0.0, float(n_chunks), n_frames)
            gain_curve = np.interp(sample_idx, np.arange(n_chunks + 1, dtype=np.float64), chunk_gains)
            y *= (gain_curve * makeup_lin)[:, None]
            comp_gr_db = _lin_to_db(min_g, -48.0)
        else:
            self._comp_env *= 0.9

        # ------------------------------------------------------------------
        # Stage 8: Master Output Gain & Brickwall Soft-Clip Safety Limiter
        # ------------------------------------------------------------------
        target_out_gain = _db_to_lin(p.master_gain_db)
        out_ramp = np.linspace(self._prev_out_gain, target_out_gain, n_frames)[:, None]
        self._prev_out_gain = target_out_gain
        y *= out_ramp

        limiter_gr_db = 0.0
        if p.limiter_on:
            ceil = 0.966  # -0.3 dBFS
            sub_blk = 32
            n_chunks = max(1, n_frames // sub_blk)
            lim_rel = math.exp(-sub_blk / (0.065 * self.fs))
            det = np.maximum(np.abs(y[:, 0]), np.abs(y[:, 1]))
            lim_gains = np.empty(n_chunks + 1, dtype=np.float64)
            lim_gains[0] = self._lim_gain
            min_lg = 1.0
            for ci in range(n_chunks):
                s0 = ci * sub_blk
                s1 = n_frames if ci == n_chunks - 1 else (ci + 1) * sub_blk
                pk = float(np.max(det[s0:s1]))
                needed = ceil / pk if pk > ceil else 1.0
                if needed < self._lim_gain:
                    self._lim_gain = needed
                else:
                    self._lim_gain = lim_rel * self._lim_gain + (1.0 - lim_rel) * needed
                lim_gains[ci + 1] = self._lim_gain
                if self._lim_gain < min_lg:
                    min_lg = self._lim_gain
            sample_idx = np.linspace(0.0, float(n_chunks), n_frames)
            lim_curve = np.interp(sample_idx, np.arange(n_chunks + 1, dtype=np.float64), lim_gains)
            y *= lim_curve[:, None]
            over = np.abs(y) > 0.94
            if np.any(over):
                sgn = np.sign(y[over])
                y[over] = 0.94 * sgn + 0.055 * np.tanh((y[over] - 0.94 * sgn) / 0.055)
            limiter_gr_db = _lin_to_db(min_lg, -48.0)

        out_peak_l = float(np.max(np.abs(y[:, 0])))
        out_peak_r = float(np.max(np.abs(y[:, 1])))
        clip_out = (out_peak_l >= 0.998) or (out_peak_r >= 0.998)

        y = np.clip(y, -1.0, 1.0)
        out_rms_l = float(np.sqrt(np.mean(y[:, 0] ** 2)))
        out_rms_r = float(np.sqrt(np.mean(y[:, 1] ** 2)))

        self._emit_meters(
            x_in, y,
            in_rms_l, in_rms_r, in_peak_l, in_peak_r,
            out_rms_l, out_rms_r, out_peak_l, out_peak_r,
            clip_in, clip_out, comp_gr_db, limiter_gr_db,
            in_bass_rms, t0, n_frames
        )
        return y.astype(np.float32)

    @staticmethod
    def _get_comp_gain(env: float, thresh: float, slope: float) -> float:
        if env <= thresh or env <= 1e-8:
            return 1.0
        return float((thresh / env) ** slope)

    def _fft_band_rms(self, ring: np.ndarray, f_lo: float, f_hi: float) -> float:
        spec = np.abs(np.fft.rfft(ring * self._fft_win)) / self._fft_win_norm
        idx = np.where((self._fft_freqs >= f_lo) & (self._fft_freqs <= f_hi))[0]
        if len(idx) == 0:
            return 0.0
        return float(np.sqrt(np.sum(spec[idx] ** 2) * 0.5))

    def _measure_out_bass(self, y: np.ndarray) -> Tuple[float, float, Optional[np.ndarray]]:
        mono = 0.5 * (y[:, 0] + y[:, 1])
        if HAS_SCIPY:
            sub_b, self._mtr_sub_out_zi = scipy_signal.sosfilt(self._mtr_sub_sos, mono, zi=self._mtr_sub_out_zi)
            pun_b, self._mtr_punch_out_zi = scipy_signal.sosfilt(self._mtr_punch_sos, mono, zi=self._mtr_punch_out_zi)
            sub_rms = float(np.sqrt(np.mean(sub_b ** 2)))
            punch_rms = float(np.sqrt(np.mean(pun_b ** 2)))
            return sub_rms, punch_rms, sub_b
        sub_rms = self._fft_band_rms(self._fft_out_ring, 18.0, 60.0)
        punch_rms = self._fft_band_rms(self._fft_out_ring, 60.0, 150.0)
        return sub_rms, punch_rms, None

    def _compute_fft_bands(self, ring: np.ndarray) -> np.ndarray:
        spec = np.abs(np.fft.rfft(ring * self._fft_win)) / self._fft_win_norm
        bands = np.empty(self.NUM_FFT_BANDS, dtype=np.float64)
        for i, idx in enumerate(self._band_bin_idx):
            val = float(np.sqrt(np.mean(spec[idx] ** 2)))
            bands[i] = _lin_to_db(val, -90.0)
        return bands

    def _emit_meters(
        self,
        x_in: np.ndarray,
        y_out: np.ndarray,
        in_rms_l: float, in_rms_r: float, in_peak_l: float, in_peak_r: float,
        out_rms_l: float, out_rms_r: float, out_peak_l: float, out_peak_r: float,
        clip_in: bool, clip_out: bool,
        comp_gr_db: float, limiter_gr_db: float,
        in_bass_rms: float, t0: float, n_frames: int,
        sub_rms_override: Optional[float] = None,
        punch_rms_override: Optional[float] = None,
        sub_wave_override: Optional[np.ndarray] = None,
    ) -> None:
        out_mono = 0.5 * (y_out[:, 0] + y_out[:, 1])
        if n_frames < self.FFT_SIZE:
            self._fft_out_ring = np.roll(self._fft_out_ring, -n_frames)
            self._fft_out_ring[-n_frames:] = out_mono
        else:
            self._fft_out_ring[:] = out_mono[-self.FFT_SIZE:]

        if sub_rms_override is not None and punch_rms_override is not None:
            sub_rms, punch_rms, sub_wave = sub_rms_override, punch_rms_override, sub_wave_override
        else:
            sub_rms, punch_rms, sub_wave = self._measure_out_bass(y_out)

        total_bass_rms = math.sqrt(sub_rms * sub_rms + punch_rms * punch_rms)
        sub_db = _lin_to_db(sub_rms, -90.0)
        punch_db = _lin_to_db(punch_rms, -90.0)
        total_bass_db = _lin_to_db(total_bass_rms, -90.0)
        in_bass_db = _lin_to_db(in_bass_rms, -90.0)
        bass_delta = (sub_db - in_bass_db) if in_bass_db > -70.0 else 0.0

        fft_out_db = self._compute_fft_bands(self._fft_out_ring)
        fft_in_db = self._compute_fft_bands(self._fft_in_ring)

        step = max(1, n_frames // 256)
        in_m = 0.5 * (x_in[::step, 0] + x_in[::step, 1])[:256]
        out_m = out_mono[::step][:256]
        sub_m = (sub_wave[::step][:256]) if sub_wave is not None else out_m
        l_m = y_out[::step, 0][:256]
        r_m = y_out[::step, 1][:256]

        dt = time.perf_counter() - t0
        block_dur = n_frames / self.fs
        cpu_pct = (dt / max(1e-6, block_dur)) * 100.0

        self.latest_meters = MeterSnapshot(
            in_rms_l=_lin_to_db(in_rms_l),
            in_rms_r=_lin_to_db(in_rms_r),
            in_peak_l=_lin_to_db(in_peak_l),
            in_peak_r=_lin_to_db(in_peak_r),
            out_rms_l=_lin_to_db(out_rms_l),
            out_rms_r=_lin_to_db(out_rms_r),
            out_peak_l=_lin_to_db(out_peak_l),
            out_peak_r=_lin_to_db(out_peak_r),
            sub_bass_db=sub_db,
            punch_bass_db=punch_db,
            total_bass_db=total_bass_db,
            bass_delta_db=bass_delta,
            comp_gr_db=comp_gr_db,
            limiter_gr_db=limiter_gr_db,
            clip_in=clip_in,
            clip_out=clip_out,
            fft_out_db=fft_out_db,
            fft_in_db=fft_in_db,
            scope_in=in_m,
            scope_out=out_m,
            scope_sub=sub_m,
            scope_l=l_m,
            scope_r=r_m,
            cpu_pct=cpu_pct,
            timestamp=time.monotonic(),
        )


# ---------------------------------------------------------------------------
# Ubuntu PulseAudio / PipeWire System Routing Manager
# ---------------------------------------------------------------------------
@dataclass
class AudioSinkInfo:
    index: str
    name: str
    description: str
    state: str
    volume_pct: int
    muted: bool
    is_bluetooth: bool
    sample_spec: str

    @property
    def label(self) -> str:
        prefix = "[BT] " if self.is_bluetooth else "[HW] "
        return f"{prefix}{self.description}"


class PulseRouter:
    """Manages virtual sink creation, default sink routing, stream capture, and clean teardown."""

    def __init__(self) -> None:
        self._env = dict(os.environ)
        self._env["LC_ALL"] = "C"
        self.virtual_module_id: Optional[str] = None
        self.virtual_sink_id: Optional[str] = None
        self.original_default_sink: Optional[str] = None
        self.routing_active: bool = False
        self._cleaned_up: bool = False

    def _run(self, args: List[str], timeout: float = 4.0) -> Tuple[int, str, str]:
        try:
            res = subprocess.run(
                args,
                env=self._env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except Exception as exc:
            return 1, "", str(exc)

    def get_default_sink(self) -> Optional[str]:
        rc, out, _ = self._run(["pactl", "get-default-sink"])
        if rc == 0 and out:
            return out.strip()
        rc, info, _ = self._run(["pactl", "info"])
        if rc == 0:
            for line in info.splitlines():
                if line.startswith("Default Sink:"):
                    return line.split(":", 1)[1].strip()
        return None

    @staticmethod
    def parse_sinks_text(out: str) -> List[AudioSinkInfo]:
        sinks: List[AudioSinkInfo] = []
        blocks = re.split(r"(?m)^Sink #", out)
        for blk in blocks:
            blk = blk.strip()
            if not blk:
                continue
            lines = blk.splitlines()
            idx = lines[0].strip()
            name = ""
            desc = ""
            state = "IDLE"
            vol_pct = 100
            muted = False
            spec = ""
            is_bt = False

            for line in lines[1:]:
                s = line.strip()
                if s.startswith("Name:"):
                    name = s.split(":", 1)[1].strip()
                elif s.startswith("Description:"):
                    desc = s.split(":", 1)[1].strip()
                elif s.startswith("State:"):
                    state = s.split(":", 1)[1].strip()
                elif s.startswith("Mute:"):
                    muted = s.split(":", 1)[1].strip().lower() == "yes"
                elif s.startswith("Sample Specification:"):
                    spec = s.split(":", 1)[1].strip()
                elif s.startswith("Volume:") and "base" not in s.lower():
                    m = re.search(r"(\d+)%", s)
                    if m:
                        vol_pct = int(m.group(1))
                elif "bluez" in s.lower() or 'device.bus = "bluetooth"' in s.lower():
                    is_bt = True

            if not name or name == VIRTUAL_SINK_NAME:
                continue
            if "bluez" in name.lower():
                is_bt = True
            if not desc:
                desc = name
            sinks.append(AudioSinkInfo(
                index=idx,
                name=name,
                description=desc,
                state=state,
                volume_pct=vol_pct,
                muted=muted,
                is_bluetooth=is_bt,
                sample_spec=spec,
            ))

        sinks.sort(key=lambda s: (not s.is_bluetooth, s.description.lower()))
        return sinks

    def list_hardware_sinks(self) -> List[AudioSinkInfo]:
        rc, out, _ = self._run(["pactl", "list", "sinks"])
        if rc != 0 or not out:
            return []
        return self.parse_sinks_text(out)

    def _find_virtual_sink_id(self) -> Optional[str]:
        rc, out, _ = self._run(["pactl", "list", "short", "sinks"])
        if rc != 0:
            return None
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip() == VIRTUAL_SINK_NAME:
                return parts[0].strip()
        return None

    def _unload_stale_virtual_sinks(self) -> None:
        rc, out, _ = self._run(["pactl", "list", "short", "modules"])
        if rc != 0:
            return
        for line in out.splitlines():
            if VIRTUAL_SINK_NAME in line:
                mod_id = line.split("\t")[0].strip()
                if mod_id.isdigit():
                    self._run(["pactl", "unload-module", mod_id])

    def enable_routing(self, target_sink_name: str, pacat_pid: Optional[int] = None) -> Tuple[bool, str]:
        self._cleaned_up = False
        cur_default = self.get_default_sink()
        if cur_default and cur_default != VIRTUAL_SINK_NAME:
            self.original_default_sink = cur_default
        elif not self.original_default_sink:
            self.original_default_sink = target_sink_name

        if self._find_virtual_sink_id() is not None:
            self._unload_stale_virtual_sinks()
            time.sleep(0.08)

        rc, mod_out, err = self._run([
            "pactl", "load-module", "module-null-sink",
            f"sink_name={VIRTUAL_SINK_NAME}",
            f"rate={SAMPLE_RATE}",
            f"channels={CHANNELS}",
            f"sink_properties=device.description={VIRTUAL_SINK_DESC}",
        ])
        if rc != 0:
            rc, mod_out, err = self._run([
                "pactl", "load-module", "module-null-sink",
                f"sink_name={VIRTUAL_SINK_NAME}",
                f"sink_properties=device.description={VIRTUAL_SINK_DESC}",
            ])
        if rc != 0:
            return False, f"Failed creating virtual sink: {err or mod_out}"

        self.virtual_module_id = mod_out.strip()
        self.virtual_sink_id = self._find_virtual_sink_id()
        self._run(["pactl", "set-sink-mute", VIRTUAL_SINK_NAME, "0"])
        self._run(["pactl", "set-sink-volume", VIRTUAL_SINK_NAME, "100%"])
        self._run(["pactl", "set-default-sink", VIRTUAL_SINK_NAME])
        self.routing_active = True

        captured = self.capture_active_streams(target_sink_name, pacat_pid)
        return True, f"Virtual sink active (captured {len(captured)} streams)"

    @staticmethod
    def parse_sink_inputs_text(out: str) -> List[Dict[str, str]]:
        items: List[Dict[str, str]] = []
        blocks = re.split(r"(?m)^Sink Input #", out)
        for blk in blocks:
            blk = blk.strip()
            if not blk:
                continue
            lines = blk.splitlines()
            rec = {
                "id": lines[0].strip(),
                "sink_id": "",
                "app_name": "",
                "proc_bin": "",
                "pid": "",
                "media_name": "",
            }
            for line in lines[1:]:
                s = line.strip()
                if s.startswith("Sink:"):
                    rec["sink_id"] = s.split(":", 1)[1].strip()
                elif s.startswith("application.name ="):
                    rec["app_name"] = s.split("=", 1)[1].strip().strip('"')
                elif s.startswith("application.process.binary ="):
                    rec["proc_bin"] = s.split("=", 1)[1].strip().strip('"')
                elif s.startswith("application.process.id ="):
                    rec["pid"] = s.split("=", 1)[1].strip().strip('"')
                elif s.startswith("media.name ="):
                    rec["media_name"] = s.split("=", 1)[1].strip().strip('"')
            items.append(rec)
        return items

    def capture_active_streams(self, target_sink_name: str, pacat_pid: Optional[int] = None) -> List[str]:
        """Move all non-PyAmp sink-inputs to virtual sink, and guard PyAmp output against loops."""
        if not self.routing_active:
            return []

        if self.virtual_sink_id is None:
            self.virtual_sink_id = self._find_virtual_sink_id()
        if self.virtual_sink_id is None:
            return []

        rc, out, _ = self._run(["pactl", "list", "sink-inputs"])
        if rc != 0 or not out:
            return []

        captured_names: List[str] = []
        for si in self.parse_sink_inputs_text(out):
            si_id = si["id"]
            sink_id = si["sink_id"]
            is_pyamp_out = (
                (pacat_pid is not None and si["pid"] == str(pacat_pid))
                or si["app_name"] == PACAT_CLIENT_NAME
                or si["media_name"] == PACAT_STREAM_NAME
            )
            if is_pyamp_out:
                # CRITICAL: Prevent audio feedback loop! Keep PyAmp's output pinned to hardware sink
                if sink_id == self.virtual_sink_id and target_sink_name:
                    self._run(["pactl", "move-sink-input", si_id, target_sink_name])
                continue

            label = si["app_name"] or si["proc_bin"] or f"Stream#{si_id}"
            if sink_id != self.virtual_sink_id:
                rc_mv, _, _ = self._run(["pactl", "move-sink-input", si_id, VIRTUAL_SINK_NAME])
                if rc_mv == 0:
                    captured_names.append(label)
            else:
                captured_names.append(label)

        return captured_names

    def set_hardware_volume(self, sink_name: str, pct: int) -> None:
        pct = max(0, min(150, int(pct)))
        self._run(["pactl", "set-sink-mute", sink_name, "0"])
        self._run(["pactl", "set-sink-volume", sink_name, f"{pct}%"])

    def disable_routing(self, restore_sink: Optional[str] = None) -> None:
        if self._cleaned_up and not self.routing_active:
            return
        self.routing_active = False

        dest = restore_sink or self.original_default_sink
        if dest == VIRTUAL_SINK_NAME:
            dest = None
        if not dest:
            hw = self.list_hardware_sinks()
            if hw:
                dest = hw[0].name

        if dest:
            self._run(["pactl", "set-default-sink", dest])
            rc, out, _ = self._run(["pactl", "list", "short", "sink-inputs"])
            if rc == 0 and out:
                for line in out.splitlines():
                    parts = line.split("\t")
                    if parts and parts[0].strip().isdigit():
                        self._run(["pactl", "move-sink-input", parts[0].strip(), dest])

        if self.virtual_module_id and self.virtual_module_id.isdigit():
            self._run(["pactl", "unload-module", self.virtual_module_id])
        self._unload_stale_virtual_sinks()
        self.virtual_module_id = None
        self.virtual_sink_id = None
        self._cleaned_up = True


# ---------------------------------------------------------------------------
# Threaded Real-Time Audio Bridge (parec -> AudioDSP -> pacat)
# ---------------------------------------------------------------------------
class AudioBridge:
    """Streams float32 stereo audio between PulseAudio/PipeWire monitor and target speaker."""

    def __init__(self, dsp: AudioDSP) -> None:
        self.dsp = dsp
        self.block_frames = 1024
        self.keep_bt_awake = True

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._parec: Optional[subprocess.Popen] = None
        self._pacat: Optional[subprocess.Popen] = None
        self._source_name: str = f"{VIRTUAL_SINK_NAME}.monitor"
        self._sink_name: str = ""
        self._lock = threading.Lock()
        self.last_error: str = ""
        self.is_streaming_audio: bool = False

    @property
    def pacat_pid(self) -> Optional[int]:
        p = self._pacat
        return p.pid if p is not None and p.poll() is None else None

    def start(self, source_name: str, sink_name: str, block_frames: int = 1024) -> None:
        self.stop()
        with self._lock:
            self._source_name = source_name
            self._sink_name = sink_name
            self.block_frames = block_frames
            self.last_error = ""
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, name="PyAmpAudioThread", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            parec = self._parec
            pacat = self._pacat
            self._parec = None
            self._pacat = None

        for proc in (parec, pacat):
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        for proc in (parec, pacat):
            if proc is not None:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.2)
        self._thread = None
        self.is_streaming_audio = False

    def _spawn_processes(self) -> Tuple[subprocess.Popen, subprocess.Popen]:
        latency_ms = max(10, int(round((self.block_frames / SAMPLE_RATE) * 1000)))
        env_rec = dict(os.environ)
        env_rec["LC_ALL"] = "C"
        env_rec["PULSE_LATENCY_MSEC"] = str(latency_ms)

        env_play = dict(os.environ)
        env_play["LC_ALL"] = "C"
        env_play["PULSE_LATENCY_MSEC"] = str(latency_ms + 5)
        env_play["PULSE_SINK"] = self._sink_name

        parec_cmd = [
            "parec",
            "--raw",
            "--format=float32le",
            f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}",
            f"--latency-msec={latency_ms}",
            f"--device={self._source_name}",
            "--client-name=PyAmp_Capture",
            "--stream-name=PyAmp_DSP_In",
        ]
        pacat_cmd = [
            "pacat",
            "--playback",
            "--raw",
            "--format=float32le",
            f"--rate={SAMPLE_RATE}",
            f"--channels={CHANNELS}",
            f"--latency-msec={latency_ms + 5}",
            f"--device={self._sink_name}",
            f"--client-name={PACAT_CLIENT_NAME}",
            f"--stream-name={PACAT_STREAM_NAME}",
        ]

        parec = subprocess.Popen(
            parec_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env_rec,
        )
        pacat = subprocess.Popen(
            pacat_cmd,
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env_play,
        )
        return parec, pacat

    def _run_loop(self) -> None:
        while self._running:
            try:
                parec, pacat = self._spawn_processes()
                self._parec = parec
                self._pacat = pacat
            except Exception as exc:
                self.last_error = f"Audio spawn failed: {exc}"
                time.sleep(0.5)
                continue

            if parec.stdout is None or pacat.stdin is None:
                self.last_error = "Pipe handles unavailable"
                break

            fd = parec.stdout.fileno()
            os.set_blocking(fd, False)
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_READ)

            block_bytes = self.block_frames * CHANNELS * 4
            block_dur = self.block_frames / SAMPLE_RATE
            rx_buf = bytearray()
            silence_in = np.zeros((self.block_frames, CHANNELS), dtype=np.float32)
            last_data_t = time.monotonic()
            next_idle_tick = time.monotonic() + block_dur

            try:
                while self._running:
                    if parec.poll() is not None or pacat.poll() is not None:
                        err_msg = ""
                        if parec.stderr:
                            try:
                                err_msg += parec.stderr.read().decode(errors="ignore").strip()
                            except Exception:
                                pass
                        if pacat.stderr:
                            try:
                                err_msg += " " + pacat.stderr.read().decode(errors="ignore").strip()
                            except Exception:
                                pass
                        self.last_error = err_msg.strip() or "Audio stream restarted"
                        break

                    events = sel.select(timeout=block_dur)
                    if events:
                        eof = False
                        while True:
                            try:
                                chunk = os.read(fd, 65536)
                            except BlockingIOError:
                                break
                            if chunk == b"":
                                eof = True
                                break
                            rx_buf.extend(chunk)
                            last_data_t = time.monotonic()
                        if eof:
                            break

                        # Cap backlog to prevent multi-second latency drift
                        max_keep = block_bytes * 5
                        if len(rx_buf) > max_keep:
                            keep = block_bytes * 2
                            drop = len(rx_buf) - keep
                            drop -= drop % (CHANNELS * 4)
                            if drop > 0:
                                del rx_buf[:drop]

                        while len(rx_buf) >= block_bytes and self._running:
                            raw_bytes = bytes(rx_buf[:block_bytes])
                            del rx_buf[:block_bytes]
                            arr = np.frombuffer(raw_bytes, dtype="<f4").reshape(self.block_frames, CHANNELS)
                            self.is_streaming_audio = (
                                float(np.max(np.abs(arr))) > 1e-6 or self.dsp.params.test_signal != "OFF"
                            )
                            processed = self.dsp.process_block(arr)
                            try:
                                pacat.stdin.write(processed.tobytes())
                            except BrokenPipeError:
                                raise
                        next_idle_tick = time.monotonic() + block_dur
                    else:
                        now = time.monotonic()
                        if now - last_data_t > 0.12:
                            self.is_streaming_audio = self.dsp.params.test_signal != "OFF"
                        if now >= next_idle_tick:
                            next_idle_tick = now + block_dur
                            if self.dsp.params.test_signal != "OFF" or self.keep_bt_awake:
                                processed = self.dsp.process_block(silence_in)
                                try:
                                    pacat.stdin.write(processed.tobytes())
                                except BrokenPipeError:
                                    raise
                            else:
                                self.dsp.process_block(silence_in)
            except Exception as exc:
                if self._running:
                    self.last_error = f"Audio loop error: {exc}"
            finally:
                sel.close()
                for proc in (parec, pacat):
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.3)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

            if self._running:
                time.sleep(0.35)


# ---------------------------------------------------------------------------
# Custom Studio Hardware Widgets (Tkinter Canvas)
# ---------------------------------------------------------------------------
class RotaryKnob(tk.Canvas):
    """Tactile hardware rotary knob with glowing arc, drag/wheel/double-click reset."""

    def __init__(
        self,
        parent: tk.Widget,
        label: str,
        min_val: float,
        max_val: float,
        default_val: float,
        unit: str = "",
        fmt: str = "{:.1f}",
        accent: str = C_CYAN,
        size: int = 48,
        on_change: Optional[Callable[[float], None]] = None,
        discrete_values: Optional[List[float]] = None,
    ) -> None:
        super().__init__(
            parent,
            width=size + 18,
            height=size + 36,
            bg=C_PANEL,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.label_text = label
        self.min_val = min_val
        self.max_val = max_val
        self.default_val = default_val
        self.value = default_val
        self.unit = unit
        self.fmt = fmt
        self.accent = accent
        self.size = size
        self.on_change = on_change
        self.discrete_values = discrete_values

        self._drag_y = 0
        self._drag_start_val = default_val

        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<Double-Button-1>", self._on_reset)
        self.bind("<Button-3>", self._on_reset)
        self.bind("<Button-4>", lambda e: self._nudge(1, e.state))
        self.bind("<Button-5>", lambda e: self._nudge(-1, e.state))
        self.bind("<MouseWheel>", lambda e: self._nudge(1 if e.delta > 0 else -1, e.state))

        self._draw()

    def set_value(self, val: float, trigger: bool = False) -> None:
        if self.discrete_values:
            val = min(self.discrete_values, key=lambda v: abs(v - val))
        else:
            val = max(self.min_val, min(self.max_val, float(val)))
        self.value = val
        self._draw()
        if trigger and self.on_change:
            self.on_change(self.value)

    def _norm(self) -> float:
        if self.discrete_values:
            idx = self.discrete_values.index(min(self.discrete_values, key=lambda v: abs(v - self.value)))
            return idx / max(1, len(self.discrete_values) - 1)
        span = self.max_val - self.min_val
        return (self.value - self.min_val) / span if span > 0 else 0.0

    def _on_press(self, event: tk.Event) -> None:
        self._drag_y = event.y
        self._drag_start_val = self.value

    def _on_drag(self, event: tk.Event) -> None:
        dy = self._drag_y - event.y
        fine = 0.25 if (event.state & 0x0001) else 1.0
        if self.discrete_values:
            step_px = 24
            idx0 = self.discrete_values.index(min(self.discrete_values, key=lambda v: abs(v - self._drag_start_val)))
            new_idx = max(0, min(len(self.discrete_values) - 1, idx0 + int(round(dy / step_px))))
            self.set_value(self.discrete_values[new_idx], trigger=True)
        else:
            span = self.max_val - self.min_val
            delta = (dy / 140.0) * span * fine
            self.set_value(self._drag_start_val + delta, trigger=True)

    def _nudge(self, direction: int, state: int) -> None:
        if self.discrete_values:
            idx = self.discrete_values.index(min(self.discrete_values, key=lambda v: abs(v - self.value)))
            idx = max(0, min(len(self.discrete_values) - 1, idx + direction))
            self.set_value(self.discrete_values[idx], trigger=True)
        else:
            fine = 0.25 if (state & 0x0001) else 1.0
            step = (self.max_val - self.min_val) * 0.025 * fine
            self.set_value(self.value + direction * step, trigger=True)

    def _on_reset(self, _event: tk.Event) -> None:
        self.set_value(self.default_val, trigger=True)

    def _format_value(self) -> str:
        if self.discrete_values and self.value <= 0.5:
            return "OFF"
        val_str = self.fmt.format(self.value)
        return f"{val_str}{self.unit}"

    def _draw(self) -> None:
        self.delete("all")
        w = int(self["width"])
        cx = w / 2.0
        cy = 16 + self.size / 2.0
        r = self.size / 2.0 - 4.0

        self.create_text(cx, 7, text=self.label_text, fill=C_MUTED, font=("TkDefaultFont", 7, "bold"))

        for i in range(11):
            frac = i / 10.0
            ang = math.radians(225.0 - frac * 270.0)
            x1 = cx + (r + 3.0) * math.cos(ang)
            y1 = cy - (r + 3.0) * math.sin(ang)
            x2 = cx + (r + 5.5) * math.cos(ang)
            y2 = cy - (r + 5.5) * math.sin(ang)
            col = self.accent if frac <= self._norm() + 0.01 else "#2A3447"
            self.create_line(x1, y1, x2, y2, fill=col, width=1.3)

        bbox = (cx - r - 1, cy - r - 1, cx + r + 1, cy + r + 1)
        self.create_arc(*bbox, start=225, extent=-270, style="arc", outline="#1F2838", width=3.5)

        norm = self._norm()
        if self.min_val < 0 < self.max_val:
            zero_norm = (0.0 - self.min_val) / (self.max_val - self.min_val)
            start_deg = 225.0 - zero_norm * 270.0
            extent_deg = -(norm - zero_norm) * 270.0
        else:
            start_deg = 225.0
            extent_deg = -norm * 270.0

        if abs(extent_deg) > 0.5:
            self.create_arc(*bbox, start=start_deg, extent=extent_deg, style="arc", outline=self.accent, width=3.5)

        r_cap = r - 3.5
        self.create_oval(
            cx - r_cap, cy - r_cap, cx + r_cap, cy + r_cap,
            fill="#1D2534", outline="#34425B", width=1.5
        )
        self.create_oval(
            cx - r_cap + 2.5, cy - r_cap + 2.5, cx + r_cap - 2.5, cy + r_cap - 2.5,
            fill="#141A26", outline="#0B0F17", width=1
        )

        ang = math.radians(225.0 - norm * 270.0)
        px0 = cx + (r_cap * 0.25) * math.cos(ang)
        py0 = cy - (r_cap * 0.25) * math.sin(ang)
        px1 = cx + (r_cap * 0.82) * math.cos(ang)
        py1 = cy - (r_cap * 0.82) * math.sin(ang)
        self.create_line(px0, py0, px1, py1, fill=self.accent, width=2.2, capstyle=tk.ROUND)

        self.create_text(
            cx, cy + r + 13,
            text=self._format_value(),
            fill=C_TEXT,
            font=("TkFixedFont", 7, "bold"),
        )


class EqFader(tk.Canvas):
    """Vertical illuminated graphic EQ fader (-12 to +12 dB)."""

    def __init__(
        self,
        parent: tk.Widget,
        freq_label: str,
        default_val: float = 0.0,
        on_change: Optional[Callable[[float], None]] = None,
    ) -> None:
        super().__init__(
            parent,
            width=44,
            height=150,
            bg=C_PANEL,
            highlightthickness=0,
            bd=0,
            cursor="sb_v_double_arrow",
        )
        self.freq_label = freq_label
        self.default_val = default_val
        self.value = default_val
        self.on_change = on_change
        self.min_val = -12.0
        self.max_val = 12.0

        self.bind("<Button-1>", self._on_click_drag)
        self.bind("<B1-Motion>", self._on_click_drag)
        self.bind("<Double-Button-1>", self._on_reset)
        self.bind("<Button-3>", self._on_reset)
        self.bind("<Button-4>", lambda e: self._nudge(0.5))
        self.bind("<Button-5>", lambda e: self._nudge(-0.5))
        self.bind("<MouseWheel>", lambda e: self._nudge(0.5 if e.delta > 0 else -0.5))

        self._draw()

    def set_value(self, val: float, trigger: bool = False) -> None:
        self.value = max(self.min_val, min(self.max_val, round(float(val) * 2.0) / 2.0))
        self._draw()
        if trigger and self.on_change:
            self.on_change(self.value)

    def _on_click_drag(self, event: tk.Event) -> None:
        top, bot = 22.0, 122.0
        y = max(top, min(bot, float(event.y)))
        frac = 1.0 - (y - top) / (bot - top)
        val = self.min_val + frac * (self.max_val - self.min_val)
        self.set_value(val, trigger=True)

    def _nudge(self, delta: float) -> None:
        self.set_value(self.value + delta, trigger=True)

    def _on_reset(self, _event: tk.Event) -> None:
        self.set_value(0.0, trigger=True)

    def _draw(self) -> None:
        self.delete("all")
        cx = 22.0
        top, bot = 22.0, 122.0
        mid = (top + bot) * 0.5

        sign = "+" if self.value > 0.05 else ""
        col_txt = C_ORANGE if self.value > 0.5 else (C_CYAN if self.value < -0.5 else C_MUTED)
        self.create_text(cx, 9, text=f"{sign}{self.value:.1f}", fill=col_txt, font=("TkFixedFont", 7, "bold"))

        self.create_rectangle(cx - 3, top, cx + 3, bot, fill="#070A10", outline="#202A3C")
        self.create_line(cx - 10, mid, cx + 10, mid, fill="#384660", width=1)

        frac = (self.value - self.min_val) / (self.max_val - self.min_val)
        ky = bot - frac * (bot - top)

        if self.value >= 0:
            self.create_rectangle(cx - 2, ky, cx + 2, mid, fill=C_ORANGE, outline="")
        else:
            self.create_rectangle(cx - 2, mid, cx + 2, ky, fill=C_CYAN, outline="")

        self.create_rectangle(cx - 10, ky - 5, cx + 10, ky + 5, fill="#2A3447", outline="#526485", width=1)
        self.create_line(cx - 7, ky, cx + 7, ky, fill=C_TEXT, width=1.4)
        self.create_text(cx, 138, text=self.freq_label, fill=C_TEXT, font=("TkDefaultFont", 8, "bold"))


class StereoMeterBay(tk.Canvas):
    """High-precision vertical LED stereo Gain + GR meters (IN L/R, GR, OUT L/R)."""

    SEGMENTS = 24
    DB_MIN = -60.0
    DB_MAX = 0.0

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(
            parent,
            width=216,
            height=225,
            bg=C_WELL,
            highlightthickness=1,
            highlightbackground=C_BORDER,
        )
        self._peak_hold = {"in_l": -90.0, "in_r": -90.0, "out_l": -90.0, "out_r": -90.0}
        self._peak_timer = {"in_l": 0.0, "in_r": 0.0, "out_l": 0.0, "out_r": 0.0}
        self._clip_timer = {"in": 0.0, "out": 0.0}
        self._smooth = {"in_l": -90.0, "in_r": -90.0, "out_l": -90.0, "out_r": -90.0, "gr": 0.0}

        self._bars: Dict[str, List[int]] = {}
        self._peak_lines: Dict[str, int] = {}
        self._clip_leds: Dict[str, int] = {}
        self._db_texts: Dict[str, int] = {}
        self._lim_led: int = 0

        self._build_scene()

    def _seg_color(self, idx: int, gr_mode: bool = False) -> Tuple[str, str]:
        if gr_mode:
            if idx < 8:
                return C_AMBER, "#2A1F0A"
            return C_RED, "#2A0C12"
        frac = idx / (self.SEGMENTS - 1)
        if frac < 0.65:
            return C_GREEN, "#0A261B"
        if frac < 0.85:
            return C_AMBER, "#2A1E08"
        return C_RED, "#2D0C14"

    def _build_scene(self) -> None:
        self.delete("all")
        self.create_text(108, 12, text="GAIN & DYNAMICS METERS", fill=C_MUTED, font=("TkDefaultFont", 8, "bold"))

        cols = [
            ("in_l", 26, "IN L", False),
            ("in_r", 50, "IN R", False),
            ("gr", 108, "GR", True),
            ("out_l", 166, "OUT L", False),
            ("out_r", 190, "OUT R", False),
        ]
        y_top = 38
        y_bot = 194
        seg_h = (y_bot - y_top) / self.SEGMENTS

        for db_mark in (0, -6, -12, -24, -48):
            frac = (db_mark - self.DB_MIN) / (self.DB_MAX - self.DB_MIN)
            ym = y_bot - frac * (y_bot - y_top)
            self.create_text(79, ym, text=str(db_mark), fill=C_DIM, font=("TkFixedFont", 7))
            self.create_text(137, ym, text=str(db_mark), fill=C_DIM, font=("TkFixedFont", 7))

        for key, x, title, gr_mode in cols:
            segs = []
            for i in range(self.SEGMENTS):
                if gr_mode:
                    sy0 = y_top + i * seg_h + 1
                    sy1 = y_top + (i + 1) * seg_h - 1
                else:
                    sy1 = y_bot - i * seg_h - 1
                    sy0 = y_bot - (i + 1) * seg_h + 1
                _, off_col = self._seg_color(i, gr_mode)
                rid = self.create_rectangle(x - 7, sy0, x + 7, sy1, fill=off_col, outline="")
                segs.append(rid)
            self._bars[key] = segs
            self.create_text(x, y_bot + 10, text=title, fill=C_MUTED, font=("TkDefaultFont", 7, "bold"))
            if not gr_mode:
                pl = self.create_line(x - 7, y_bot, x + 7, y_bot, fill=C_CYAN, width=2)
                self._peak_lines[key] = pl

        self._clip_leds["in"] = self.create_rectangle(19, 24, 57, 33, fill="#2A0C12", outline="#3F151E")
        self.create_text(38, 28.5, text="CLIP", fill="#9CA3AF", font=("TkDefaultFont", 6, "bold"))

        self._lim_led = self.create_rectangle(90, 24, 126, 33, fill="#2A1D08", outline="#443010")
        self.create_text(108, 28.5, text="LIMIT", fill="#9CA3AF", font=("TkDefaultFont", 6, "bold"))

        self._clip_leds["out"] = self.create_rectangle(159, 24, 197, 33, fill="#2A0C12", outline="#3F151E")
        self.create_text(178, 28.5, text="CLIP", fill="#9CA3AF", font=("TkDefaultFont", 6, "bold"))

        self._db_texts["in"] = self.create_text(38, 215, text="-inf", fill=C_CYAN, font=("TkFixedFont", 7, "bold"))
        self._db_texts["gr"] = self.create_text(108, 215, text="0.0dB", fill=C_AMBER, font=("TkFixedFont", 7, "bold"))
        self._db_texts["out"] = self.create_text(178, 215, text="-inf", fill=C_GREEN, font=("TkFixedFont", 7, "bold"))

    def update_meters(self, m: MeterSnapshot, stale: bool) -> None:
        now = time.monotonic()
        y_top, y_bot = 38.0, 194.0

        targets = {
            "in_l": -90.0 if stale else m.in_rms_l,
            "in_r": -90.0 if stale else m.in_rms_r,
            "out_l": -90.0 if stale else m.out_rms_l,
            "out_r": -90.0 if stale else m.out_rms_r,
        }
        peaks = {
            "in_l": -90.0 if stale else m.in_peak_l,
            "in_r": -90.0 if stale else m.in_peak_r,
            "out_l": -90.0 if stale else m.out_peak_l,
            "out_r": -90.0 if stale else m.out_peak_r,
        }

        for k, tgt in targets.items():
            cur = self._smooth[k]
            self._smooth[k] = tgt if tgt > cur else max(tgt, cur - 2.2)
            lit = int(((self._smooth[k] - self.DB_MIN) / (self.DB_MAX - self.DB_MIN)) * self.SEGMENTS)
            for idx, rid in enumerate(self._bars[k]):
                on_col, off_col = self._seg_color(idx, False)
                self.itemconfig(rid, fill=on_col if idx < lit else off_col)

            pk = peaks[k]
            if pk >= self._peak_hold[k] or now - self._peak_timer[k] > 1.2:
                self._peak_hold[k] = pk
                self._peak_timer[k] = now
            else:
                self._peak_hold[k] = max(-90.0, self._peak_hold[k] - 0.6)

            p_frac = max(0.0, min(1.0, (self._peak_hold[k] - self.DB_MIN) / (self.DB_MAX - self.DB_MIN)))
            py = y_bot - p_frac * (y_bot - y_top)
            x0, _, x1, _ = self.coords(self._peak_lines[k])
            self.coords(self._peak_lines[k], x0, py, x1, py)

        total_gr = 0.0 if stale else min(0.0, m.comp_gr_db + m.limiter_gr_db)
        self._smooth["gr"] = total_gr if total_gr < self._smooth["gr"] else min(0.0, self._smooth["gr"] + 0.9)
        gr_lit = int((min(24.0, abs(self._smooth["gr"])) / 24.0) * self.SEGMENTS)
        for idx, rid in enumerate(self._bars["gr"]):
            on_col, off_col = self._seg_color(idx, True)
            self.itemconfig(rid, fill=on_col if idx < gr_lit else off_col)

        if not stale and m.clip_in:
            self._clip_timer["in"] = now + 0.9
        if not stale and m.clip_out:
            self._clip_timer["out"] = now + 0.9
        self.itemconfig(self._clip_leds["in"], fill=C_RED if now < self._clip_timer["in"] else "#2A0C12")
        self.itemconfig(self._clip_leds["out"], fill=C_RED if now < self._clip_timer["out"] else "#2A0C12")
        lim_active = (not stale) and (m.limiter_gr_db < -0.25)
        self.itemconfig(self._lim_led, fill=C_AMBER if lim_active else "#2A1D08")

        in_max = max(self._peak_hold["in_l"], self._peak_hold["in_r"])
        out_max = max(self._peak_hold["out_l"], self._peak_hold["out_r"])
        self.itemconfig(self._db_texts["in"], text="-inf" if in_max < -75 else f"{in_max:+.1f}")
        self.itemconfig(self._db_texts["gr"], text=f"{self._smooth['gr']:.1f}dB")
        self.itemconfig(self._db_texts["out"], text="-inf" if out_max < -75 else f"{out_max:+.1f}")


class BassMeterPanel(tk.Canvas):
    """Dedicated Analog-Digital Bass Power Meter: VU Needle + Sub/Punch LEDs + Boost Delta."""

    SEGS = 16

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(
            parent,
            width=286,
            height=225,
            bg=C_WELL,
            highlightthickness=1,
            highlightbackground=C_BORDER,
        )
        self._sub_s = -90.0
        self._punch_s = -90.0
        self._total_s = -90.0
        self._delta_s = 0.0

        self._needle = 0
        self._halo = 0
        self._sub_segs: List[int] = []
        self._punch_segs: List[int] = []
        self._txt_sub = 0
        self._txt_punch = 0
        self._txt_delta = 0
        self._txt_impact = 0

        self._build_scene()

    def _build_scene(self) -> None:
        self.delete("all")
        self.create_text(143, 12, text="BASS IMPACT & SUB METER", fill=C_ORANGE, font=("TkDefaultFont", 8, "bold"))

        cx, cy = 143.0, 122.0
        r = 76.0

        self._halo = self.create_oval(
            cx - r - 6, cy - r - 6, cx + r + 6, cy + r + 6,
            outline="#28160B", width=3
        )

        self.create_arc(
            cx - r, cy - r, cx + r, cy + r,
            start=145, extent=-110, style="arc", outline="#28334A", width=7
        )
        self.create_arc(
            cx - r, cy - r, cx + r, cy + r,
            start=62, extent=-27, style="arc", outline=C_ORANGE, width=7
        )

        for db_val, lbl in ((-48, "-48"), (-36, "-36"), (-24, "-24"), (-12, "-12"), (-6, "-6"), (0, "0dB")):
            frac = (db_val + 50.0) / 50.0
            ang = math.radians(145.0 - frac * 110.0)
            tx = cx + (r - 15) * math.cos(ang)
            ty = cy - (r - 15) * math.sin(ang)
            x1 = cx + (r - 4) * math.cos(ang)
            y1 = cy - (r - 4) * math.sin(ang)
            x2 = cx + (r + 4) * math.cos(ang)
            y2 = cy - (r + 4) * math.sin(ang)
            self.create_line(x1, y1, x2, y2, fill=C_ORANGE if db_val >= -12 else C_MUTED, width=1.4)
            self.create_text(tx, ty, text=lbl, fill=C_MUTED, font=("TkFixedFont", 7))

        self._needle = self.create_line(cx, cy, cx - 52, cy - 38, fill=C_ORANGE, width=2.5, capstyle=tk.ROUND)
        self.create_oval(cx - 6, cy - 6, cx + 6, cy + 6, fill="#2A3447", outline=C_ORANGE, width=1.5)

        self._txt_impact = self.create_text(cx, cy - 22, text="-inf dB", fill=C_TEXT, font=("TkFixedFont", 9, "bold"))
        self._txt_delta = self.create_text(cx, cy + 16, text="BOOST Δ: +0.0 dB", fill=C_CYAN, font=("TkFixedFont", 8, "bold"))

        bar_x0, bar_x1 = 80.0, 232.0
        seg_w = (bar_x1 - bar_x0) / self.SEGS

        self.create_text(40, 166, text="SUB <60Hz", fill=C_MAGENTA, font=("TkDefaultFont", 7, "bold"))
        for i in range(self.SEGS):
            sx0 = bar_x0 + i * seg_w + 1
            sx1 = bar_x0 + (i + 1) * seg_w - 1
            rid = self.create_rectangle(sx0, 159, sx1, 173, fill="#1E1025", outline="")
            self._sub_segs.append(rid)
        self._txt_sub = self.create_text(258, 166, text="-inf", fill=C_MAGENTA, font=("TkFixedFont", 7, "bold"))

        self.create_text(40, 194, text="PUNCH <150", fill=C_ORANGE, font=("TkDefaultFont", 7, "bold"))
        for i in range(self.SEGS):
            sx0 = bar_x0 + i * seg_w + 1
            sx1 = bar_x0 + (i + 1) * seg_w - 1
            rid = self.create_rectangle(sx0, 187, sx1, 201, fill="#26160A", outline="")
            self._punch_segs.append(rid)
        self._txt_punch = self.create_text(258, 194, text="-inf", fill=C_ORANGE, font=("TkFixedFont", 7, "bold"))

    def update_meters(self, m: MeterSnapshot, stale: bool) -> None:
        sub_t = -90.0 if stale else m.sub_bass_db
        pun_t = -90.0 if stale else m.punch_bass_db
        tot_t = -90.0 if stale else m.total_bass_db
        dlt_t = 0.0 if stale else m.bass_delta_db

        self._sub_s = sub_t if sub_t > self._sub_s else max(sub_t, self._sub_s - 2.0)
        self._punch_s = pun_t if pun_t > self._punch_s else max(pun_t, self._punch_s - 2.0)
        self._total_s = tot_t if tot_t > self._total_s else max(tot_t, self._total_s - 1.8)
        self._delta_s = 0.78 * self._delta_s + 0.22 * dlt_t

        cx, cy, r = 143.0, 122.0, 66.0
        frac = max(0.0, min(1.0, (self._total_s + 50.0) / 50.0))
        ang = math.radians(145.0 - frac * 110.0)
        self.coords(self._needle, cx, cy, cx + r * math.cos(ang), cy - r * math.sin(ang))

        halo_w = 2 + int(frac * 5)
        halo_col = C_RED if frac > 0.85 else (C_ORANGE if frac > 0.45 else "#3E210C")
        self.itemconfig(self._halo, width=halo_w, outline=halo_col)

        self.itemconfig(self._txt_impact, text="-inf dB" if self._total_s < -75 else f"{self._total_s:+.1f} dB")
        d_sign = "+" if self._delta_s >= 0 else ""
        self.itemconfig(self._txt_delta, text=f"BOOST Δ: {d_sign}{self._delta_s:.1f} dB")

        sub_lit = int(max(0.0, min(1.0, (self._sub_s + 55.0) / 52.0)) * self.SEGS)
        for idx, rid in enumerate(self._sub_segs):
            col = C_RED if idx >= 13 else C_MAGENTA
            self.itemconfig(rid, fill=col if idx < sub_lit else "#1E1025")
        self.itemconfig(self._txt_sub, text="-inf" if self._sub_s < -75 else f"{self._sub_s:+.0f}dB")

        pun_lit = int(max(0.0, min(1.0, (self._punch_s + 55.0) / 52.0)) * self.SEGS)
        for idx, rid in enumerate(self._punch_segs):
            col = C_RED if idx >= 13 else C_ORANGE
            self.itemconfig(rid, fill=col if idx < pun_lit else "#26160A")
        self.itemconfig(self._txt_punch, text="-inf" if self._punch_s < -75 else f"{self._punch_s:+.0f}dB")


class SpectrumAndScopePanel(tk.Frame):
    """Right visualizer bay: 48-Band Log FFT Spectrum Analyzer + Switchable Oscilloscope."""

    BANDS = AudioDSP.NUM_FFT_BANDS

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, bg=C_PANEL)
        self.scope_mode = tk.StringVar(value="IN vs OUT")
        self.show_eq_curve = tk.BooleanVar(value=True)
        self.show_ghost_in = tk.BooleanVar(value=True)

        bar = tk.Frame(self, bg=C_PANEL)
        bar.pack(fill="x", padx=2, pady=(0, 3))

        tk.Label(bar, text="SPECTRUM & SCOPE", bg=C_PANEL, fg=C_MUTED, font=("TkDefaultFont", 8, "bold")).pack(side="left", padx=4)

        tk.Checkbutton(
            bar, text="EQ Curve", variable=self.show_eq_curve,
            bg=C_PANEL, fg=C_AMBER, selectcolor=C_WELL, activebackground=C_PANEL,
            activeforeground=C_AMBER, font=("TkDefaultFont", 8)
        ).pack(side="left", padx=5)

        tk.Checkbutton(
            bar, text="Raw Ghost", variable=self.show_ghost_in,
            bg=C_PANEL, fg=C_CYAN, selectcolor=C_WELL, activebackground=C_PANEL,
            activeforeground=C_CYAN, font=("TkDefaultFont", 8)
        ).pack(side="left", padx=4)

        for mode in ("IN vs OUT", "SUB WAVE", "PHASE XY"):
            rb = tk.Radiobutton(
                bar, text=mode, variable=self.scope_mode, value=mode,
                indicatoron=False, bg="#1C2434", fg=C_MUTED, selectcolor=C_BLUE,
                activebackground="#273248", activeforeground=C_TEXT,
                bd=0, padx=6, pady=1, font=("TkDefaultFont", 7, "bold")
            )
            rb.pack(side="right", padx=2)

        split = tk.Frame(self, bg=C_PANEL)
        split.pack(fill="both", expand=True)
        split.columnconfigure(0, weight=3)
        split.columnconfigure(1, weight=2)
        split.rowconfigure(0, weight=1)

        self.spec_canvas = tk.Canvas(
            split, width=380, height=200, bg=C_WELL,
            highlightthickness=1, highlightbackground=C_BORDER
        )
        self.spec_canvas.grid(row=0, column=0, sticky="nsew", padx=(0, 4))

        self.scope_canvas = tk.Canvas(
            split, width=230, height=200, bg=C_WELL,
            highlightthickness=1, highlightbackground=C_BORDER
        )
        self.scope_canvas.grid(row=0, column=1, sticky="nsew")

        self._spec_smooth = np.full(self.BANDS, -90.0, dtype=np.float64)
        self._spec_peaks = np.full(self.BANDS, -90.0, dtype=np.float64)
        self._spec_ghost = np.full(self.BANDS, -90.0, dtype=np.float64)

        self._spec_bars: List[int] = []
        self._spec_caps: List[int] = []
        self._ghost_line = 0
        self._eq_curve_line = 0
        self._spec_w = 0
        self._spec_h = 0

        self._scope_line_in = 0
        self._scope_line_out = 0
        self._scope_w = 0
        self._scope_h = 0

        self.spec_canvas.bind("<Configure>", lambda _e: self._rebuild_spec())
        self.scope_canvas.bind("<Configure>", lambda _e: self._rebuild_scope())

    def _rebuild_spec(self) -> None:
        c = self.spec_canvas
        w = max(200, c.winfo_width())
        h = max(120, c.winfo_height())
        if w == self._spec_w and h == self._spec_h:
            return
        self._spec_w, self._spec_h = w, h
        c.delete("all")
        self._spec_bars.clear()
        self._spec_caps.clear()

        pad_l, pad_r, pad_t, pad_b = 26, 8, 10, 18
        pw = w - pad_l - pad_r
        ph = h - pad_t - pad_b

        bass_x1 = pad_l + (math.log10(160.0 / 20.0) / 3.0) * pw
        c.create_rectangle(pad_l, pad_t, bass_x1, pad_t + ph, fill="#19110B", outline="")
        c.create_text((pad_l + bass_x1) * 0.5, pad_t + 9, text="BASS ZONE", fill="#884A1A", font=("TkDefaultFont", 7, "bold"))

        for db in (-12, -24, -36, -48, -60):
            gy = pad_t + ((0.0 - db) / 72.0) * ph
            c.create_line(pad_l, gy, w - pad_r, gy, fill="#161D2B", dash=(2, 3))
            c.create_text(13, gy, text=str(db), fill=C_DIM, font=("TkFixedFont", 6))

        for fq, lbl in ((31, "31"), (62, "62"), (125, "125"), (250, "250"), (500, "500"), (1000, "1K"), (4000, "4K"), (16000, "16K")):
            fx = pad_l + (math.log10(fq / 20.0) / 3.0) * pw
            c.create_line(fx, pad_t, fx, pad_t + ph, fill="#161D2B")
            c.create_text(fx, h - 8, text=lbl, fill=C_DIM, font=("TkFixedFont", 6))

        bw = pw / self.BANDS
        for i in range(self.BANDS):
            bx0 = pad_l + i * bw + 1
            bx1 = pad_l + (i + 1) * bw - 1
            col = C_ORANGE if i < 15 else (C_CYAN if i < 34 else C_GREEN)
            rid = c.create_rectangle(bx0, pad_t + ph, bx1, pad_t + ph, fill=col, outline="")
            cid = c.create_line(bx0, pad_t + ph, bx1, pad_t + ph, fill="#FFFFFF", width=1.5)
            self._spec_bars.append(rid)
            self._spec_caps.append(cid)

        self._ghost_line = c.create_line(pad_l, pad_t + ph, w - pad_r, pad_t + ph, fill="#38BDF8", width=1.3, dash=(3, 2))
        self._eq_curve_line = c.create_line(pad_l, pad_t + ph * 0.5, w - pad_r, pad_t + ph * 0.5, fill=C_AMBER, width=1.6, smooth=True)

    def _rebuild_scope(self) -> None:
        c = self.scope_canvas
        w = max(160, c.winfo_width())
        h = max(120, c.winfo_height())
        if w == self._scope_w and h == self._scope_h:
            return
        self._scope_w, self._scope_h = w, h
        c.delete("all")
        cy = h * 0.5
        cx = w * 0.5
        c.create_line(0, cy, w, cy, fill="#1A2233")
        c.create_line(cx, 0, cx, h, fill="#1A2233")
        c.create_rectangle(2, 2, w - 2, h - 2, outline="#182030")
        self._scope_line_in = c.create_line(0, cy, w, cy, fill="#2A6F97", width=1.2)
        self._scope_line_out = c.create_line(0, cy, w, cy, fill=C_ORANGE, width=1.8)

    def update_visuals(self, m: MeterSnapshot, curve_db: np.ndarray, stale: bool) -> None:
        if self._spec_w <= 0:
            self._rebuild_spec()
        if self._scope_w <= 0:
            self._rebuild_scope()

        pad_l, pad_r, pad_t, pad_b = 26, 8, 10, 18
        pw = self._spec_w - pad_l - pad_r
        ph = self._spec_h - pad_t - pad_b
        y_bot = pad_t + ph

        tgt_out = np.full(self.BANDS, -90.0) if (stale or m.fft_out_db is None) else m.fft_out_db
        tgt_in = np.full(self.BANDS, -90.0) if (stale or m.fft_in_db is None) else m.fft_in_db

        self._spec_smooth = np.where(tgt_out > self._spec_smooth, tgt_out, np.maximum(tgt_out, self._spec_smooth - 2.3))
        self._spec_peaks = np.where(tgt_out >= self._spec_peaks, tgt_out, np.maximum(-90.0, self._spec_peaks - 0.55))
        self._spec_ghost = np.where(tgt_in > self._spec_ghost, tgt_in, np.maximum(tgt_in, self._spec_ghost - 2.5))

        bw = pw / self.BANDS
        ghost_pts: List[float] = []
        for i in range(self.BANDS):
            val = max(-72.0, min(0.0, float(self._spec_smooth[i])))
            frac = (val + 72.0) / 72.0
            by = y_bot - frac * ph
            bx0 = pad_l + i * bw + 1
            bx1 = pad_l + (i + 1) * bw - 1
            self.spec_canvas.coords(self._spec_bars[i], bx0, by, bx1, y_bot)

            pk = max(-72.0, min(0.0, float(self._spec_peaks[i])))
            py = y_bot - ((pk + 72.0) / 72.0) * ph
            self.spec_canvas.coords(self._spec_caps[i], bx0, py, bx1, py)

            g_val = max(-72.0, min(0.0, float(self._spec_ghost[i])))
            gy = y_bot - ((g_val + 72.0) / 72.0) * ph
            ghost_pts.extend([(bx0 + bx1) * 0.5, gy])

        if self.show_ghost_in.get() and len(ghost_pts) >= 4:
            self.spec_canvas.itemconfig(self._ghost_line, state="normal")
            self.spec_canvas.coords(self._ghost_line, *ghost_pts)
        else:
            self.spec_canvas.itemconfig(self._ghost_line, state="hidden")

        if self.show_eq_curve.get() and len(curve_db) > 4:
            eq_pts: List[float] = []
            n_c = len(curve_db)
            for idx, cdb in enumerate(curve_db):
                cx_p = pad_l + (idx / (n_c - 1)) * pw
                cy_p = pad_t + ph * (0.45 - max(-20.0, min(22.0, float(cdb))) / 48.0)
                eq_pts.extend([cx_p, cy_p])
            self.spec_canvas.itemconfig(self._eq_curve_line, state="normal")
            self.spec_canvas.coords(self._eq_curve_line, *eq_pts)
        else:
            self.spec_canvas.itemconfig(self._eq_curve_line, state="hidden")

        sw, sh = self._scope_w, self._scope_h
        cy = sh * 0.5
        cx = sw * 0.5
        mode = self.scope_mode.get()

        if stale or m.scope_out is None:
            self.scope_canvas.coords(self._scope_line_in, 0, cy, sw, cy)
            self.scope_canvas.coords(self._scope_line_out, 0, cy, sw, cy)
            return

        if mode == "PHASE XY" and m.scope_l is not None and m.scope_r is not None:
            self.scope_canvas.itemconfig(self._scope_line_in, state="hidden")
            self.scope_canvas.itemconfig(self._scope_line_out, fill=C_CYAN, width=1.4)
            l = m.scope_l
            r = m.scope_r
            x_p = cx + (l - r) * (min(sw, sh) * 0.34)
            y_p = cy - (l + r) * (min(sw, sh) * 0.34)
            pts: List[float] = []
            for xp, yp in zip(x_p[::2], y_p[::2]):
                pts.extend([float(xp), float(yp)])
            if len(pts) >= 4:
                self.scope_canvas.coords(self._scope_line_out, *pts)
        elif mode == "SUB WAVE" and m.scope_sub is not None:
            self.scope_canvas.itemconfig(self._scope_line_in, state="normal")
            self.scope_canvas.itemconfig(self._scope_line_out, fill=C_MAGENTA, width=2.2)
            n_p = len(m.scope_out)
            xs = np.linspace(4.0, sw - 4.0, n_p)
            pts_full: List[float] = []
            pts_sub: List[float] = []
            scale = sh * 0.43
            for xp, yo, ys in zip(xs, m.scope_out, m.scope_sub):
                pts_full.extend([float(xp), float(cy - yo * scale)])
                pts_sub.extend([float(xp), float(cy - ys * scale * 1.4)])
            self.scope_canvas.coords(self._scope_line_in, *pts_full)
            self.scope_canvas.coords(self._scope_line_out, *pts_sub)
        else:
            self.scope_canvas.itemconfig(self._scope_line_in, state="normal")
            self.scope_canvas.itemconfig(self._scope_line_out, fill=C_ORANGE, width=1.8)
            n_p = len(m.scope_out)
            xs = np.linspace(4.0, sw - 4.0, n_p)
            pts_in: List[float] = []
            pts_out: List[float] = []
            scale = sh * 0.43
            src_in = m.scope_in if m.scope_in is not None else m.scope_out
            for xp, yi, yo in zip(xs, src_in, m.scope_out):
                pts_in.extend([float(xp), float(cy - yi * scale)])
                pts_out.extend([float(xp), float(cy - yo * scale)])
            self.scope_canvas.coords(self._scope_line_in, *pts_in)
            self.scope_canvas.coords(self._scope_line_out, *pts_out)


# ---------------------------------------------------------------------------
# Main PyAmp Pro Application Window
# ---------------------------------------------------------------------------
class PyAmpApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} — System Bass & DSP Amplifier")
        self.root.geometry("1280x810")
        self.root.minsize(1100, 720)
        self.root.configure(bg=C_BG)

        self.dsp = AudioDSP(SAMPLE_RATE)
        self.router = PulseRouter()
        self.bridge = AudioBridge(self.dsp)

        self.sinks: List[AudioSinkInfo] = []
        self.selected_sink_name: str = ""
        self.custom_presets: Dict[str, dict] = {}
        self.knobs: Dict[str, RotaryKnob] = {}
        self.eq_faders: List[EqFader] = []
        self.switch_vars: Dict[str, tk.BooleanVar] = {}
        self.switch_btns: Dict[str, Tuple[tk.Button, str]] = {}
        self.preset_btns: Dict[str, tk.Button] = {}

        self.sink_var = tk.StringVar()
        self.hw_vol_var = tk.IntVar(value=100)
        self.auto_route_var = tk.BooleanVar(value=True)
        self.auto_capture_var = tk.BooleanVar(value=True)
        self.keep_awake_var = tk.BooleanVar(value=True)
        self.buf_size_var = tk.StringVar(value="1024")
        self.test_sig_var = tk.StringVar(value="OFF")
        self.test_lvl_var = tk.DoubleVar(value=-16.0)
        self.preset_var = tk.StringVar(value="WARM BASS (Default)")

        self._last_capture_t = 0.0
        self._captured_apps: List[str] = []
        self._hw_vol_debounce: Optional[str] = None
        self._closing = False

        self._load_saved_state()
        self._build_ui()
        self._bind_shortcuts()

        self.root.protocol("WM_DELETE_WINDOW", self.shutdown)
        atexit.register(self._atexit_cleanup)

        self.refresh_devices(auto_start=True)
        self._ui_tick()

    def _load_saved_state(self) -> None:
        if not STATE_FILE.exists():
            return
        try:
            data = json.loads(STATE_FILE.read_text())
            if isinstance(data.get("custom_presets"), dict):
                self.custom_presets = data["custom_presets"]
            last = data.get("last_params")
            if isinstance(last, dict):
                p = self.dsp.params.clone()
                for k, v in last.items():
                    if hasattr(p, k) and k not in ("test_signal", "bypass", "mute"):
                        setattr(p, k, v)
                self.dsp.update_params(p)
            if isinstance(data.get("keep_bt_awake"), bool):
                self.keep_awake_var.set(data["keep_bt_awake"])
                self.bridge.keep_bt_awake = data["keep_bt_awake"]
            if str(data.get("buffer_frames")) in ("512", "1024", "2048"):
                self.buf_size_var.set(str(data["buffer_frames"]))
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            p_dict = dataclasses.asdict(self.dsp.params)
            p_dict["test_signal"] = "OFF"
            p_dict["bypass"] = False
            p_dict["mute"] = False
            payload = {
                "last_params": p_dict,
                "custom_presets": self.custom_presets,
                "keep_bt_awake": self.keep_awake_var.get(),
                "buffer_frames": int(self.buf_size_var.get()),
            }
            STATE_FILE.write_text(json.dumps(payload, indent=2))
        except Exception:
            pass

    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TCombobox", fieldbackground="#1B2333", background="#242E42", foreground=C_TEXT, arrowcolor=C_CYAN)

        # === ZONE A: TOP HEADER & ROUTING DECK ===
        top = tk.Frame(self.root, bg="#0E131D", highlightbackground=C_BORDER, highlightthickness=1)
        top.pack(fill="x", padx=8, pady=(6, 4))

        brand = tk.Frame(top, bg="#0E131D")
        brand.pack(side="left", padx=8, pady=5)
        tk.Label(brand, text="PyAmp", bg="#0E131D", fg=C_ORANGE, font=("TkDefaultFont", 13, "bold")).pack(side="left")
        tk.Label(brand, text="PRO", bg=C_ORANGE, fg="#090C11", font=("TkDefaultFont", 8, "bold"), padx=4, pady=1).pack(side="left", padx=(4, 8))
        self.status_pill = tk.Label(
            brand, text="● INITIALIZING", bg="#162130", fg=C_CYAN,
            font=("TkDefaultFont", 8, "bold"), padx=8, pady=3
        )
        self.status_pill.pack(side="left")

        dev_box = tk.Frame(top, bg="#0E131D")
        dev_box.pack(side="left", padx=8, pady=4)
        tk.Label(dev_box, text="OUT:", bg="#0E131D", fg=C_MUTED, font=("TkDefaultFont", 8, "bold")).pack(side="left", padx=(0, 4))
        self.sink_combo = ttk.Combobox(dev_box, textvariable=self.sink_var, state="readonly", width=24)
        self.sink_combo.pack(side="left")
        self.sink_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_sink_selected())

        tk.Button(
            dev_box, text="↻", command=lambda: self.refresh_devices(auto_start=False),
            bg="#1E2738", fg=C_CYAN, activebackground="#2A364F", activeforeground=C_TEXT,
            bd=0, padx=7, pady=2, font=("TkDefaultFont", 9, "bold"), cursor="hand2"
        ).pack(side="left", padx=(4, 8))

        tk.Label(dev_box, text="HW VOL:", bg="#0E131D", fg=C_MUTED, font=("TkDefaultFont", 7, "bold")).pack(side="left")
        self.hw_vol_scale = tk.Scale(
            dev_box, from_=0, to=150, orient="horizontal", variable=self.hw_vol_var,
            showvalue=False, length=75, sliderlength=12, width=10,
            bg="#0E131D", fg=C_TEXT, troughcolor="#1C2536", highlightthickness=0, bd=0,
            activebackground=C_CYAN, command=self._on_hw_vol_drag
        )
        self.hw_vol_scale.pack(side="left", padx=2)
        self.hw_vol_lbl = tk.Label(dev_box, text="100%", bg="#0E131D", fg=C_TEXT, font=("TkFixedFont", 8, "bold"), width=4)
        self.hw_vol_lbl.pack(side="left")

        actions = tk.Frame(top, bg="#0E131D")
        actions.pack(side="right", padx=8, pady=4)

        tk.Label(actions, text="TEST:", bg="#0E131D", fg=C_MUTED, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        self.test_combo = ttk.Combobox(actions, textvariable=self.test_sig_var, values=TEST_SIGNALS, state="readonly", width=15)
        self.test_combo.pack(side="left", padx=(3, 4))
        self.test_combo.bind("<<ComboboxSelected>>", lambda _e: self._sync_params())

        self.test_lvl_scale = tk.Scale(
            actions, from_=-30, to=-3, orient="horizontal", variable=self.test_lvl_var,
            showvalue=False, length=50, sliderlength=10, width=10,
            bg="#0E131D", fg=C_AMBER, troughcolor="#1C2536", highlightthickness=0, bd=0,
            activebackground=C_AMBER, command=lambda _v: self._sync_params()
        )
        self.test_lvl_scale.pack(side="left", padx=(0, 6))

        self.btn_bypass = tk.Button(
            actions, text="BYPASS [Space]", command=self._toggle_bypass,
            bg="#1F2838", fg=C_AMBER, activebackground="#33405A", activeforeground=C_AMBER,
            bd=0, padx=9, pady=4, font=("TkDefaultFont", 8, "bold"), cursor="hand2"
        )
        self.btn_bypass.pack(side="left", padx=3)

        self.btn_mute = tk.Button(
            actions, text="MUTE [M]", command=self._toggle_mute,
            bg="#1F2838", fg=C_RED, activebackground="#38202A", activeforeground=C_RED,
            bd=0, padx=9, pady=4, font=("TkDefaultFont", 8, "bold"), cursor="hand2"
        )
        self.btn_mute.pack(side="left", padx=3)

        # === ZONE B: METERS & VISUALIZER BAY ===
        viz = tk.Frame(self.root, bg=C_BG)
        viz.pack(fill="both", expand=True, padx=8, pady=2)
        viz.columnconfigure(0, weight=0)
        viz.columnconfigure(1, weight=0)
        viz.columnconfigure(2, weight=1)
        viz.rowconfigure(0, weight=1)

        self.stereo_meters = StereoMeterBay(viz)
        self.stereo_meters.grid(row=0, column=0, sticky="ns", padx=(0, 6))

        self.bass_meter = BassMeterPanel(viz)
        self.bass_meter.grid(row=0, column=1, sticky="ns", padx=(0, 6))

        spec_frame = tk.Frame(viz, bg=C_PANEL, highlightbackground=C_BORDER, highlightthickness=1, padx=4, pady=4)
        spec_frame.grid(row=0, column=2, sticky="nsew")
        self.spec_scope = SpectrumAndScopePanel(spec_frame)
        self.spec_scope.pack(fill="both", expand=True)

        # === ZONE C: KNOBS & DSP CONTROLS ===
        ctrl = tk.Frame(self.root, bg=C_BG)
        ctrl.pack(fill="x", padx=8, pady=4)
        ctrl.columnconfigure(0, weight=6)
        ctrl.columnconfigure(1, weight=9)

        bass_box = tk.Frame(ctrl, bg=C_PANEL, highlightbackground="#633614", highlightthickness=1, padx=6, pady=5)
        bass_box.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        bh = tk.Frame(bass_box, bg=C_PANEL)
        bh.pack(fill="x")
        tk.Label(bh, text="BASS & SUBHARMONIC ENGINE", bg=C_PANEL, fg=C_ORANGE, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        tk.Label(bh, text="(Drag / Wheel / 2xClick Reset)", bg=C_PANEL, fg=C_DIM, font=("TkDefaultFont", 7)).pack(side="right")

        bk_row = tk.Frame(bass_box, bg=C_PANEL)
        bk_row.pack(fill="x", pady=(3, 1))
        p = self.dsp.params
        bass_specs = [
            ("input_gain_db", "IN GAIN", -24.0, 18.0, 0.0, " dB", "{:+.1f}", C_CYAN),
            ("bass_boost_db", "BASS BOOST", 0.0, 18.0, 6.5, " dB", "{:+.1f}", C_ORANGE),
            ("bass_freq_hz", "BASS FREQ", 35.0, 160.0, 65.0, " Hz", "{:.0f}", C_ORANGE),
            ("bass_q", "PUNCH (Q)", 0.5, 2.5, 1.05, "", "{:.2f}", C_AMBER),
            ("sub_synth", "SUB-SYNTH", 0.0, 100.0, 25.0, "%", "{:.0f}", C_MAGENTA),
            ("subsonic_hpf_hz", "SUBSONIC", 0.0, 45.0, 28.0, " Hz", "{:.0f}", C_GREEN),
        ]
        for key, lbl, lo, hi, df, unit, fmt, col in bass_specs:
            disc = [0.0, 20.0, 28.0, 36.0, 45.0] if key == "subsonic_hpf_hz" else None
            knob = RotaryKnob(
                bk_row, lbl, lo, hi, df, unit=unit, fmt=fmt, accent=col, size=48,
                discrete_values=disc,
                on_change=lambda v, k=key: self._on_param_change(k, v),
            )
            knob.set_value(getattr(p, key), trigger=False)
            knob.pack(side="left", expand=True, padx=1)
            self.knobs[key] = knob

        dyn_box = tk.Frame(ctrl, bg=C_PANEL, highlightbackground=C_BORDER, highlightthickness=1, padx=6, pady=5)
        dyn_box.grid(row=0, column=1, sticky="nsew")

        dh = tk.Frame(dyn_box, bg=C_PANEL)
        dh.pack(fill="x")
        tk.Label(dh, text="COLOR, SPATIAL WIDENER & DYNAMICS COMPRESSOR", bg=C_PANEL, fg=C_CYAN, font=("TkDefaultFont", 8, "bold")).pack(side="left")

        dk_row = tk.Frame(dyn_box, bg=C_PANEL)
        dk_row.pack(fill="x", pady=(3, 1))
        dyn_specs = [
            ("warmth", "TUBE DRIVE", 0.0, 100.0, 15.0, "%", "{:.0f}", C_AMBER),
            ("loudness", "LOUDNESS", 0.0, 100.0, 15.0, "%", "{:.0f}", C_CYAN),
            ("treble_db", "AIR / TREB", -12.0, 12.0, 1.5, " dB", "{:+.1f}", C_CYAN),
            ("stereo_width", "WIDTH", 0.0, 200.0, 115.0, "%", "{:.0f}", C_GREEN),
            ("balance", "BALANCE", -100.0, 100.0, 0.0, "", "{:+.0f}", C_BLUE),
            ("comp_thresh_db", "THRESHOLD", -36.0, 0.0, -16.0, " dB", "{:.0f}", C_AMBER),
            ("comp_ratio", "RATIO", 1.0, 12.0, 2.5, ":1", "{:.1f}", C_AMBER),
            ("comp_makeup_db", "MAKEUP", 0.0, 15.0, 1.5, " dB", "{:+.1f}", C_AMBER),
            ("master_gain_db", "MASTER", -40.0, 12.0, 0.0, " dB", "{:+.1f}", C_GREEN),
        ]
        for key, lbl, lo, hi, df, unit, fmt, col in dyn_specs:
            knob = RotaryKnob(
                dk_row, lbl, lo, hi, df, unit=unit, fmt=fmt, accent=col, size=48,
                on_change=lambda v, k=key: self._on_param_change(k, v),
            )
            knob.set_value(getattr(p, key), trigger=False)
            knob.pack(side="left", expand=True, padx=1)
            self.knobs[key] = knob

        # Switch & Routing Toggles Strip
        sw_strip = tk.Frame(self.root, bg=C_PANEL_ALT, highlightbackground=C_BORDER, highlightthickness=1, padx=8, pady=4)
        sw_strip.pack(fill="x", padx=8, pady=(0, 4))

        toggle_defs = [
            ("bass_mono", "BASS MONO <120Hz", C_ORANGE),
            ("limiter_on", "SAFETY LIMITER", C_GREEN),
            ("auto_gain_comp", "AUTO-GAIN TRIM", C_CYAN),
            ("mono_sum", "FULL MONO", C_AMBER),
            ("phase_invert", "PHASE INVERT", C_MAGENTA),
            ("swap_lr", "SWAP L/R", C_BLUE),
        ]
        for key, label, col in toggle_defs:
            var = tk.BooleanVar(value=bool(getattr(p, key)))
            self.switch_vars[key] = var
            btn = tk.Button(
                sw_strip, text=label,
                command=lambda k=key: self._toggle_switch(k),
                bd=0, padx=7, pady=3, font=("TkDefaultFont", 7, "bold"), cursor="hand2"
            )
            btn.pack(side="left", padx=2)
            self.switch_btns[key] = (btn, col)
            self._style_switch_btn(key)

        tk.Checkbutton(
            sw_strip, text="Route PC Audio", variable=self.auto_route_var,
            command=self._on_route_toggle,
            bg=C_PANEL_ALT, fg=C_TEXT, selectcolor=C_WELL, activebackground=C_PANEL_ALT,
            activeforeground=C_GREEN, font=("TkDefaultFont", 8, "bold")
        ).pack(side="right", padx=5)

        tk.Checkbutton(
            sw_strip, text="Auto-Grab Apps", variable=self.auto_capture_var,
            bg=C_PANEL_ALT, fg=C_MUTED, selectcolor=C_WELL, activebackground=C_PANEL_ALT,
            font=("TkDefaultFont", 8)
        ).pack(side="right", padx=3)

        tk.Checkbutton(
            sw_strip, text="Keep BT Awake", variable=self.keep_awake_var,
            command=self._on_keep_awake_toggle,
            bg=C_PANEL_ALT, fg=C_MUTED, selectcolor=C_WELL, activebackground=C_PANEL_ALT,
            font=("TkDefaultFont", 8)
        ).pack(side="right", padx=3)

        tk.Label(sw_strip, text="BUF:", bg=C_PANEL_ALT, fg=C_MUTED, font=("TkDefaultFont", 7, "bold")).pack(side="right", padx=(4, 2))
        buf_cb = ttk.Combobox(sw_strip, textvariable=self.buf_size_var, values=["512", "1024", "2048"], state="readonly", width=5)
        buf_cb.pack(side="right", padx=2)
        buf_cb.bind("<<ComboboxSelected>>", lambda _e: self._restart_bridge())

        # === ZONE D: 10-BAND GRAPHIC EQ & PRESET BANK ===
        bot = tk.Frame(self.root, bg=C_BG)
        bot.pack(fill="x", padx=8, pady=(0, 4))
        bot.columnconfigure(0, weight=3)
        bot.columnconfigure(1, weight=2)

        eq_box = tk.Frame(bot, bg=C_PANEL, highlightbackground=C_BORDER, highlightthickness=1, padx=8, pady=5)
        eq_box.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        eq_hdr = tk.Frame(eq_box, bg=C_PANEL)
        eq_hdr.pack(fill="x")
        tk.Label(eq_hdr, text="10-BAND GRAPHIC EQUALIZER", bg=C_PANEL, fg=C_TEXT, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        tk.Button(
            eq_hdr, text="Flat EQ", command=self._reset_eq,
            bg="#1E2738", fg=C_MUTED, activebackground="#2A364F", activeforeground=C_TEXT,
            bd=0, padx=8, pady=1, font=("TkDefaultFont", 7, "bold"), cursor="hand2"
        ).pack(side="right")

        faders_row = tk.Frame(eq_box, bg=C_PANEL)
        faders_row.pack(fill="x", pady=(2, 0))
        for i, (lbl, val) in enumerate(zip(EQ_LABELS, p.eq_bands)):
            f = EqFader(
                faders_row, lbl, default_val=0.0,
                on_change=lambda v, idx=i: self._on_eq_change(idx, v)
            )
            f.set_value(val, trigger=False)
            f.pack(side="left", expand=True, padx=1)
            self.eq_faders.append(f)

        pre_box = tk.Frame(bot, bg=C_PANEL, highlightbackground=C_BORDER, highlightthickness=1, padx=8, pady=6)
        pre_box.grid(row=0, column=1, sticky="nsew")

        pre_hdr = tk.Frame(pre_box, bg=C_PANEL)
        pre_hdr.pack(fill="x", pady=(0, 4))
        tk.Label(pre_hdr, text="PRESET RACK", bg=C_PANEL, fg=C_CYAN, font=("TkDefaultFont", 8, "bold")).pack(side="left")
        tk.Button(
            pre_hdr, text="Reset Flat", command=lambda: self.apply_preset("FLAT (Pure)"),
            bg="#261C24", fg=C_RED, bd=0, padx=7, pady=1, font=("TkDefaultFont", 7, "bold"), cursor="hand2"
        ).pack(side="right", padx=2)
        tk.Button(
            pre_hdr, text="+ Save Custom", command=self._save_custom_preset,
            bg="#1B2A38", fg=C_GREEN, bd=0, padx=8, pady=1, font=("TkDefaultFont", 7, "bold"), cursor="hand2"
        ).pack(side="right", padx=2)

        pre_grid = tk.Frame(pre_box, bg=C_PANEL)
        pre_grid.pack(fill="both", expand=True)
        for ci in range(3):
            pre_grid.columnconfigure(ci, weight=1)

        self.preset_grid = pre_grid
        self._render_preset_buttons(list(BUILTIN_PRESETS.keys()) + list(self.custom_presets.keys()))

        # === ZONE E: BOTTOM TELEMETRY STATUS BAR ===
        self.footer = tk.Frame(self.root, bg="#070A0F", highlightbackground=C_BORDER, highlightthickness=1)
        self.footer.pack(fill="x", padx=8, pady=(0, 6))
        self.status_lbl = tk.Label(
            self.footer,
            text="Ready — Initializing PulseAudio/PipeWire virtual speaker bridge...",
            bg="#070A0F", fg=C_MUTED, font=("TkFixedFont", 8), anchor="w"
        )
        self.status_lbl.pack(side="left", fill="x", expand=True, padx=8, pady=3)
        dsp_engine = "SciPy C-IIR" if HAS_SCIPY else "NumPy FFT (install python3-scipy for IIR)"
        self.perf_lbl = tk.Label(
            self.footer,
            text=f"48kHz | {dsp_engine} | CPU: 0.0%",
            bg="#070A0F", fg=C_CYAN, font=("TkFixedFont", 8), anchor="e"
        )
        self.perf_lbl.pack(side="right", padx=8, pady=3)

    def _render_preset_buttons(self, names: List[str]) -> None:
        for child in self.preset_grid.winfo_children():
            child.destroy()
        self.preset_btns.clear()
        active = self.preset_var.get()
        for idx, name in enumerate(names[:12]):
            r, c = divmod(idx, 3)
            is_bass = "BASS" in name or "SUB" in name or "CLUB" in name
            is_custom = name in self.custom_presets
            fg = C_ORANGE if is_bass else (C_GREEN if is_custom else C_TEXT)
            bg = "#26334A" if name == active else "#1A2232"
            short_txt = name.replace(" (Default)", "").replace(" (Pure)", "")
            btn = tk.Button(
                self.preset_grid, text=short_txt,
                command=lambda n=name: self.apply_preset(n),
                bg=bg, fg=fg, activebackground="#2F3F5C", activeforeground=C_TEXT,
                bd=0, padx=5, pady=5, font=("TkDefaultFont", 8, "bold"), cursor="hand2"
            )
            if is_custom:
                btn.bind("<Button-3>", lambda _e, n=name: self._delete_custom_preset(n))
            btn.grid(row=r, column=c, sticky="nsew", padx=2, pady=2)
            self.preset_btns[name] = btn

    def _bind_shortcuts(self) -> None:
        def _guard(fn: Callable[[], None]) -> Callable[[tk.Event], None]:
            def _handler(event: tk.Event) -> None:
                if isinstance(event.widget, (ttk.Combobox, tk.Entry, tk.Scale)):
                    return
                fn()
            return _handler

        self.root.bind("<space>", _guard(self._toggle_bypass))
        self.root.bind("m", _guard(self._toggle_mute))
        self.root.bind("M", _guard(self._toggle_mute))
        self.root.bind("r", _guard(lambda: self.refresh_devices(auto_start=False)))
        self.root.bind("R", _guard(lambda: self.refresh_devices(auto_start=False)))
        self.root.bind("<Escape>", lambda _e: self._stop_test_signal())

    def _on_param_change(self, key: str, value: float) -> None:
        p = self.dsp.params.clone()
        setattr(p, key, float(value))
        p.test_signal = self.test_sig_var.get()
        p.test_level_db = float(self.test_lvl_var.get())
        self.dsp.update_params(p)

    def _on_eq_change(self, band_idx: int, value: float) -> None:
        p = self.dsp.params.clone()
        bands = list(p.eq_bands)
        bands[band_idx] = float(value)
        p.eq_bands = bands
        self.dsp.update_params(p)

    def _reset_eq(self) -> None:
        for f in self.eq_faders:
            f.set_value(0.0, trigger=False)
        p = self.dsp.params.clone()
        p.eq_bands = [0.0] * 10
        self.dsp.update_params(p)

    def _toggle_switch(self, key: str) -> None:
        var = self.switch_vars[key]
        var.set(not var.get())
        self._style_switch_btn(key)
        self._sync_params()

    def _style_switch_btn(self, key: str) -> None:
        btn, col = self.switch_btns[key]
        active = self.switch_vars[key].get()
        if active:
            btn.configure(bg=col, fg="#090C11", activebackground=col)
        else:
            btn.configure(bg="#1D2536", fg=C_MUTED, activebackground="#2A354D")

    def _toggle_bypass(self) -> None:
        p = self.dsp.params.clone()
        p.bypass = not p.bypass
        self.dsp.update_params(p)
        if p.bypass:
            self.btn_bypass.configure(bg=C_AMBER, fg="#090C11")
        else:
            self.btn_bypass.configure(bg="#1F2838", fg=C_AMBER)

    def _toggle_mute(self) -> None:
        p = self.dsp.params.clone()
        p.mute = not p.mute
        self.dsp.update_params(p)
        if p.mute:
            self.btn_mute.configure(bg=C_RED, fg="#FFFFFF")
        else:
            self.btn_mute.configure(bg="#1F2838", fg=C_RED)

    def _stop_test_signal(self) -> None:
        if self.test_sig_var.get() != "OFF":
            self.test_sig_var.set("OFF")
            self._sync_params()

    def _sync_params(self) -> None:
        p = self.dsp.params.clone()
        for k, knob in self.knobs.items():
            setattr(p, k, float(knob.value))
        p.eq_bands = [float(f.value) for f in self.eq_faders]
        for k, var in self.switch_vars.items():
            setattr(p, k, bool(var.get()))
        p.test_signal = self.test_sig_var.get()
        p.test_level_db = float(self.test_lvl_var.get())
        self.dsp.update_params(p)

    def apply_preset(self, name: str) -> None:
        preset = BUILTIN_PRESETS.get(name) or self.custom_presets.get(name)
        if not preset:
            return
        p = self.dsp.params.clone()
        for k, v in preset.items():
            if hasattr(p, k):
                setattr(p, k, list(v) if isinstance(v, list) else v)
        p.bypass = False
        p.mute = False
        self.btn_bypass.configure(bg="#1F2838", fg=C_AMBER)
        self.btn_mute.configure(bg="#1F2838", fg=C_RED)
        self.dsp.update_params(p)

        for k, knob in self.knobs.items():
            knob.set_value(getattr(p, k), trigger=False)
        for f, val in zip(self.eq_faders, p.eq_bands):
            f.set_value(val, trigger=False)
        for k, var in self.switch_vars.items():
            var.set(bool(getattr(p, k)))
            self._style_switch_btn(k)
        self.preset_var.set(name)
        for n, btn in self.preset_btns.items():
            btn.configure(bg="#26334A" if n == name else "#1A2232")

    def _save_custom_preset(self) -> None:
        name = simpledialog.askstring("Save Custom Preset", "Enter preset name:", parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()[:18]
        p = self.dsp.params
        self.custom_presets[name] = {
            "input_gain_db": p.input_gain_db,
            "bass_boost_db": p.bass_boost_db,
            "bass_freq_hz": p.bass_freq_hz,
            "bass_q": p.bass_q,
            "sub_synth": p.sub_synth,
            "subsonic_hpf_hz": p.subsonic_hpf_hz,
            "warmth": p.warmth,
            "loudness": p.loudness,
            "treble_db": p.treble_db,
            "stereo_width": p.stereo_width,
            "balance": p.balance,
            "comp_thresh_db": p.comp_thresh_db,
            "comp_ratio": p.comp_ratio,
            "comp_makeup_db": p.comp_makeup_db,
            "master_gain_db": p.master_gain_db,
            "eq_bands": list(p.eq_bands),
            "bass_mono": p.bass_mono,
            "auto_gain_comp": p.auto_gain_comp,
            "limiter_on": p.limiter_on,
        }
        self.preset_var.set(name)
        self._save_state()
        self._render_preset_buttons(list(BUILTIN_PRESETS.keys()) + list(self.custom_presets.keys()))

    def _delete_custom_preset(self, name: str) -> None:
        if name in self.custom_presets and messagebox.askyesno("Delete Preset", f"Delete custom preset '{name}'?", parent=self.root):
            del self.custom_presets[name]
            self._save_state()
            self._render_preset_buttons(list(BUILTIN_PRESETS.keys()) + list(self.custom_presets.keys()))

    # ------------------------------------------------------------------
    # Device & Audio Bridge Management
    # ------------------------------------------------------------------
    def refresh_devices(self, auto_start: bool = False) -> None:
        self.sinks = self.router.list_hardware_sinks()
        labels = [s.label for s in self.sinks]
        self.sink_combo["values"] = labels

        if not self.sinks:
            self.sink_var.set("No output device found")
            self.selected_sink_name = ""
            self.status_pill.configure(text="● NO SPEAKERS FOUND", bg="#2B1218", fg=C_RED)
            return

        chosen = next((s for s in self.sinks if s.name == self.selected_sink_name), None)
        if chosen is None:
            chosen = self.sinks[0]

        self.selected_sink_name = chosen.name
        self.sink_var.set(chosen.label)
        self.hw_vol_var.set(chosen.volume_pct)
        self.hw_vol_lbl.configure(text=f"{chosen.volume_pct}%")

        if auto_start or (self.auto_route_var.get() and not self.router.routing_active):
            self._activate_audio_chain()

    def _on_sink_selected(self) -> None:
        idx = self.sink_combo.current()
        if 0 <= idx < len(self.sinks):
            chosen = self.sinks[idx]
            self.selected_sink_name = chosen.name
            self.hw_vol_var.set(chosen.volume_pct)
            self.hw_vol_lbl.configure(text=f"{chosen.volume_pct}%")
            self._restart_bridge()

    def _on_hw_vol_drag(self, val_str: str) -> None:
        pct = int(float(val_str))
        self.hw_vol_lbl.configure(text=f"{pct}%")
        if not self.selected_sink_name:
            return
        if self._hw_vol_debounce is not None:
            self.root.after_cancel(self._hw_vol_debounce)
        self._hw_vol_debounce = self.root.after(
            45, lambda: self.router.set_hardware_volume(self.selected_sink_name, pct)
        )

    def _on_keep_awake_toggle(self) -> None:
        self.bridge.keep_bt_awake = self.keep_awake_var.get()

    def _on_route_toggle(self) -> None:
        if self.auto_route_var.get():
            self._activate_audio_chain()
        else:
            self.bridge.stop()
            self.router.disable_routing(restore_sink=self.selected_sink_name or None)
            self._captured_apps = []

    def _activate_audio_chain(self) -> None:
        if not self.selected_sink_name:
            return
        ok, msg = self.router.enable_routing(self.selected_sink_name, self.bridge.pacat_pid)
        if not ok:
            self.status_pill.configure(text="● ROUTING ERROR", bg="#2D1218", fg=C_RED)
            self.status_lbl.configure(text=msg)
            return
        buf = int(self.buf_size_var.get())
        self.bridge.keep_bt_awake = self.keep_awake_var.get()
        self.bridge.start(f"{VIRTUAL_SINK_NAME}.monitor", self.selected_sink_name, block_frames=buf)
        self.root.after(350, self._poll_capture_streams)

    def _restart_bridge(self) -> None:
        if not self.selected_sink_name or not self.auto_route_var.get():
            return
        if not self.router.routing_active:
            self._activate_audio_chain()
            return
        buf = int(self.buf_size_var.get())
        self.bridge.keep_bt_awake = self.keep_awake_var.get()
        self.bridge.start(f"{VIRTUAL_SINK_NAME}.monitor", self.selected_sink_name, block_frames=buf)
        self.root.after(350, self._poll_capture_streams)

    def _poll_capture_streams(self) -> None:
        if self.router.routing_active and self.auto_capture_var.get() and self.selected_sink_name:
            self._captured_apps = self.router.capture_active_streams(
                self.selected_sink_name, self.bridge.pacat_pid
            )

    def _ui_tick(self) -> None:
        if self._closing:
            return

        now = time.monotonic()
        m = self.dsp.latest_meters
        stale = (now - m.timestamp) > 0.25

        self.stereo_meters.update_meters(m, stale)
        self.bass_meter.update_meters(m, stale)
        self.spec_scope.update_visuals(m, self.dsp.get_curve_db(), stale)

        if now - self._last_capture_t > 2.2:
            self._last_capture_t = now
            self._poll_capture_streams()

        p = self.dsp.params
        if not self.auto_route_var.get():
            self.status_pill.configure(text="● ROUTING OFF (DIRECT)", bg="#1D2230", fg=C_MUTED)
        elif p.mute:
            self.status_pill.configure(text="● MUTED", bg="#33121A", fg=C_RED)
        elif p.test_signal != "OFF":
            self.status_pill.configure(text=f"● TEST: {p.test_signal.upper()}", bg="#2E200B", fg=C_AMBER)
        elif p.bypass:
            self.status_pill.configure(text="● BYPASSED (RAW AUDIO)", bg="#2E220B", fg=C_AMBER)
        elif self.bridge.is_streaming_audio:
            self.status_pill.configure(text="● LIVE AMP ACTIVE", bg="#0F2C1E", fg=C_GREEN)
        else:
            self.status_pill.configure(text="● ARMED / IDLE", bg="#132236", fg=C_CYAN)

        apps_str = ", ".join(self._captured_apps[:5]) if self._captured_apps else "Waiting for PC audio (YouTube, Spotify, etc.)"
        sink_lbl = self.sink_var.get() or "None"
        err_note = f" | Note: {self.bridge.last_error}" if self.bridge.last_error and not self.bridge.is_streaming_audio else ""
        self.status_lbl.configure(text=f"PC Apps [{apps_str}]  ➜  PyAmp DSP  ➜  {sink_lbl}{err_note}")

        lat_ms = (int(self.buf_size_var.get()) / SAMPLE_RATE) * 1000.0
        eng = "SciPy C-IIR" if HAS_SCIPY else "NumPy FFT"
        self.perf_lbl.configure(text=f"48kHz | {lat_ms:.1f}ms | {eng} | DSP CPU: {0.0 if stale else m.cpu_pct:.1f}%")

        self.root.after(28, self._ui_tick)

    def _atexit_cleanup(self) -> None:
        self.bridge.stop()
        self.router.disable_routing(restore_sink=self.selected_sink_name or None)

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._save_state()
        self.bridge.stop()
        self.router.disable_routing(restore_sink=self.selected_sink_name or None)
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


def main() -> None:
    root = tk.Tk()
    app = PyAmpApp(root)

    def _sig_handler(_signum: int, _frame: object) -> None:
        app.shutdown()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.shutdown()


if __name__ == "__main__":
    main()

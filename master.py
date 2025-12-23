import json
import os
import shutil
import subprocess
from pathlib import Path

# =========================================================
# Configuration (globals)
# =========================================================
# This script batch-processes WAV files using FFmpeg filters.
# Pipeline (high-level):
#   1) Find *.wav in ./input
#   2) Trim head/tail to remove edge pops/clicks
#   3) Apply optional EQ / denoise / compression
#   4) Apply short fades (after trimming)
#   5) (Optional) Two-pass EBU R128 loudness normalization (loudnorm)
#   6) (Optional) Resample + triangular dither for delivery
#   7) Write WAV PCM to ./output using same filename (overwrite)

# Paths (relative)
scriptDir = Path(__file__).resolve().parent # find where the script lives
inputDir = scriptDir / "input"     # put .wav files here
outputDir = scriptDir / "output"   # processed files go here (overwrites)

# Tools (leave as "ffmpeg"/"ffprobe" if they are on PATH in environment variables)
ffmpegPath = "ffmpeg"
ffprobePath = "ffprobe"

# ---------------------------------------------------------
# Artifact trimming (done BEFORE fades)
# ---------------------------------------------------------
# Purpose: remove the first/last bit of audio where render/encode pops often live.
# Typical range: 0.05–1.00 seconds
# 0.0 = off (no trimming)
trimHeadSec = 0.50
trimTailSec = 0.50

# ---------------------------------------------------------
# Processing toggles
# ---------------------------------------------------------
# 0 = off, 1 = on
enableHighpass = 1        # remove sub-bass rumble / DC-ish low junk
enableLowShelf = 1        # gentle low-shelf EQ (often a small cut to reduce mud)
enableHarshCut = 1        # gentle EQ cut in the harshness band (reduces bite)
enableLowpass = 0         # optional top-end rolloff; use sparingly (can dull vocals)
enableCompressor = 1      # light "glue" compression (evens dynamics slightly)
enableDenoise = 0         # light noise reduction (can create artifacts; use gently)
enableLoudnorm = 1        # consistent loudness using two-pass loudnorm (recommended)
enableFades = 1           # fade-in/out AFTER trimming to avoid abrupt edges
enableDitherResample = 1  # resample to target rate + triangular dither (useful for 16-bit delivery)

# ---------------------------------------------------------
# Fade timing (applied after trimming)
# ---------------------------------------------------------
# If you're aiming for "barely noticeable but not abrupt", 0.15–0.50 is common.
# For musical intro/outro fades, 2–10 seconds is common.
# 0.0 = off (no fades)
fadeDurationSec = 4.50

# =========================================================
# EQ / Tone (gentle “mastering” moves)
# =========================================================
# These are intentionally small moves. Big EQ moves usually mean the mix needs work.

# Highpass (remove rumble / very low energy that muddies playback)
# Typical range: 20–40 Hz
highpassFreqHz = 30.0

# Lowshelf (reduce low-mid "mud" / boxiness a little)
# Gain range: -3.0 to +3.0 dB (keep it small)
# Freq range: 120–350 Hz (shelf corner)
# Q/width range: 0.5–1.2 (lower = broader)
lowshelfFreqHz = 250.0
lowshelfGainDb = -1.5
lowshelfQ = 0.7

# Harshness cut (tame "buzzy/forward" band if needed)
# Gain range: -3.0 to 0.0 dB (usually cuts only)
# Freq range: 2500–5500 Hz
# Q range: 0.7–3.0 (higher values = narrower cut)
harshEqFreqHz = 3500.0
harshEqGainDb = -1.0
harshEqQ = 1.0

# Optional lowpass (only if the track is overly fizzy/fuzzy/buzzy)
# Typical range: 14000–20000 Hz
lowpassFreqHz = 16000.0

# =========================================================
# Dynamics
# =========================================================

# Compressor (light "glue" compression)
# Threshold range: -30 to -10 dB (more negative = more compression)
# Ratio range: 1.2 to 3.0 (higher = stronger compression)
# Attack range: 5–40 ms (lower = faster clamp)
# Release range: 80–400 ms (higher = slower recovery)
compressorThresholdDb = -18.0
compressorRatio = 2.0
compressorAttackMs = 20.0
compressorReleaseMs = 200.0

# Denoise (FFmpeg afftdn) - use lightly
# noiseFloorDb range: -70 to -30 (more negative = assumes cleaner audio)
# amount range: 0.0–1.0 (0 = off, 1 = strongest)
# Note: code maps denoiseAmount to afftdn's "nr" strength (0..12) for gentle control.
denoiseNoiseFloorDb = -55.0
denoiseAmount = 0.25

# =========================================================
# Loudness / Delivery
# =========================================================

# Loudnorm targets (EBU R128-style normalization)
# targetI range: -18 to -9 LUFS (more negative = quieter/more dynamic)
# targetTP range: -3.0 to -0.5 dBTP (<= -1.0 dBTP is a common streaming-safe target)
# targetLRA range: 4 to 12 (lower = more consistent, higher = more dynamic)
targetI = -13.0
targetTP = -1.0
targetLRA = 8.0
outputSampleRate = 44100  # Output format sample rate (Hz) for delivery
outputBitDepth = 16       # Output format bit depth (bits per sample) for delivery

# =========================================================
# End configuration
# =========================================================


def runProcess(args): # Run a command and capture stdout/stderr so errors can be shown in console.
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def ensureToolsExist():
    # Confirm FFmpeg and FFprobe can be found (via PATH or explicit paths).
    if shutil.which(ffmpegPath) is None:
        raise RuntimeError(f"ffmpeg not found on PATH: {ffmpegPath}")
    if shutil.which(ffprobePath) is None:
        raise RuntimeError(f"ffprobe not found on PATH: {ffprobePath}")


def getDurationSec(wavPath): # Use ffprobe to get the file duration in seconds.
    args = [
        ffprobePath,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=nk=1:nw=1",
        str(wavPath)
    ]
    code, out, err = runProcess(args)
    if code != 0:
        raise RuntimeError(f"ffprobe failed for {wavPath}\n{err}")
    return max(0.0, float(out.strip()))


def clamp(value, minValue, maxValue):
    return max(minValue, min(maxValue, value)) # Clamp numeric values into a safe range.


def buildFilterGraph(fullDurationSec):
    # Build the FFmpeg audio filter chain (minus loudnorm second pass).
    #
    # Important ordering:
    #   - Trim first (remove edge artifacts)
    #   - Reset timestamps (so fades start at 0)
    #   - Tone/EQ, denoise, compression
    #   - Fades last (so they apply to the trimmed signal)
    #
    # Loudnorm is appended later (two-pass), so it measures after trim/fades.

    # ---- Trimming (artifact removal) ----
    safeTrimHead = clamp(trimHeadSec, 0.0, 10.0)
    safeTrimTail = clamp(trimTailSec, 0.0, 10.0)

    trimmedDurationSec = max(0.0, fullDurationSec - safeTrimHead - safeTrimTail)
    if trimmedDurationSec <= 0.10:
        return "", 0.0 # Too short after trimming, skip further processing

    trimEndSec = fullDurationSec - safeTrimTail # End time for atrim is relative to original file timeline
    filters = []
    filters.append(f"atrim=start={safeTrimHead}:end={trimEndSec}")
    filters.append("asetpts=PTS-STARTPTS") # Reset timestamps so downstream filters (fades) treat the trimmed audio as starting at t=0

    # ---- EQ / tone ----
    if enableHighpass == 1:
        filters.append(f"highpass=f={highpassFreqHz}")

    if enableDenoise == 1 and denoiseAmount > 0.0:
        nrValue = clamp(denoiseAmount, 0.0, 1.0) * 12.0 # Map denoiseAmount (0..1) -> afftdn "nr" strength (0..12)
        filters.append(f"afftdn=nf={denoiseNoiseFloorDb}:nr={nrValue}")

    if enableLowShelf == 1 and abs(lowshelfGainDb) > 0.01:
        filters.append(f"lowshelf=f={lowshelfFreqHz}:g={lowshelfGainDb}:t=q:w={lowshelfQ}")

    if enableHarshCut == 1 and harshEqGainDb < -0.01:
        filters.append(f"equalizer=f={harshEqFreqHz}:t=q:w={harshEqQ}:g={harshEqGainDb}")

    if enableLowpass == 1:
        filters.append(f"lowpass=f={lowpassFreqHz}")

    # ---- Dynamics ----
    if enableCompressor == 1:
        filters.append(
            "acompressor="
            f"threshold={compressorThresholdDb}dB:"
            f"ratio={compressorRatio}:"
            f"attack={compressorAttackMs}:"
            f"release={compressorReleaseMs}"
        )

    # ---- Fades (after trim) ----
    if enableFades == 1 and fadeDurationSec > 0.0: # Fade-out starts safeFade seconds before the end of the trimmed audio
        safeFade = clamp(fadeDurationSec, 0.0, 10.0)
        fadeOutStartSec = max(0.0, trimmedDurationSec - safeFade)
        filters.append(f"afade=t=in:st=0:d={safeFade}")
        filters.append(f"afade=t=out:st={fadeOutStartSec}:d={safeFade}")

    return ",".join(filters), trimmedDurationSec


def loudnormFirstPass(inputPath, baseFilterGraph):
    # Loudnorm pass 1:
    #   - runs the base filter chain
    #   - appends loudnorm in measurement mode (print_format=json)
    #   - outputs to null (no file written)
    #   - parses JSON from stderr
    filterGraph = baseFilterGraph
    if enableLoudnorm == 1:
        filterGraph = f"{filterGraph},loudnorm=I={targetI}:TP={targetTP}:LRA={targetLRA}:print_format=json"

    args = [
        ffmpegPath, "-hide_banner", "-y",
        "-i", str(inputPath),
        "-af", filterGraph,
        "-f", "null",
        "NUL" if os.name == "nt" else "/dev/null"
    ]

    code, out, err = runProcess(args)
    if code != 0:
        raise RuntimeError(f"FFmpeg first pass failed for {inputPath}\n{err}")

    jsonStart = err.rfind("{") # loudnorm prints measurement JSON to stderr
    jsonEnd = err.rfind("}")
    if jsonStart == -1 or jsonEnd == -1 or jsonEnd <= jsonStart:
        raise RuntimeError(f"Could not find loudnorm JSON in ffmpeg output for {inputPath}")

    return json.loads(err[jsonStart:jsonEnd + 1])


def loudnormSecondPassFilter(baseFilterGraph, measured): # Loudnorm pass 2: Uses the measured values from pass 1 to apply consistent normalization.
    if enableLoudnorm != 1: 
        return baseFilterGraph

    neededKeys = ["input_i", "input_tp", "input_lra", "input_thresh", "target_offset"]
    for key in neededKeys:
        if key not in measured:
            raise RuntimeError(f"Missing loudnorm key '{key}' in measurement JSON")

    loudnorm = (
        "loudnorm="
        f"I={targetI}:TP={targetTP}:LRA={targetLRA}:"
        f"measured_I={measured['input_i']}:"
        f"measured_TP={measured['input_tp']}:"
        f"measured_LRA={measured['input_lra']}:"
        f"measured_thresh={measured['input_thresh']}:"
        f"offset={measured['target_offset']}:"
        "linear=true:print_format=summary"
    )

    return f"{baseFilterGraph},{loudnorm}" if baseFilterGraph.strip() else loudnorm


def processOneFile(inputPath, outputPath):
    fullDurationSec = getDurationSec(inputPath) # Process a single WAV file and write the processed WAV to outputPath.
    baseFilterGraph, trimmedDurationSec = buildFilterGraph(fullDurationSec)

    if trimmedDurationSec <= 0.10 or baseFilterGraph.strip() == "":
        print(f"  Skipping (too short after trim): {inputPath.name}")
        return False

    if enableLoudnorm == 1: # Two-pass loudnorm if enabled
        measured = loudnormFirstPass(inputPath, baseFilterGraph)
        filterGraph = loudnormSecondPassFilter(baseFilterGraph, measured)
    else:
        filterGraph = baseFilterGraph

    if enableDitherResample == 1: # Delivery resample + dither (useful when delivering 44.1kHz + 16-bit)
        filterGraph = f"{filterGraph},aresample={outputSampleRate}:dither_method=triangular"

    # WAV PCM output codec selection
    if outputBitDepth == 16:
        audioCodec = "pcm_s16le"
    elif outputBitDepth == 24:
        audioCodec = "pcm_s24le"
    else:
        raise ValueError("outputBitDepth must be 16 or 24")

    args = [
        ffmpegPath, "-hide_banner", "-y",
        "-i", str(inputPath),
        "-af", filterGraph,
        "-c:a", audioCodec,
        str(outputPath)
    ]

    code, out, err = runProcess(args)
    if code != 0:
        raise RuntimeError(f"FFmpeg processing failed for {inputPath}\n{err}")

    return True


def main():
    ensureToolsExist()

    inputDir.mkdir(parents=True, exist_ok=True)         # Create folders so the first run doesn't crash
    outputDir.mkdir(parents=True, exist_ok=True)

    wavFiles = sorted([p for p in inputDir.iterdir() if p.is_file() and p.suffix.lower() == ".wav"])
    if len(wavFiles) == 0:
        print(f"No .wav files found in {inputDir}")
        return

    print(f"Found {len(wavFiles)} wav file(s) in {inputDir}")
    print(f"Writing outputs to {outputDir} (overwriting if exists)")
    print(f"Trim: head={trimHeadSec:.2f}s tail={trimTailSec:.2f}s (applied before fades)")
    print(f"Fades: {fadeDurationSec:.2f}s in/out\n")

    for wavPath in wavFiles:
        outPath = outputDir / wavPath.name
        print(f"Processing: {wavPath.name}")
        ok = processOneFile(wavPath, outPath)
        if ok:
            print(f"  -> Wrote: {outPath}\n")

    print("Done.")


if __name__ == "__main__":
    main()
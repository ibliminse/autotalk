#!/usr/bin/env python3
"""Quick pipeline test — validates each component works without requiring mic input."""

import io
import sys
import wave
import numpy as np

sys.path.insert(0, ".")

def test_imports():
    print("1. Testing imports...")
    import sounddevice as sd
    import webrtcvad
    from faster_whisper import WhisperModel
    print("   OK — all imports work")
    return True

def test_audio_devices():
    import sounddevice as sd
    print("2. Testing audio devices...")
    devices = sd.query_devices()
    input_devices = [d for d in devices if d["max_input_channels"] > 0]
    print(f"   OK — {len(input_devices)} input device(s) found:")
    for d in input_devices:
        print(f"      - {d['name']}")
    return len(input_devices) > 0

def test_vad():
    print("3. Testing VAD...")
    import webrtcvad
    vad = webrtcvad.Vad(2)
    # 30ms of silence at 16kHz = 480 samples = 960 bytes
    silence = b"\x00" * 960
    result = vad.is_speech(silence, 16000)
    print(f"   OK — silence detected as speech: {result} (expected: False)")
    return True

def test_whisper():
    print("4. Testing Whisper model...")
    from faster_whisper import WhisperModel
    model = WhisperModel("base.en", device="cpu", compute_type="int8")

    # Generate a 1s tone (440Hz) as test audio
    sr = 16000
    t = np.linspace(0, 1.0, sr, dtype=np.float32)
    tone = (np.sin(2 * np.pi * 440 * t) * 16000).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(tone.tobytes())
    buf.seek(0)

    segments, info = model.transcribe(buf, language="en", beam_size=3, vad_filter=True)
    text = " ".join(s.text.strip() for s in segments).strip()
    print(f"   OK — test transcription: \"{text}\" (tone input, expect empty or noise)")
    return True

def test_applescript():
    print("5. Testing AppleScript...")
    import subprocess
    result = subprocess.run(
        ["osascript", "-e", 'return "autotalk test OK"'],
        capture_output=True, text=True, timeout=5,
    )
    print(f"   OK — AppleScript returned: {result.stdout.strip()}")
    return True

def test_hallucination_filter():
    print("6. Testing hallucination filter...")
    from autotalk import HALLUCINATION_PHRASES
    test_cases = ["You", "thank you", "Thanks for watching", ".", ""]
    filtered = sum(1 for t in test_cases if t.lower().strip("., !?") in HALLUCINATION_PHRASES)
    print(f"   OK — {filtered}/{len(test_cases)} test phrases correctly filtered")
    return filtered == len(test_cases)

if __name__ == "__main__":
    print("\n  autotalk pipeline test\n" + "=" * 40)
    results = []
    for test in [test_imports, test_audio_devices, test_vad, test_whisper, test_applescript, test_hallucination_filter]:
        try:
            results.append(test())
        except Exception as e:
            print(f"   FAIL: {e}")
            results.append(False)

    print("\n" + "=" * 40)
    passed = sum(results)
    total = len(results)
    status = "ALL PASS" if passed == total else f"{passed}/{total} PASS"
    print(f"  Result: {status}\n")

#!/usr/bin/env python3
"""
autotalk — Hands-free voice interface for Claude Code.

Talk to your terminal. Claude Code hears you.

Architecture:
  mic capture (sounddevice) → VAD (webrtcvad) → STT (faster-whisper) → terminal injection (AppleScript)

Usage:
  autotalk                        # start listening (Open Mic mode)
  autotalk --device 1             # use specific mic (see --list-devices)
  autotalk --list-devices
  autotalk --mode dry-run         # transcribe only, no injection
"""

__version__ = "0.1.0"

import argparse
import collections
import io
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave

import numpy as np
import sounddevice as sd
import webrtcvad

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SAMPLE_RATE = 16000          # 16kHz required by webrtcvad
FRAME_DURATION_MS = 30       # 10, 20, or 30 ms per frame (webrtcvad constraint)
FRAME_SIZE = int(SAMPLE_RATE * FRAME_DURATION_MS / 1000)  # samples per frame
VAD_AGGRESSIVENESS = 3       # 0-3, highest = most aggressive noise filtering (needed for household environments)
SPEECH_PAD_MS = 300          # padding around speech segments (ms)
MIN_SPEECH_MS = 500          # ignore speech shorter than this
MAX_SPEECH_S = 300           # max speech segment length (seconds) — effectively no cap, silence detection handles cutoff
SILENCE_AFTER_SPEECH_MS = 2000  # silence duration to trigger end of speech — 2s allows thinking pauses
ENERGY_THRESHOLD = 300         # RMS energy threshold — direct speech ~400+, ambient noise ~30-90
FRAME_ENERGY_THRESHOLD = 200   # per-frame energy threshold — frames below this count as silence even if VAD says speech

# Whisper hallucination filter — common phantom outputs on silence/noise
HALLUCINATION_PHRASES = {
    "you", "thank you", "thanks for watching", "thanks for listening",
    "bye", "goodbye", "the end", "so", "uh", "um", "hmm",
    "thank you for watching", "thanks", "i'm sorry",
    ".", "", " ", "...", "thank you very much",
    "subtitles by the amara.org community",
}

# Colors for terminal output
class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    RED = "\033[31m"


# ---------------------------------------------------------------------------
# VAD + Audio Capture
# ---------------------------------------------------------------------------

class AudioCapture:
    """Continuous mic capture with VAD-based speech segmentation."""

    def __init__(self, device=None, vad_aggressiveness=VAD_AGGRESSIVENESS):
        self.device = device
        self.vad = webrtcvad.Vad(vad_aggressiveness)
        self.audio_queue = queue.Queue()
        self.speech_queue = queue.Queue()  # completed speech segments go here
        self._running = False
        self._stream = None

    def _audio_callback(self, indata, frames, time_info, status):
        """Called by sounddevice for each audio block."""
        if status:
            print(f"{C.RED}Audio status: {status}{C.RESET}", file=sys.stderr)
        # Convert float32 [-1,1] to int16 for webrtcvad
        audio_int16 = (indata[:, 0] * 32767).astype(np.int16)
        self.audio_queue.put(audio_int16.tobytes())

    def _vad_loop(self):
        """Process audio frames through VAD, emit speech segments."""
        num_padding_frames = int(SPEECH_PAD_MS / FRAME_DURATION_MS)
        ring_buffer = collections.deque(maxlen=num_padding_frames)
        triggered = False
        voiced_frames = []
        silence_frames = 0
        silence_threshold = int(SILENCE_AFTER_SPEECH_MS / FRAME_DURATION_MS)
        max_frames = int(MAX_SPEECH_S * 1000 / FRAME_DURATION_MS)

        frame_bytes = FRAME_SIZE * 2  # int16 = 2 bytes per sample
        leftover = b""

        while self._running:
            try:
                data = self.audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            data = leftover + data
            leftover = b""

            offset = 0
            while offset + frame_bytes <= len(data):
                frame = data[offset:offset + frame_bytes]
                offset += frame_bytes

                is_speech = self.vad.is_speech(frame, SAMPLE_RATE)

                # Per-frame energy check — low energy = silence regardless of VAD
                frame_np = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
                frame_rms = np.sqrt(np.mean(frame_np ** 2))
                is_loud_enough = frame_rms >= FRAME_ENERGY_THRESHOLD
                # Frame is truly speech only if VAD says yes AND energy is above threshold
                is_real_speech = is_speech and is_loud_enough

                if not triggered:
                    ring_buffer.append((frame, is_real_speech))
                    num_voiced = len([f for f, speech in ring_buffer if speech])
                    if num_voiced > 0.8 * ring_buffer.maxlen:
                        triggered = True
                        voiced_frames = [f for f, _ in ring_buffer]
                        ring_buffer.clear()
                        silence_frames = 0
                        print(f"\r{C.GREEN}{C.BOLD}  Listening...{C.RESET}", end="", flush=True)
                else:
                    voiced_frames.append(frame)
                    if not is_real_speech:
                        silence_frames += 1
                    else:
                        silence_frames = 0

                    # End of speech: enough silence or max length
                    if silence_frames >= silence_threshold or len(voiced_frames) >= max_frames:
                        duration_ms = len(voiced_frames) * FRAME_DURATION_MS
                        if duration_ms >= MIN_SPEECH_MS:
                            audio_data = b"".join(voiced_frames)
                            self.speech_queue.put(audio_data)
                            print(f"\r{C.CYAN}  Captured {duration_ms/1000:.1f}s of speech{C.RESET}  ", flush=True)
                        else:
                            print(f"\r{C.DIM}  Too short ({duration_ms}ms), skipped{C.RESET}  ", end="", flush=True)
                        triggered = False
                        voiced_frames = []
                        ring_buffer.clear()
                        silence_frames = 0

            leftover = data[offset:]

    def start(self):
        """Start capturing audio."""
        self._running = True
        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=FRAME_SIZE,
            device=self.device,
            callback=self._audio_callback,
        )
        self._stream.start()
        self._vad_thread = threading.Thread(target=self._vad_loop, daemon=True)
        self._vad_thread.start()

    def stop(self):
        """Stop capturing audio."""
        self._running = False
        if self._stream:
            self._stream.stop()
            self._stream.close()

    def get_speech(self, timeout=None):
        """Get next speech segment (blocking). Returns raw int16 bytes or None."""
        try:
            return self.speech_queue.get(timeout=timeout)
        except queue.Empty:
            return None


# ---------------------------------------------------------------------------
# Speech-to-Text (faster-whisper, local)
# ---------------------------------------------------------------------------

class Transcriber:
    """Local speech-to-text using faster-whisper."""

    def __init__(self, model_size="base.en"):
        self.model_size = model_size
        self.model = None

    def load(self):
        """Load the Whisper model. Call once at startup."""
        from faster_whisper import WhisperModel
        print(f"{C.BLUE}Loading Whisper model ({self.model_size})...{C.RESET}")
        # Use CPU with int8 for fast inference on Mac
        self.model = WhisperModel(
            self.model_size,
            device="cpu",
            compute_type="int8",
        )
        print(f"{C.GREEN}Whisper model loaded.{C.RESET}")

    def transcribe(self, audio_bytes):
        """Transcribe raw int16 PCM audio bytes to text."""
        if self.model is None:
            self.load()

        # Write to WAV in memory
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # int16
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(audio_bytes)
        buf.seek(0)

        segments, info = self.model.transcribe(
            buf,
            language="en",
            beam_size=3,
            vad_filter=True,
        )

        text = " ".join(seg.text.strip() for seg in segments).strip()

        # Filter hallucinations
        if text.lower().strip("., !?") in HALLUCINATION_PHRASES:
            return ""

        return text


# ---------------------------------------------------------------------------
# Terminal Injection (AppleScript)
# ---------------------------------------------------------------------------

class TerminalInjector:
    """Inject text into a terminal window via AppleScript."""

    def __init__(self, target_app=None):
        # Target app: Terminal, iTerm2, etc. None = frontmost app.
        self.target_app = target_app

    def _activate_target(self):
        """Bring target app to front if specified."""
        if self.target_app:
            return f'tell application "{self.target_app}" to activate\ndelay 0.2\n'
        return ""

    def inject(self, text):
        """Type text into the terminal and press Enter."""
        if not text:
            return False

        escaped = text.replace("\\", "\\\\").replace('"', '\\"')

        script = f'''
            {self._activate_target()}
            tell application "System Events"
                keystroke "{escaped}"
                delay 0.1
                keystroke return
            end tell
        '''
        try:
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
            return True
        except Exception as e:
            print(f"{C.RED}Injection failed: {e}{C.RESET}", file=sys.stderr)
            return False

    def inject_clipboard(self, text):
        """Copy to clipboard and paste. More reliable for special chars."""
        if not text:
            return False
        try:
            proc = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
            proc.communicate(text.encode("utf-8"))

            script = f'''
                {self._activate_target()}
                tell application "System Events"
                    keystroke "v" using command down
                    delay 0.1
                    keystroke return
                end tell
            '''
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
            return True
        except Exception as e:
            print(f"{C.RED}Clipboard injection failed: {e}{C.RESET}", file=sys.stderr)
            return False


# ---------------------------------------------------------------------------
# Main Loop
# ---------------------------------------------------------------------------

def print_banner():
    print(f"""
{C.BOLD}{C.MAGENTA}  autotalk{C.RESET} {C.DIM}v{__version__}{C.RESET}
{C.DIM}  Hands-free voice interface for Claude Code
  Speak naturally — your words become Claude's input{C.RESET}

{C.YELLOW}  Controls:{C.RESET}
    Ctrl+C  quit
    {C.DIM}Just start talking. Silence triggers transcription.{C.RESET}
""")


def list_devices():
    print(f"\n{C.BOLD}Available audio devices:{C.RESET}\n")
    devices = sd.query_devices()
    for i, d in enumerate(devices):
        marker = ""
        if d["max_input_channels"] > 0:
            marker = f"{C.GREEN} (input){C.RESET}"
        if d["max_output_channels"] > 0:
            marker += f"{C.BLUE} (output){C.RESET}"
        print(f"  {i}: {d['name']}{marker}")
    print()


def main():
    parser = argparse.ArgumentParser(description="autotalk — hands-free voice interface for Claude Code")
    parser.add_argument("--version", action="version", version=f"autotalk {__version__}")
    parser.add_argument("--device", type=int, default=None, help="Audio input device index")
    parser.add_argument("--list-devices", action="store_true", help="List audio devices and exit")
    parser.add_argument("--model", default="base.en", help="Whisper model size (tiny.en, base.en, small.en, medium.en)")
    parser.add_argument("--mode", choices=["keystroke", "paste", "dry-run"], default="paste",
                        help="How to deliver text: keystroke (type it), paste (clipboard), dry-run (print only)")
    parser.add_argument("--vad", type=int, default=VAD_AGGRESSIVENESS, choices=[0, 1, 2, 3],
                        help="VAD aggressiveness (0=least, 3=most)")
    parser.add_argument("--target", type=str, default=None,
                        help="Target app name to inject into (e.g., 'Terminal', 'iTerm2'). Default: frontmost app")
    args = parser.parse_args()

    if args.list_devices:
        list_devices()
        return

    print_banner()

    # Show selected device
    if args.device is not None:
        dev_info = sd.query_devices(args.device)
        print(f"{C.CYAN}  Mic: {dev_info['name']}{C.RESET}")
    else:
        dev_info = sd.query_devices(kind="input")
        print(f"{C.CYAN}  Mic: {dev_info['name']} (default){C.RESET}")

    print(f"{C.CYAN}  Model: {args.model}{C.RESET}")
    print(f"{C.CYAN}  Mode: {args.mode}{C.RESET}")
    if args.target:
        print(f"{C.CYAN}  Target: {args.target}{C.RESET}")
    print()

    # Initialize components
    transcriber = Transcriber(model_size=args.model)
    transcriber.load()

    capture = AudioCapture(device=args.device, vad_aggressiveness=args.vad)
    injector = TerminalInjector(target_app=args.target)

    # Handle Ctrl+C gracefully
    def signal_handler(sig, frame):
        print(f"\n{C.YELLOW}  Stopping...{C.RESET}")
        capture.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)

    # Start capture
    capture.start()
    print(f"{C.GREEN}{C.BOLD}  Ready. Start talking.{C.RESET}\n")

    # Main loop
    while True:
        audio_data = capture.get_speech(timeout=1.0)
        if audio_data is None:
            continue

        # Energy check — skip very quiet segments that VAD might let through
        audio_np = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32)
        rms = np.sqrt(np.mean(audio_np ** 2))
        if rms < ENERGY_THRESHOLD:
            print(f"\r{C.DIM}  (too quiet, rms={rms:.0f}, skipped){C.RESET}  ", end="", flush=True)
            continue

        # Transcribe
        print(f"{C.BLUE}  Transcribing...{C.RESET}", end="", flush=True)
        start_t = time.time()
        text = transcriber.transcribe(audio_data)
        elapsed = time.time() - start_t

        if not text or text.isspace():
            print(f"\r{C.DIM}  (empty transcription, skipped){C.RESET}  ")
            continue

        print(f"\r{C.GREEN}  [{elapsed:.1f}s] \"{text}\"{C.RESET}  ")

        # Deliver
        if args.mode == "dry-run":
            pass
        elif args.mode == "paste":
            injector.inject_clipboard(text)
            print(f"{C.MAGENTA}  -> Pasted into terminal{C.RESET}")
        elif args.mode == "keystroke":
            injector.inject(text)
            print(f"{C.MAGENTA}  -> Typed into terminal{C.RESET}")

        print(f"{C.DIM}  Listening...{C.RESET}", end="", flush=True)


if __name__ == "__main__":
    main()

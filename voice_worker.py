#!/usr/bin/env python3
"""Background audio, lightweight Keep-Alive Groq Whisper STT (delta preview), adaptive-noise VAD, fast ydotool, agy, edge-tts."""

import asyncio
import http.client
import io
import json
import math
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
import uuid
import wave
from pathlib import Path
import numpy as np

import shutil
AGY_BIN = os.environ.get("RINZLER_AGENT_BIN") or shutil.which("agy") or "agy"
MP3_PATH = "/tmp/rinzler_reply.mp3"
ENV_PATH = Path(__file__).resolve().parent / ".env"
TTS_VOICE = "en-US-GuyNeural"
SAMPLE_RATE = 16000
GROQ_HOST = "api.groq.com"
GROQ_STT_PATH = "/openai/v1/audio/transcriptions"

SILENCE_COMMIT_SEC = 1.5
NO_SPEECH_TIMEOUT_SEC = 6.0

WAKE_RE = re.compile(
    r"^\s*(?:hey|yo|ok|okay|hi)?[\s,]*(?:rinzler|rinsler|rizzler|rinser|wrestler)[\s,:.-]+(.*)$",
    re.IGNORECASE | re.DOTALL,
)

# Instant 0ms filler cleanup (no slow reasoning LLM round-trip)
FILLER_RE = re.compile(r"(?:^|(?<=\s))(?:um+|uh+|er+|ah+)(?:,|\b)\s*", re.IGNORECASE)


def load_env():
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def emit(obj: dict):
    try:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def clean_text_fast(text: str) -> str:
    # Normalize Unicode punctuation to clean ASCII for ydotool
    for src, dst in (
        ("\u202f", " "), ("\u00a0", " "), ("\u2019", "'"), ("\u2018", "'"),
        ("\u201c", '"'), ("\u201d", '"'), ("\u2014", " - "), ("\u2013", "-"), ("\u2026", "..."),
    ):
        text = text.replace(src, dst)
    text = FILLER_RE.sub("", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    if text and text[0].islower():
        text = text[0].upper() + text[1:]
    return text


def pcm_to_wav_bytes(raw_pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(raw_pcm)
    return buf.getvalue()


class GroqClient:
    """Persistent HTTP/1.1 Keep-Alive client for Groq Whisper."""

    def __init__(self, api_key: str, stt_model: str):
        self.api_key = api_key
        self.stt_model = stt_model
        self._lock = threading.Lock()
        self._ctx = ssl.create_default_context()
        self._conn = None

    def _ensure_conn(self):
        if self._conn is None:
            self._conn = http.client.HTTPSConnection(GROQ_HOST, 443, timeout=12, context=self._ctx)

    def _reset_conn(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def warm(self):
        with self._lock:
            try:
                self._ensure_conn()
                self._conn.connect()
            except Exception:
                self._reset_conn()

    def transcribe(self, raw_pcm: bytes, prompt: str = "") -> str:
        wav_bytes = pcm_to_wav_bytes(raw_pcm)
        boundary = f"----RinzlerBoundary{uuid.uuid4().hex}"
        parts = []

        def add_field(name: str, value: str):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )

        add_field("model", self.stt_model)
        add_field("language", "en")
        add_field("response_format", "json")
        add_field("temperature", "0")
        if prompt:
            add_field("prompt", prompt[-200:])

        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
        )
        parts.append(wav_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "Connection": "keep-alive",
            "User-Agent": "rinzler-voice/2.1",
        }

        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_conn()
                    self._conn.request("POST", GROQ_STT_PATH, body=body, headers=headers)
                    resp = self._conn.getresponse()
                    raw = resp.read()
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}: {raw.decode('utf-8', 'ignore')[:200]}")
                    data = json.loads(raw.decode("utf-8"))
                    return str(data.get("text", "")).strip()
                except Exception:
                    self._reset_conn()
                    if attempt == 1:
                        raise
        return ""


class VoiceWorker:
    def __init__(self):
        load_env()
        groq_key = os.environ.get("GROQ_API_KEY", "").strip()
        stt_model = os.environ.get("GROQ_STT_MODEL", "whisper-large-v3-turbo").strip()
        self.groq = GroqClient(groq_key, stt_model) if groq_key else None

        self.whisper_model = None
        self.whisper_lock = threading.Lock()
        self.recording = False
        self.rec_proc = None
        self.play_proc = None
        self.pcm_lock = threading.Lock()
        self.pcm_chunks = []
        self.total_pcm_bytes = 0
        self.heard_speech = False
        self.start_ts = 0.0
        self.last_speech_ts = 0.0
        self.session_id = 0
        self.reader_thread = None
        self.live_thread = None

        emit({"event": "ready", "backend": "groq" if self.groq else "local"})

    def _load_local_whisper(self):
        with self.whisper_lock:
            if self.whisper_model is not None:
                return
            try:
                from faster_whisper import WhisperModel
                self.whisper_model = WhisperModel("base.en", device="cpu", compute_type="int8")
            except Exception as e:
                emit({"event": "error", "message": f"Local Whisper fallback error: {e}"})

    def _stop_playback(self):
        if self.play_proc and self.play_proc.poll() is None:
            try:
                self.play_proc.terminate()
            except Exception:
                pass
            self.play_proc = None

    def _stop_recording_proc(self):
        self.recording = False
        if self.rec_proc and self.rec_proc.poll() is None:
            try:
                self.rec_proc.terminate()
                self.rec_proc.wait(timeout=1.0)
            except Exception:
                try:
                    self.rec_proc.kill()
                except Exception:
                    pass
        self.rec_proc = None

    def start(self):
        self._stop_playback()
        self._stop_recording_proc()
        self.session_id += 1
        sid = self.session_id

        with self.pcm_lock:
            self.pcm_chunks = []
            self.total_pcm_bytes = 0
        self.heard_speech = False
        now = time.monotonic()
        self.start_ts = now
        self.last_speech_ts = now

        if self.groq:
            threading.Thread(target=self.groq.warm, daemon=True).start()

        self.recording = True
        self.rec_proc = subprocess.Popen(
            ["parec", "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        emit({"event": "state", "state": "listening", "label": "DICTATE", "mode": "dictate"})
        self.reader_thread = threading.Thread(target=self._read_audio, args=(sid,), daemon=True)
        self.reader_thread.start()
        self.live_thread = threading.Thread(target=self._live_transcribe_loop, args=(sid,), daemon=True)
        self.live_thread.start()

    def _read_audio(self, sid: int):
        chunk_bytes = 1600  # 50ms of 16kHz s16le mono
        proc = self.rec_proc
        if not proc or not proc.stdout:
            return

        # Adaptive ambient noise floor calibration (ignores laptop fan hum)
        calib_samples = []
        noise_floor = 0.035

        while self.recording and self.session_id == sid:
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            with self.pcm_lock:
                self.pcm_chunks.append(data)
                self.total_pcm_bytes += len(data)
            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            now = time.monotonic()
            if samples.size == 0:
                continue

            rms = float(math.sqrt(float(np.mean(samples * samples))))

            # First 250ms (5 chunks): measure ambient mic floor
            if len(calib_samples) < 5:
                calib_samples.append(rms)
                if len(calib_samples) == 5:
                    noise_floor = max(0.015, sorted(calib_samples)[3])
                emit({"event": "level", "rms": 0.1, "silence": 0.0})
                continue

            speech_thresh = max(0.052, noise_floor * 1.75)

            if rms > speech_thresh:
                self.heard_speech = True
                self.last_speech_ts = now
            else:
                # Slowly track quiet ambient floor downward/stable when not speaking
                noise_floor = noise_floor * 0.96 + min(rms, noise_floor * 1.2) * 0.04

            # Visual level relative to noise floor so bars stay calm on fan noise and jump on voice
            vis = max(0.0, (rms - noise_floor * 0.9) * 14.0)
            level = min(1.0, vis)

            silence_frac = 0.0
            if self.heard_speech:
                silent_for = now - self.last_speech_ts
                if silent_for > 0.35:
                    silence_frac = min(1.0, (silent_for - 0.35) / (SILENCE_COMMIT_SEC - 0.35))
                if silent_for >= SILENCE_COMMIT_SEC:
                    emit({"event": "level", "rms": 0.0, "silence": 1.0})
                    threading.Thread(target=self.stop, daemon=True).start()
                    break
            elif (now - self.start_ts) >= NO_SPEECH_TIMEOUT_SEC:
                self._stop_recording_proc()
                emit({"event": "hide"})
                break

            emit({"event": "level", "rms": round(level, 3), "silence": round(silence_frac, 3)})

    def _transcribe_buffer(self, raw_pcm: bytes, prompt: str = "") -> str:
        if len(raw_pcm) < 3200:
            return ""
        if self.groq:
            try:
                return self.groq.transcribe(raw_pcm, prompt=prompt)
            except Exception as e:
                emit({"event": "error", "message": f"Groq STT error (falling back to local): {e}"})

        if self.whisper_model is None:
            self._load_local_whisper()
        if self.whisper_model is None:
            return ""
        audio = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
        with self.whisper_lock:
            segments, _ = self.whisper_model.transcribe(
                audio,
                beam_size=1,
                vad_filter=True,
                condition_on_previous_text=False,
            )
            return " ".join(s.text.strip() for s in segments).strip()

    def _live_transcribe_loop(self, sid: int):
        # Send ONLY new audio deltas (~1.0s = ~32 KB -> <0.25 Mbps!) instead of re-uploading full WAV
        sent_bytes = 0
        accumulated = ""
        switched_to_agent = False

        while self.recording and self.session_id == sid:
            time.sleep(0.9)
            if not self.recording or self.session_id != sid:
                break
            if not self.heard_speech:
                continue

            with self.pcm_lock:
                total = self.total_pcm_bytes
                if total - sent_bytes < 19200:  # wait for at least ~0.6s of new audio
                    continue
                full = b"".join(self.pcm_chunks)

            # Include tiny 0.15s overlap (4800 bytes) for word boundaries, only send new delta (~32-48 KB)
            start_idx = max(0, sent_bytes - 4800)
            delta = full[start_idx:total]
            sent_bytes = total

            # Skip silent deltas
            s = np.frombuffer(delta, dtype=np.int16).astype(np.float32) / 32768.0
            if s.size == 0 or float(np.max(np.abs(s))) < 0.045:
                continue

            try:
                piece = self._transcribe_buffer(delta, prompt=accumulated)
                if piece and self.recording and self.session_id == sid:
                    accumulated = (accumulated + " " + piece).strip() if accumulated else piece
                    if not switched_to_agent and WAKE_RE.match(accumulated):
                        switched_to_agent = True
                        emit({"event": "mode", "mode": "agent", "label": "RINZLER"})
                    emit({"event": "partial", "text": accumulated})
            except Exception:
                pass

    def stop(self):
        if not self.recording:
            return
        sid = self.session_id
        self._stop_recording_proc()
        if self.reader_thread and self.reader_thread.is_alive() and threading.current_thread() != self.reader_thread:
            self.reader_thread.join(timeout=0.4)

        emit({"event": "state", "state": "thinking", "label": "SENDING"})
        threading.Thread(target=self._finalize, args=(sid,), daemon=True).start()

    def _fast_type(self, text: str):
        subprocess.run(["ydotool", "type", "-d", "1", "-H", "0", "--", text], check=False)

    def _finalize(self, sid: int):
        with self.pcm_lock:
            raw = b"".join(self.pcm_chunks)

        if len(raw) < 6400 or not self.heard_speech:
            emit({"event": "hide"})
            return

        try:
            text = self._transcribe_buffer(raw)
        except Exception as e:
            emit({"event": "reply", "text": f"STT error: {e}"})
            return

        if self.session_id != sid or not text:
            if self.session_id == sid:
                emit({"event": "hide"})
            return

        m = WAKE_RE.match(text)
        if m:
            query = m.group(1).strip() or text
            emit({"event": "state", "state": "thinking", "label": "RINZLER", "mode": "agent"})
            emit({"event": "partial", "text": query})
            prompt = (
                "Respond concisely (1-3 spoken sentences, no markdown formatting) "
                f"to this voice request from Malhar: {query}"
            )
            try:
                res = subprocess.run(
                    [AGY_BIN, "-p", prompt, "--output-format", "json", "--mode", "accept-edits"],
                    cwd=os.path.expanduser("~"),
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                raw_out = res.stdout.strip()
                try:
                    parsed = json.loads(raw_out)
                    reply = str(parsed.get("result") or parsed.get("response") or parsed.get("text") or raw_out)
                except Exception:
                    reply = raw_out or "No response."
            except Exception as e:
                reply = f"Error: {e}"

            if self.session_id != sid:
                return
            emit({"event": "reply", "text": reply})
            self._speak(reply)
            return

        cleaned = clean_text_fast(text)
        if self.session_id != sid:
            return

        emit({"event": "hide"})
        time.sleep(0.03)
        self._fast_type(cleaned)

    def _speak(self, text: str):
        try:
            import edge_tts

            async def _gen():
                comm = edge_tts.Communicate(text[:500], TTS_VOICE)
                await comm.save(MP3_PATH)

            asyncio.run(_gen())
            self.play_proc = subprocess.Popen(
                ["bash", "-c", f"ffmpeg -y -loglevel quiet -i {MP3_PATH} -f wav - | pw-play -"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            emit({"event": "error", "message": f"TTS error: {e}"})

    def cancel(self):
        self.session_id += 1
        self._stop_recording_proc()
        self._stop_playback()


def main():
    worker = VoiceWorker()

    def _shutdown(*_args):
        worker.cancel()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        cmd = msg.get("cmd")
        if cmd == "start":
            worker.start()
        elif cmd == "stop":
            worker.stop()
        elif cmd == "cancel":
            worker.cancel()


if __name__ == "__main__":
    main()

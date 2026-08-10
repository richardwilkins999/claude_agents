#!/usr/bin/env python3
"""Local voice daemon for Bob & Claire — hands-free, offline speech.

Pipeline:
  arecord (mic) -> energy VAD -> buffer a WHOLE utterance -> faster-whisper STT
  -> wake-word gate/routing -> POST /ask (streaming) -> Piper TTS per sentence
  -> aplay (speakers)

Design notes (these fix the v1 problems):
  * Utterance aggregation — audio is buffered until ~1.2 s of silence, so a
    full sentence becomes ONE request instead of one request per word.
  * Wake gating — only speech addressed to "Bob"/"Claire" is dispatched, plus
    a short follow-up window after each exchange so conversation flows.
    Everything else is dropped for free (no LLM turn, no cost).
  * Echo suppression — the mic is closed while speaking and its buffer flushed
    afterwards, so the daemon never transcribes its own voice.
  * Streaming speech — the reply is spoken sentence-by-sentence as it arrives,
    so you hear the first words in seconds rather than after the whole turn.
  * Fuzzy wake words — "clear/claire/clara", "hey bob/he bought/they bought".

Audio goes through PipeWire (ALSA `pipewire` device) so it follows the default
speaker/mic — connect a Bluetooth headset and it is used automatically.

Config via env (see voice.env.example):
  VOICE_MIC / VOICE_OUT   audio devices (default "pipewire"; e.g. plughw:1,0)
  VOICE_STT               "whisper" (default) or "vosk"
  VOICE_WHISPER           whisper model size (default small.en)
  VOICE_MODEL             Vosk model dir (fallback STT)
  VOICE_DIR               Piper voices dir (default ~/voice)
  VOICE_DEFAULT           starting target (default bob)
  VOICE_FOLLOWUP_SEC      seconds after a reply you can talk without a wake
                          word (default 25)
  VOICE_SILENCE_SEC       silence that ends an utterance (default 1.2)
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

HOME = Path.home()
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
MIC = os.environ.get("VOICE_MIC", "pipewire")
OUT = os.environ.get("VOICE_OUT", "pipewire")
# PipeWire node NAME to play to (survives reconnects, unlike node ids)
OUT_TARGET = os.environ.get("VOICE_OUT_TARGET", "").strip()
# PipeWire node NAME to capture from (e.g. a Bluetooth speakerphone mic)
MIC_TARGET = os.environ.get("VOICE_MIC_TARGET", "").strip()
VOICE_DIR = Path(os.environ.get("VOICE_DIR", str(HOME / "voice")))
PIPER = str(HOME / "claude-sdk/.venv/bin/piper")
STT_KIND = os.environ.get("VOICE_STT", "whisper").lower()
WHISPER_SIZE = os.environ.get("VOICE_WHISPER", "small.en")
# CPU threads for whisper; more threads = lower latency on bigger models
WHISPER_THREADS = int(os.environ.get("VOICE_WHISPER_THREADS", "8"))
VOSK_DIR = os.environ.get("VOICE_MODEL", str(VOICE_DIR / "vosk-model"))
RATE = 16000
CHUNK = 2048                     # bytes read per loop (~64 ms of 16k mono s16)
SILENCE_SEC = float(os.environ.get("VOICE_SILENCE_SEC", "1.2"))
FOLLOWUP_SEC = float(os.environ.get("VOICE_FOLLOWUP_SEC", "25"))
MAX_UTTER_SEC = 20.0             # hard cap on one utterance
MIN_UTTER_SEC = 0.35             # ignore blips
# Speech/silence threshold. Auto-calibrated from the room's noise floor at
# startup unless VOICE_RMS is set explicitly (mics vary hugely in level).
RMS_SILENCE = int(os.environ.get("VOICE_RMS", "0")) or None

PORT = {"bob": 7789, "claire": 7788}
VOICE_FILE = {"bob": VOICE_DIR / "bob.onnx", "claire": VOICE_DIR / "claire.onnx"}
target = os.environ.get("VOICE_DEFAULT", "bob")
last_exchange = 0.0              # when the last reply finished (follow-up window)


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- speaking --
_speak_proc = None
_speak_lock = threading.Lock()
speaking = threading.Event()     # set while audio is playing (mic is closed)


def stop_speaking():
    global _speak_proc
    with _speak_lock:
        if _speak_proc and _speak_proc.poll() is None:
            try:
                _speak_proc.terminate()
            except Exception:
                pass
        _speak_proc = None


def _play(path):
    """Play a wav. If VOICE_OUT_TARGET is set (a PipeWire node *name*, e.g. a
    Bluetooth speaker), route there explicitly — node ids change on every
    reconnect, names don't. Otherwise use the ALSA device in VOICE_OUT."""
    global _speak_proc
    if OUT_TARGET:
        cmd = ["pw-play", "--target", OUT_TARGET, path]
    else:
        cmd = ["aplay", "-D", OUT, "-q", path]
    p = subprocess.Popen(cmd, stderr=subprocess.DEVNULL)
    with _speak_lock:
        _speak_proc = p
    p.wait()
    with _speak_lock:
        _speak_proc = None
    if p.returncode not in (0, -15) and OUT_TARGET:
        # target vanished (speaker off?) — fall back to the default sink
        subprocess.run(["aplay", "-D", "pipewire", "-q", path],
                       stderr=subprocess.DEVNULL)


def speak(who, text):
    """Synthesize one chunk of text in who's voice and play it (blocking)."""
    text = (text or "").strip()
    if not text:
        return
    wav = f"/tmp/voiced-{who}-{os.getpid()}.wav"
    speaking.set()
    try:
        subprocess.run([PIPER, "--model", str(VOICE_FILE[who]),
                        "--output_file", wav],
                       input=text.encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=90)
        _play(wav)
    except Exception as e:
        log(f"tts error: {e}")
    finally:
        speaking.clear()


def beep(kind="heard"):
    """Short tone so you know you were heard / that work is in progress."""
    wav = f"/tmp/voiced-beep-{kind}.wav"
    if not os.path.exists(wav):
        import math
        import struct
        freq, dur, vol = (880, 0.09, 0.25) if kind == "heard" else (440, 0.12, 0.2)
        n = int(RATE * dur)
        frames = b"".join(struct.pack("<h",
                          int(vol * 32767 * math.sin(2 * math.pi * freq * i / RATE)
                              * min(1, (n - i) / (RATE * 0.03))))
                          for i in range(n))
        with wave.open(wav, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
            w.writeframes(frames)
    speaking.set()
    try:
        _play(wav)
    finally:
        speaking.clear()


# --------------------------------------------------------------------- STT --
class STT:
    """Transcribe a whole utterance (raw 16k mono s16 bytes) -> text."""

    def __init__(self):
        self.kind = STT_KIND
        if self.kind == "whisper":
            try:
                from faster_whisper import WhisperModel
                t0 = time.time()
                self.model = WhisperModel(
                    WHISPER_SIZE, device="cpu", compute_type="int8",
                    download_root=str(VOICE_DIR / "whisper"),
                    cpu_threads=WHISPER_THREADS, num_workers=1)
                log(f"STT: faster-whisper {WHISPER_SIZE} ready "
                    f"({time.time()-t0:.0f}s, {WHISPER_THREADS} threads)")
                return
            except Exception as e:
                log(f"whisper unavailable ({e}); falling back to vosk")
                self.kind = "vosk"
        from vosk import Model, KaldiRecognizer, SetLogLevel  # noqa
        SetLogLevel(-1)
        self._KaldiRecognizer = KaldiRecognizer
        self.model = Model(VOSK_DIR)
        log("STT: vosk ready")

    def transcribe(self, pcm: bytes) -> str:
        if self.kind == "whisper":
            import numpy as np
            audio = (np.frombuffer(pcm, dtype=np.int16).astype("float32")
                     / 32768.0)
            segs, _ = self.model.transcribe(
                audio, language="en", beam_size=1, vad_filter=True,
                condition_on_previous_text=False)
            return " ".join(s.text for s in segs).strip()
        rec = self._KaldiRecognizer(self.model, RATE)
        rec.AcceptWaveform(pcm)
        return json.loads(rec.FinalResult()).get("text", "").strip()


# ------------------------------------------------------------ wake routing --
# fuzzy: what the recognizer actually produces for these names
BOB_WORDS = r"(?:bob|bobb|rob|bop|hey bob|he bought|they bought|bob's)"
CLAIRE_WORDS = r"(?:claire|clare|clair|clara|clear|declare|glare)"
# "Weak" variants: common words the recognizer produces for these names on
# telephone-quality audio ("Claire," -> "There,"). Only honoured in the LEAD
# position followed by a pause/comma, so a mid-sentence "there" never routes.
WEAK_CLAIRE = r"(?:there|their|they're|share|chair|flair|where)"
WEAK_BOB = r"(?:bop|bomb|bod|bub)"
WAKE_RE = re.compile(rf"\b({BOB_WORDS}|{CLAIRE_WORDS})\b", re.I)
LEAD_RE = re.compile(rf"^\s*(?:hey|ok|okay|hi|yo)?\s*({BOB_WORDS}|{CLAIRE_WORDS})\b[\s,.:!-]*",
                     re.I)
# weak match must be followed by a comma/pause — i.e. it was used as an address
WEAK_LEAD_RE = re.compile(rf"^\s*(?:hey|ok|okay|hi|yo)?\s*({WEAK_CLAIRE}|{WEAK_BOB})\s*[,.:!-]+\s*",
                          re.I)
STOP_RE = re.compile(r"^\s*(stop|quiet|cancel that|shush|never mind|nevermind)\b",
                     re.I)
# things Whisper/Vosk emit for silence or noise — never dispatch these
NOISE_RE = re.compile(
    r"^\s*[\[(]?\s*(thanks? for watching|thank you|you|uh|um|hmm+|mm+|ah|oh|"
    r"bye|silence|music|blank[ _]audio|inaudible|applause|beep|noise|"
    r"sighs?|coughs?)[\s._!?\])]*$", re.I)


def which_name(word):
    if re.fullmatch(CLAIRE_WORDS, word, re.I) or re.fullmatch(WEAK_CLAIRE, word, re.I):
        return "claire"
    return "bob"


def route(text):
    """Return (who, cleaned_text, addressed) — addressed=True if a wake word
    was used, or we're inside the follow-up window."""
    global target
    m = LEAD_RE.match(text)
    if m:                                   # "Bob, ..." / "hey Claire ..."
        target = which_name(m.group(1))
        return target, text[m.end():].strip(), True
    m = WEAK_LEAD_RE.match(text)
    if m:            # "There, what is..." — mis-heard address, comma required
        target = which_name(m.group(1))
        log(f"(weak wake word {m.group(1)!r} -> {target})")
        return target, text[m.end():].strip(), True
    m = WAKE_RE.search(text)
    if m:                                   # "...ask Claire to..."
        target = which_name(m.group(1))
        return target, text.strip(), True
    if time.time() - last_exchange < FOLLOWUP_SEC:
        return target, text.strip(), True    # continuing the conversation
    return target, text.strip(), False


# ---------------------------------------------------------------- dispatch --
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


def speak_stream(who, text_parts):
    """Speak text as it arrives, sentence by sentence (low latency)."""
    buf = ""
    for part in text_parts:
        buf += (" " if buf else "") + part
        while True:
            pieces = SENT_SPLIT.split(buf, maxsplit=1)
            if len(pieces) < 2:
                break
            speak(who, pieces[0])
            buf = pieces[1]
    if buf.strip():
        speak(who, buf)


def ask_and_speak(who, text):
    """Stream the orchestrator's reply and speak it as it comes."""
    global last_exchange
    prefix = "[from Richard, by voice] " if who == "claire" else ""
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT[who]}/ask",
        data=json.dumps({"text": prefix + text}).encode(),
        headers={"Content-Type": "application/json"})
    spoken_any = False
    pending = []
    delegating = False
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                kind = ev.get("kind")
                if kind == "text" and ev.get("text"):
                    speak_stream(who, [ev["text"]])
                    spoken_any = True
                elif kind == "tool":
                    t = (ev.get("text") or "").lower()
                    # tell the user we're waiting on the other agent
                    if not delegating and ("7788" in t or "claire" in t
                                           or "agent[" in t or "task[" in t):
                        delegating = True
                        speak(who, "One moment, I'm checking with Claire."
                              if who == "bob" else "One moment.")
                elif kind == "done":
                    if ev.get("text") and not spoken_any:
                        speak_stream(who, [ev["text"]])
                        spoken_any = True
                elif kind == "error":
                    speak(who, "Sorry, something went wrong.")
                    spoken_any = True
    except Exception as e:
        log(f"ask error: {e}")
        speak(who, f"I couldn't reach {who}.")
    if not spoken_any:
        speak(who, "Done.")
    last_exchange = time.time()


# ------------------------------------------------------------ capture loop --
def rms(buf):
    """Cheap energy estimate over 16-bit samples."""
    import array
    a = array.array("h")
    a.frombytes(buf[:len(buf) - (len(buf) % 2)])
    if not a:
        return 0
    # mean(|x|) is close enough to RMS for gating and much cheaper
    return int(sum(abs(x) for x in a) / len(a))


def open_mic():
    """Capture raw 16k mono s16. If VOICE_MIC_TARGET names a PipeWire node
    (e.g. a Bluetooth mic) capture from it explicitly — names survive
    reconnects and don't depend on the fiddly 'default source' routing."""
    if MIC_TARGET:
        cmd = ["pw-record", "--target", MIC_TARGET, "--rate", str(RATE),
               "--channels", "1", "--format", "s16", "-"]
    else:
        cmd = ["arecord", "-D", MIC, "-f", "S16_LE", "-r", str(RATE),
               "-c", "1", "-t", "raw", "-q"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(0.6)
    return None if p.poll() is not None else p


def flush_mic(mic, seconds=0.6):
    """Discard whatever the mic buffered (e.g. our own speech) without
    blocking forever."""
    import select
    deadline = time.time() + seconds
    while time.time() < deadline:
        r, _, _ = select.select([mic.stdout], [], [], 0.05)
        if not r:
            break
        if not mic.stdout.read(CHUNK):
            break


def calibrate(mic, seconds=1.2):
    """Measure the room's noise floor and derive a speech threshold."""
    levels = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        data = mic.stdout.read(CHUNK)
        if not data:
            break
        levels.append(rms(data))
    floor = sorted(levels)[len(levels) // 2] if levels else 0
    peak = max(levels) if levels else 0
    thresh = max(60, int(floor * 3.5) + 40)   # sensitive, but above the floor
    log(f"calibrated: noise floor ~{floor}, peak {peak}, threshold {thresh}")
    if peak < 8:
        log("WARNING: the input is essentially flat — no working microphone.")
    return thresh


def listen():
    stt = STT()
    log(f"voice daemon — mic {MIC_TARGET or MIC}, out {OUT_TARGET or OUT}, target {target}, "
        f"stt {stt.kind}, silence {SILENCE_SEC}s, follow-up {FOLLOWUP_SEC}s")
    greeted = warned = False
    while True:
        mic = open_mic()
        if mic is None:
            if not warned:
                log(f"no microphone on '{MIC}' — waiting. Connect a headset "
                    f"(voice-bt) or set a default input device.")
                warned = True
            time.sleep(8)
            continue
        warned = False
        if not greeted:
            speak("bob", "Voice is online. Say Bob or Claire.")
            greeted = True
            flush_mic(mic)            # don't transcribe our own greeting
        thresh = RMS_SILENCE or calibrate(mic)
        log("microphone live — listening.")
        buf = bytearray()
        silence_for = 0.0
        speech_seen = False
        try:
            while True:
                if speaking.is_set():
                    # don't record our own voice; drain what arrives meanwhile
                    mic.stdout.read(CHUNK)
                    buf.clear(); silence_for = 0.0; speech_seen = False
                    continue
                data = mic.stdout.read(CHUNK)
                if not data:
                    break
                dur = len(data) / 2 / RATE
                loud = rms(data) > thresh
                if loud:
                    speech_seen = True
                    silence_for = 0.0
                    buf += data
                elif speech_seen:
                    silence_for += dur
                    buf += data          # keep trailing silence for context
                # utterance complete?
                too_long = len(buf) / 2 / RATE >= MAX_UTTER_SEC
                if speech_seen and (silence_for >= SILENCE_SEC or too_long):
                    pcm = bytes(buf)
                    buf.clear(); silence_for = 0.0; speech_seen = False
                    if len(pcm) / 2 / RATE < MIN_UTTER_SEC:
                        continue
                    text = stt.transcribe(pcm)
                    if not text or NOISE_RE.match(text):
                        continue
                    if STOP_RE.match(text):
                        stop_speaking()
                        log("[stop]")
                        continue
                    who, clean, addressed = route(text)
                    if not addressed:
                        log(f"(ignored, no wake word) {text[:60]}")
                        continue
                    if not clean:
                        beep("heard")
                        speak(who, f"{who.capitalize()} here.")
                        flush_mic(mic)
                        globals()["last_exchange"] = time.time()
                        continue
                    log(f"[{who}] {clean}")
                    beep("heard")
                    ask_and_speak(who, clean)
                    flush_mic(mic)          # never hear our own reply
        except Exception as e:
            log(f"capture error: {e}")
        finally:
            try:
                mic.terminate()
            except Exception:
                pass
        log("microphone lost — retrying.")
        time.sleep(3)


if __name__ == "__main__":
    try:
        listen()
    except KeyboardInterrupt:
        stop_speaking()
        sys.exit(0)

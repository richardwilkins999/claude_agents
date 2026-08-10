#!/usr/bin/env python3
"""Local voice daemon for Bob & Claire — hands-free, no browser.

Pipeline: arecord (mic) → Vosk streaming STT → wake-word routing → POST /ask
to Bob (7789) or Claire (7788) → Piper TTS → aplay (speakers).

Say "Bob …" or "Claire …" (or "hey Bob"). Whoever you addressed stays the
target until you name the other. Say "stop"/"quiet" to cut off speech.
Everything runs offline on the machine except the LLM calls themselves.

Audio goes through PipeWire (ALSA `pipewire` device), so it follows whatever
you've set as the default speaker/mic — connect a Bluetooth headset and set it
default, and voice uses it automatically (restart the service after connecting).

Config via env (see voice.env.example):
  VOICE_MIC        capture device   (default "pipewire" — follows default source/BT)
  VOICE_OUT        playback device  (default "pipewire" — follows default sink/BT)
  VOICE_MODEL      Vosk model dir   (default ~/voice/vosk-model)
  VOICE_DIR        Piper voices dir (default ~/voice)
  VOICE_DEFAULT    starting target  (default bob)
Pin a specific device instead of following the default, e.g.
  VOICE_MIC=plughw:1,0   (the analog mic, bypassing PipeWire)
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from vosk import Model, KaldiRecognizer, SetLogLevel

SetLogLevel(-1)
HOME = Path.home()
# route through PipeWire so audio follows the default device (Bluetooth when
# connected); the pipewire ALSA plugin needs XDG_RUNTIME_DIR
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
MIC = os.environ.get("VOICE_MIC", "pipewire")
OUT = os.environ.get("VOICE_OUT", "pipewire")
MODEL_DIR = os.environ.get("VOICE_MODEL", str(HOME / "voice/vosk-model"))
VOICE_DIR = Path(os.environ.get("VOICE_DIR", str(HOME / "voice")))
PIPER = str(HOME / "claude-sdk/.venv/bin/piper")
RATE = 16000

PORT = {"bob": 7789, "claire": 7788}
VOICE_FILE = {"bob": VOICE_DIR / "bob.onnx", "claire": VOICE_DIR / "claire.onnx"}
target = os.environ.get("VOICE_DEFAULT", "bob")

# --- speaking (Piper -> aplay), interruptible -------------------------------
_speak_proc = None
_speak_lock = threading.Lock()


def stop_speaking():
    global _speak_proc
    with _speak_lock:
        if _speak_proc and _speak_proc.poll() is None:
            try:
                _speak_proc.terminate()
            except Exception:
                pass
        _speak_proc = None


def speak(who, text):
    """Synthesize `text` in who's voice and play it. Blocks until done.
    Uses a temp wav file (piping a streaming WAV into aplay's stdin fails on
    the header read)."""
    global _speak_proc
    text = text.strip()
    if not text:
        return
    stop_speaking()
    wav = f"/tmp/voiced-{who}.wav"
    try:
        subprocess.run([PIPER, "--model", str(VOICE_FILE[who]),
                        "--output_file", wav],
                       input=text.encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60)
    except Exception:
        return
    play = subprocess.Popen(["aplay", "-D", OUT, "-q", wav],
                            stderr=subprocess.DEVNULL)
    with _speak_lock:
        _speak_proc = play
    play.wait()
    with _speak_lock:
        _speak_proc = None


# --- ask Bob/Claire ----------------------------------------------------------
def ask(who, text):
    """Send text to the orchestrator; return the spoken reply (final text)."""
    prefix = "[from Richard, by voice] " if who == "claire" else ""
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT[who]}/ask",
        data=json.dumps({"text": prefix + text}).encode(),
        headers={"Content-Type": "application/json"})
    parts = []
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                ev = json.loads(line)
                if ev.get("kind") in ("text", "done") and ev.get("text"):
                    parts.append(ev["text"])
                elif ev.get("kind") == "error":
                    parts.append("Sorry, something went wrong: " + (ev.get("text") or ""))
    except Exception as e:
        return f"I couldn't reach {who}. {e}"
    return " ".join(parts)


# --- wake-word routing -------------------------------------------------------
WAKE = re.compile(r"\b(bob|claire)\b", re.I)
STOP = re.compile(r"^\s*(stop|quiet|cancel|shush|never mind)\s*$", re.I)


def route(text):
    """Pick the target from a leading/embedded name; strip a leading name."""
    global target
    m = WAKE.search(text)
    if m:
        target = m.group(1).lower()
        # strip a leading "bob"/"claire" (with filler) so we don't echo it
        text = re.sub(r"^\s*(hey\s+|ok\s+)?(bob|claire)\b[:,]?\s*", "", text, flags=re.I)
    return target, text.strip()


def open_mic():
    """Start arecord on MIC; return the process, or None if it fails fast."""
    p = subprocess.Popen(
        ["arecord", "-D", MIC, "-f", "S16_LE", "-r", str(RATE), "-c", "1",
         "-t", "raw", "-q"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    time.sleep(0.4)
    if p.poll() is not None:      # exited immediately -> no/invalid mic device
        return None
    return p


# --- main listen loop, supervised so a missing mic just waits ---------------
def listen():
    model = Model(MODEL_DIR)
    rec = KaldiRecognizer(model, RATE)
    rec.SetWords(False)
    print(f"voice daemon starting — mic {MIC}, out {OUT}, target {target}",
          flush=True)
    greeted = False
    warned = False
    while True:
        arec = open_mic()
        if arec is None:
            if not warned:
                print(f"no microphone on '{MIC}' yet — waiting. Connect a "
                      f"Bluetooth headset (voice-bt) or set a default input.",
                      flush=True)
                warned = True
            time.sleep(8)
            continue
        warned = False
        if not greeted:
            speak("bob", "Voice is online. Say Bob or Claire.")
            greeted = True
        print("microphone live — listening.", flush=True)
        try:
            while True:
                data = arec.stdout.read(4000)
                if not data:                 # mic went away (e.g. BT dropped)
                    break
                if not rec.AcceptWaveform(data):
                    continue
                text = json.loads(rec.Result()).get("text", "").strip()
                if not text:
                    continue
                if STOP.match(text):
                    stop_speaking()
                    continue
                who, clean = route(text)
                if not clean:
                    speak(who, f"{who.capitalize()} here.")
                    continue
                print(f"[{who}] {clean}", flush=True)
                reply = ask(who, clean)
                if reply:
                    spoken = reply if len(reply) < 700 else reply[:700] + " …"
                    speak(who, spoken)
        finally:
            try:
                arec.terminate()
            except Exception:
                pass
        print("microphone lost — will retry.", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    listen()

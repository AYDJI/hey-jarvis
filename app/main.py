import hashlib
import hmac
import json
import os
import queue
import secrets
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
from fastapi import FastAPI, File, UploadFile, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from openwakeword.model import Model as OWWModel

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
REPLY_PATH = DATA_DIR / "reply.mp3"
AUTH_PATH = DATA_DIR / "auth.json"

DEFAULT_CONFIG = {
    "wake_model": "hey_jarvis",
    "threshold": 0.5,
    "cooldown_seconds": 2.0,
    "capture_device": "default",
    "playback_device": "default",
    "auto_start": True,
}

_model_lock = threading.Lock()
_oww: OWWModel | None = None
_config = DEFAULT_CONFIG.copy()

# Listener state
_listener_thread: threading.Thread | None = None
_listener_proc: subprocess.Popen | None = None
_playback_proc: subprocess.Popen | None = None
_playback_lock = threading.Lock()
_listener_stop = threading.Event()
_listener_lock = threading.Lock()
_listener_status = {
    "running": False,
    "device": None,
    "last_error": None,
    "last_wake": None,
    "last_score": None,
    "started_at": None,
}

# Event subscribers (websocket queues)
_subscribers: list[queue.Queue] = []
_subscribers_lock = threading.Lock()


def publish(event: dict):
    with _subscribers_lock:
        dead = []
        for q in _subscribers:
            try:
                q.put_nowait(event)
            except Exception:
                dead.append(q)
        for q in dead:
            try:
                _subscribers.remove(q)
            except ValueError:
                pass


def subscribe() -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=200)
    with _subscribers_lock:
        _subscribers.append(q)
    return q


def unsubscribe(q: queue.Queue):
    with _subscribers_lock:
        try:
            _subscribers.remove(q)
        except ValueError:
            pass


def load_config():
    global _config
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text())
            _config = {**DEFAULT_CONFIG, **stored}
        except Exception:
            _config = DEFAULT_CONFIG.copy()
    else:
        _config = DEFAULT_CONFIG.copy()
        save_config()
    return _config


def save_config():
    CONFIG_PATH.write_text(json.dumps(_config, indent=2))


# --- Auth ---
def _load_auth():
    if AUTH_PATH.exists():
        try:
            return json.loads(AUTH_PATH.read_text())
        except Exception:
            return {}
    return {}


def _save_auth(data: dict):
    AUTH_PATH.write_text(json.dumps(data, indent=2))
    try:
        os.chmod(AUTH_PATH, 0o600)
    except Exception:
        pass


def _ensure_session_secret():
    auth = _load_auth()
    if not auth.get("session_secret"):
        auth["session_secret"] = secrets.token_hex(32)
        _save_auth(auth)
    return auth["session_secret"]


def _hash_password(password: str, salt: str | None = None) -> dict:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000)
    return {"salt": salt, "hash": dk.hex(), "algo": "pbkdf2_sha256", "iterations": 200000}


def _verify_password(password: str) -> bool:
    auth = _load_auth()
    pw = auth.get("password")
    if not pw or not pw.get("salt") or not pw.get("hash"):
        return False
    candidate = _hash_password(password, pw["salt"])
    return hmac.compare_digest(candidate["hash"], pw["hash"])


def _password_is_set() -> bool:
    auth = _load_auth()
    pw = auth.get("password")
    return bool(pw and pw.get("hash") and pw.get("salt"))


def _make_session_token() -> str:
    secret = _ensure_session_secret()
    ts = str(int(time.time()))
    nonce = secrets.token_hex(8)
    msg = f"{ts}.{nonce}".encode()
    sig = hmac.new(bytes.fromhex(secret), msg, hashlib.sha256).hexdigest()
    return f"{ts}.{nonce}.{sig}"


def _verify_session_token(token: str) -> bool:
    if not token or token.count(".") != 2:
        return False
    try:
        ts_str, nonce, sig = token.split(".")
        ts = int(ts_str)
    except Exception:
        return False
    # 7 day session
    if abs(int(time.time()) - ts) > 7 * 24 * 3600:
        return False
    secret = _ensure_session_secret()
    msg = f"{ts_str}.{nonce}".encode()
    expected = hmac.new(bytes.fromhex(secret), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _request_authed(request: Request) -> bool:
    token = request.cookies.get("hj_session")
    return _verify_session_token(token)


def _ws_authed(ws: WebSocket) -> bool:
    token = ws.cookies.get("hj_session")
    return _verify_session_token(token)


def _ensure_models():
    try:
        from openwakeword.utils import download_models
        download_models()
    except Exception as e:
        print(f"[warn] Could not download openwakeword models: {e}")


def get_model() -> OWWModel:
    global _oww
    with _model_lock:
        if _oww is None:
            _oww = OWWModel(inference_framework="onnx")
        return _oww


def reload_model():
    global _oww
    with _model_lock:
        _oww = None
    get_model()


def get_available_models():
    try:
        m = get_model()
        names = list(getattr(m, "prediction_buffer", {}).keys())
        if not names:
            names = list(getattr(m, "models", {}).keys())
        return names if names else ["hey_jarvis"]
    except Exception:
        return ["hey_jarvis"]


def _parse_arecord_list(kind: str):
    # kind: 'capture' uses arecord -l, 'playback' uses aplay -l
    cmd = ["arecord", "-l"] if kind == "capture" else ["aplay", "-l"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        text = (out.stdout or "") + "\n" + (out.stderr or "")
    except Exception:
        return []
    devices = []
    current_card = None
    current_card_name = None
    current_desc = None
    for line in text.splitlines():
        line = line.rstrip()
        # card 1: HD3000 [Microsoft® LifeCam HD-3000], device 0: USB Audio [USB Audio]
        m = None
        if line.startswith("card "):
            import re
            m = re.match(r"card\s+(\d+):\s*([^,[]+)\s*(?:\[([^\]]*)\])?,\s*device\s+(\d+):\s*([^\[]+)\s*(?:\[([^\]]*)\])?", line)
            if m:
                card_idx = m.group(1)
                short = (m.group(3) or m.group(2) or "").strip()
                dev_idx = m.group(4)
                dev_desc = (m.group(6) or m.group(5) or "").strip()
                hw = f"plughw:{int(card_idx)},{int(dev_idx)}"
                label = f"{hw} — {short}" + (f" / {dev_desc}" if dev_desc and dev_desc != short else "") + f" ({kind})"
                devices.append({
                    "id": hw,
                    "card": int(card_idx),
                    "device": int(dev_idx),
                    "name": short,
                    "description": dev_desc or short,
                    "label": label,
                })
    return devices


def list_audio_devices():
    devices = {"capture": [], "playback": []}

    # Prefer arecord/aplay -l (works inside containers with /dev/snd)
    devices["capture"] = _parse_arecord_list("capture")
    devices["playback"] = _parse_arecord_list("playback")

    # Fallback to /proc/asound if available (host)
    if not devices["capture"] and not devices["playback"]:
        cards = {}
        try:
            cards_text = Path("/proc/asound/cards").read_text()
            for line in cards_text.splitlines():
                line = line.rstrip()
                parts = line.strip().split(None, 2)
                if len(parts) >= 2 and parts[0].isdigit():
                    idx = parts[0]
                    rest = parts[2] if len(parts) > 2 else parts[1]
                    name = ""
                    desc = rest
                    if "]:" in rest:
                        name_part, desc = rest.split("]:", 1)
                        name = name_part.lstrip("[").strip()
                        desc = desc.strip()
                    cards[idx] = {"index": idx, "name": name, "description": desc}
        except Exception:
            pass
        try:
            pcm_text = Path("/proc/asound/pcm").read_text()
            for line in pcm_text.splitlines():
                line = line.strip()
                if not line or ":" not in line:
                    continue
                try:
                    head, rest = line.split(":", 1)
                    card_idx, dev_idx = head.strip().split("-")
                    info = rest.strip()
                    card = cards.get(str(int(card_idx)), {"index": str(int(card_idx)), "name": f"card{card_idx}", "description": ""})
                    hw = f"plughw:{int(card_idx)},{int(dev_idx)}"
                    info_lower = info.lower()
                    entry = {"id": hw, "card": int(card_idx), "device": int(dev_idx), "name": card["name"], "description": card["description"] or info}
                    if "capture" in info_lower:
                        devices["capture"].append({**entry, "label": f"{hw} — {card['description'] or card['name']} (capture)"})
                    if "playback" in info_lower:
                        devices["playback"].append({**entry, "label": f"{hw} — {card['description'] or card['name']} (playback)"})
                except Exception:
                    continue
        except Exception:
            pass

    # Always include default
    if not any(d["id"] == "default" for d in devices["capture"]):
        devices["capture"].insert(0, {"id": "default", "label": "default (system default capture)", "name": "default", "description": "System default"})
    if not any(d["id"] == "default" for d in devices["playback"]):
        devices["playback"].insert(0, {"id": "default", "label": "default (system default playback)", "name": "default", "description": "System default"})
    return devices


def stop_reply_audio():
    global _playback_proc
    stopped = False
    with _playback_lock:
        proc = _playback_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                stopped = True
                try:
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
            except Exception:
                pass
        _playback_proc = None
    if stopped:
        publish({"event": "reply_stopped"})
    return stopped


def play_reply_audio():
    global _playback_proc
    if not REPLY_PATH.exists():
        publish({"event": "error", "message": "Wake detected but no reply audio is uploaded."})
        return

    # Replacing a reply in progress is a user action, so stop the old playback first.
    stop_reply_audio()

    device = _config.get("playback_device", "default") or "default"
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(REPLY_PATH), "-f", "alsa", device]

    try:
        with _playback_lock:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            _playback_proc = proc
        proc.wait(timeout=60)
        err = ""
        if proc.returncode not in (0, -15):
            try:
                err = (proc.stderr.read() or "").strip()[-500:] if proc.stderr else ""
            except Exception:
                pass
            if device != "default":
                fallback = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-i", str(REPLY_PATH), "-f", "alsa", "default"]
                with _playback_lock:
                    proc2 = subprocess.Popen(fallback, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                    _playback_proc = proc2
                proc2.wait(timeout=60)
                if proc2.returncode not in (0, -15):
                    err2 = (proc2.stderr.read() or "").strip()[-300:] if proc2.stderr else ""
                    publish({"event": "error", "message": f"Playback failed on '{device}': {err} | fallback 'default': {err2}"})
                else:
                    publish({"event": "reply_played", "device": "default", "fallback_from": device})
            else:
                publish({"event": "error", "message": f"Playback failed on 'default': {err}"})
        elif proc.returncode == 0:
            publish({"event": "reply_played", "device": device})
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        publish({"event": "error", "message": "Reply playback timed out"})
    except Exception as e:
        publish({"event": "error", "message": f"Playback error: {e}"})
    finally:
        with _playback_lock:
            if _playback_proc is proc:
                _playback_proc = None

def listener_loop():
    global _listener_status, _listener_proc
    device = _config.get("capture_device", "default")
    chunk_samples = 1280  # 80ms at 16kHz
    chunk_bytes = chunk_samples * 2  # int16

    _listener_status = {**_listener_status, "running": True, "device": device, "last_error": None, "started_at": time.time()}
    publish({"event": "listening", "device": device})

    proc = None
    try:
        model = get_model()
        try:
            model.reset()
        except Exception:
            pass

        cmd = [
            "arecord",
            "-D", device,
            "-f", "S16_LE",
            "-r", "16000",
            "-c", "1",
            "-t", "raw",
            "-q",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _listener_proc = proc
        last_trigger = 0.0
        buf = b""

        while not _listener_stop.is_set():
            if proc.stdout is None:
                break
            data = proc.stdout.read(chunk_bytes)
            if not data:
                if proc.poll() is not None:
                    err = ""
                    try:
                        err = (proc.stderr.read() or b"").decode(errors="ignore").strip()
                    except Exception:
                        pass
                    raise RuntimeError(f"arecord exited ({proc.returncode}): {err[-500:]}")
                time.sleep(0.01)
                continue

            buf += data
            while len(buf) >= chunk_bytes:
                frame = buf[:chunk_bytes]
                buf = buf[chunk_bytes:]
                audio = np.frombuffer(frame, dtype=np.int16)
                try:
                    prediction = model.predict(audio)
                except Exception as e:
                    publish({"event": "error", "message": f"Detection error: {e}"})
                    continue

                for name, score in prediction.items():
                    target = _config.get("wake_model", "hey_jarvis")
                    if not (name == target or name.startswith(target) or target.startswith(name)):
                        continue
                    score_f = float(score)
                    # publish occasional score? no, too noisy. Only wake.
                    if score_f >= float(_config.get("threshold", 0.5)):
                        now = time.time()
                        cooldown = float(_config.get("cooldown_seconds", 2.0))
                        if now - last_trigger >= cooldown:
                            last_trigger = now
                            _listener_status["last_wake"] = now
                            _listener_status["last_score"] = score_f
                            publish({"event": "wake", "model": name, "score": score_f, "time": now})
                            try:
                                model.reset()
                            except Exception:
                                pass
                            # Playback can be interrupted via the UI or POST /api/reply/stop.
                            # Voice-triggered "Jarvis stop" is not bundled by openWakeWord.
                            threading.Thread(target=play_reply_audio, daemon=True).start()
    except Exception as e:
        msg = str(e)
        _listener_status["last_error"] = msg
        publish({"event": "error", "message": msg})
    finally:
        try:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        _listener_proc = None
        _listener_status["running"] = False
        publish({"event": "stopped", "device": device})


def start_listener():
    global _listener_thread
    with _listener_lock:
        if _listener_thread and _listener_thread.is_alive():
            return False, "Listener already running"
        _listener_stop.clear()
        _listener_thread = threading.Thread(target=listener_loop, daemon=True, name="wake-listener")
        _listener_thread.start()
        return True, "Started"


def stop_listener():
    global _listener_thread, _listener_proc
    with _listener_lock:
        if not _listener_thread or not _listener_thread.is_alive():
            _listener_status["running"] = False
            return False, "Listener not running"
        _listener_stop.set()
        proc = _listener_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return True, "Stopping"


load_config()
_ensure_models()
try:
    get_model()
except Exception as e:
    print(f"[warn] Could not pre-load wake model: {e}")

app = FastAPI(title="Hey Jarvis Listener")


PUBLIC_API_PATHS = {"/api/auth/status", "/api/auth/login", "/api/auth/setup", "/api/auth/logout"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        if not _password_is_set():
            return JSONResponse({"ok": False, "error": "Setup required"}, status_code=401)
        if not _request_authed(request):
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    return await call_next(request)


@app.on_event("startup")
def _startup():
    _ensure_session_secret()
    # Allow setting initial password via env var
    env_pw = os.environ.get("APP_PASSWORD")
    if env_pw and not _password_is_set():
        auth = _load_auth()
        auth["password"] = _hash_password(env_pw)
        _save_auth(auth)
        print("[startup] Password set from APP_PASSWORD env var")
    if _config.get("auto_start", True):
        ok, msg = start_listener()
        print(f"[startup] auto_start listener: {msg}")


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "ok": True,
        "setup_required": not _password_is_set(),
        "authenticated": _request_authed(request) if _password_is_set() else False,
    }


@app.post("/api/auth/setup")
async def auth_setup(payload: dict):
    if _password_is_set():
        return JSONResponse({"ok": False, "error": "Password already set"}, status_code=400)
    password = (payload.get("password") or "")
    if len(password) < 12:
        return JSONResponse({"ok": False, "error": "Password must be at least 12 characters"}, status_code=400)
    auth = _load_auth()
    auth["password"] = _hash_password(password)
    auth["session_secret"] = auth.get("session_secret") or secrets.token_hex(32)
    _save_auth(auth)
    token = _make_session_token()
    resp = JSONResponse({"ok": True})
    resp.set_cookie("hj_session", token, httponly=True, samesite="lax", secure=False, max_age=7*24*3600, path="/")
    return resp


@app.post("/api/auth/login")
async def auth_login(payload: dict):
    if not _password_is_set():
        return JSONResponse({"ok": False, "error": "Setup required"}, status_code=400)
    password = (payload.get("password") or "")
    # small constant-time-ish check via verify
    if not _verify_password(password):
        return JSONResponse({"ok": False, "error": "Invalid password"}, status_code=401)
    token = _make_session_token()
    resp = JSONResponse({"ok": True})
    resp.set_cookie("hj_session", token, httponly=True, samesite="lax", secure=False, max_age=7*24*3600, path="/")
    return resp


@app.post("/api/auth/logout")
async def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("hj_session", path="/")
    return resp


@app.get("/api/config")
def read_config():
    return {
        **_config,
        "available_models": get_available_models(),
        "has_reply": REPLY_PATH.exists(),
    }


@app.post("/api/config")
async def update_config(payload: dict):
    global _config
    old = _config.copy()
    for key in ("wake_model", "threshold", "cooldown_seconds", "capture_device", "playback_device", "auto_start"):
        if key in payload:
            _config[key] = payload[key]
    try:
        _config["threshold"] = float(_config["threshold"])
    except Exception:
        _config["threshold"] = 0.5
    _config["threshold"] = max(0.05, min(0.99, _config["threshold"]))
    try:
        _config["cooldown_seconds"] = float(_config["cooldown_seconds"])
    except Exception:
        _config["cooldown_seconds"] = 2.0
    _config["cooldown_seconds"] = max(0.0, min(30.0, _config["cooldown_seconds"]))
    _config["auto_start"] = bool(_config.get("auto_start", True))

    save_config()

    # If model changed, reload
    if payload.get("wake_model") and payload.get("wake_model") != old.get("wake_model"):
        try:
            reload_model()
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"Model load failed: {e}"}, status_code=400)

    # If capture device changed and listener is running, restart it
    restart_needed = payload.get("capture_device") and payload.get("capture_device") != old.get("capture_device")
    restarted = False
    if restart_needed and _listener_status.get("running"):
        stop_listener()
        time.sleep(0.5)
        start_listener()
        restarted = True

    return {"ok": True, "config": _config, "restarted_listener": restarted}


@app.get("/api/audio-devices")
def audio_devices():
    return list_audio_devices()


@app.get("/api/listener/status")
def listener_status():
    return {**_listener_status, "config": {"capture_device": _config.get("capture_device"), "wake_model": _config.get("wake_model"), "threshold": _config.get("threshold")}}


@app.post("/api/listener/start")
def listener_start():
    ok, msg = start_listener()
    return {"ok": ok, "message": msg, "status": _listener_status}


@app.post("/api/listener/stop")
def listener_stop():
    ok, msg = stop_listener()
    return {"ok": ok, "message": msg, "status": _listener_status}


@app.post("/api/reply")
async def upload_reply(file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        return JSONResponse({"ok": False, "error": "Empty file"}, status_code=400)
    if len(data) > 20 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "File too large (max 20MB)"}, status_code=400)
    REPLY_PATH.write_bytes(data)
    return {"ok": True, "size": len(data)}


@app.get("/api/reply")
def get_reply():
    if not REPLY_PATH.exists():
        return JSONResponse({"error": "No reply audio uploaded"}, status_code=404)
    return FileResponse(REPLY_PATH, media_type="audio/mpeg", filename="reply.mp3")


@app.delete("/api/reply")
def delete_reply():
    if REPLY_PATH.exists():
        REPLY_PATH.unlink()
    return {"ok": True}


@app.post("/api/reply/stop")
def stop_reply():
    stopped = stop_reply_audio()
    return {"ok": True, "stopped": stopped}


@app.post("/api/reply/test")
def test_reply():
    if not REPLY_PATH.exists():
        return JSONResponse({"ok": False, "error": "No reply audio uploaded"}, status_code=404)
    threading.Thread(target=play_reply_audio, daemon=True).start()
    return {"ok": True}


def _run_cmd(cmd, timeout=5):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _get_volume():
    # Read Master volume from card 0 by default; fall back to any card.
    for card in ("0", "1"):
        proc = _run_cmd(["amixer", "-c", card, "sget", "Master"])
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and "%" in out:
            import re
            m = re.search(r"\[(\d+)%\]", out)
            muted = "[off]" in out.lower()
            if m:
                return {"ok": True, "volume": int(m.group(1)), "muted": muted, "card": card, "control": "Master"}
    # fallback: try default
    proc = _run_cmd(["amixer", "sget", "Master"])
    out = (proc.stdout or "") + (proc.stderr or "")
    import re
    m = re.search(r"\[(\d+)%\]", out)
    if m:
        return {"ok": True, "volume": int(m.group(1)), "muted": "[off]" in out.lower(), "card": "default", "control": "Master"}
    return {"ok": False, "error": out.strip()[-300:] or "Could not read volume"}


def _set_volume(value: int, mute: bool | None = None):
    value = max(0, min(100, int(value)))
    # Set Master as the primary volume control. Keep PCM/Speaker/Headphone at 100%
    # so they don't compound attenuation (setting all to 30% makes output nearly silent).
    results = []
    card = "0"

    # Ensure output paths are fully open
    for ctl in ["PCM", "Speaker", "Headphone"]:
        cmd = ["amixer", "-c", card, "sset", ctl, "100%", "unmute"]
        proc = _run_cmd(cmd)
        if proc.returncode == 0:
            results.append(f"{ctl}:100%")

    # Apply user volume to Master
    cmd = ["amixer", "-c", card, "sset", "Master", f"{value}%"]
    if mute is True:
        cmd.append("mute")
    elif mute is False:
        cmd.append("unmute")
    proc = _run_cmd(cmd)
    if proc.returncode == 0:
        results.append(f"Master:{value}%")
    else:
        # fallback without card
        cmd = ["amixer", "sset", "Master", f"{value}%"]
        if mute is True:
            cmd.append("mute")
        elif mute is False:
            cmd.append("unmute")
        proc = _run_cmd(cmd)
        if proc.returncode != 0:
            return {"ok": False, "error": ((proc.stderr or proc.stdout or "").strip()[-300:] or "amixer failed")}
        results.append(f"Master:{value}%")

    # ensure auto-mute off
    _run_cmd(["amixer", "-c", card, "sset", "Auto-Mute Mode", "Disabled"])

    status = _get_volume()
    status["applied"] = results
    status["ok"] = True
    return status


@app.get("/api/volume")
def get_volume():
    return _get_volume()


@app.post("/api/volume")
async def set_volume(payload: dict):
    if "volume" not in payload:
        return JSONResponse({"ok": False, "error": "Missing 'volume'"}, status_code=400)
    try:
        value = int(payload["volume"])
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid volume"}, status_code=400)
    mute = payload.get("mute")
    if mute is not None:
        mute = bool(mute)
    return _set_volume(value, mute)


@app.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    import asyncio
    if not _password_is_set() or not _ws_authed(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    q = subscribe()
    try:
        # send initial status
        await ws.send_json({"event": "status", "status": _listener_status, "config": {k: _config.get(k) for k in ("wake_model","threshold","capture_device","playback_device")}})
        while True:
            # drain queue without blocking the event loop
            item = None
            try:
                item = await asyncio.to_thread(q.get, True, 1.0)
            except Exception:
                item = None
            if item is not None:
                await ws.send_json(item)
            # check for incoming messages (non-blocking-ish)
            try:
                msg = await asyncio.wait_for(ws.receive_text(), timeout=0.01)
                if msg:
                    try:
                        data = json.loads(msg)
                        if data.get("type") == "ping":
                            await ws.send_json({"event": "pong"})
                    except Exception:
                        pass
            except asyncio.TimeoutError:
                pass
            except WebSocketDisconnect:
                break
    except WebSocketDisconnect:
        pass
    finally:
        unsubscribe(q)


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")

# Hey Jarvis Listener

A Dockerized, web-controlled wake-word listener. It captures audio from a server microphone, detects a configured wake phrase such as **"Hey Jarvis"** with [openWakeWord](https://github.com/dscripka/openWakeWord), and plays a reply audio file through the server's speaker.

The bundled web UI lets you pick ALSA audio devices, tune detection, upload and test reply audio, control speaker volume, and monitor wake events live.

## Features

- Server-side wake-word detection with openWakeWord (default model: `hey_jarvis`)
- ALSA microphone capture and speaker playback inside the container
- Password-protected web UI with first-run setup
- Select capture/playback devices from detected ALSA hardware
- Adjust model, detection threshold, and cooldown
- Upload an MP3 (or any ffmpeg-playable file, up to 20 MB), test it on the server, or remove it
- Stop reply playback from the UI or API without stopping the listener
- Speaker volume and mute control via ALSA `Master`
- Live activity log over WebSocket (`/ws/events`)
- Optional public access with Cloudflare Tunnel or Tailscale Serve/Funnel

## Requirements

- A Linux host with Docker Engine and (optionally) Docker Compose v2
- An ALSA microphone and speaker/amplifier visible on the host
- `/dev/snd` passed into the container
- No host installation of Python or ffmpeg is needed; everything runs in the image

Check that the host sees your audio devices:

```bash
arecord -l   # capture devices
aplay -l     # playback devices
```

## Quick start

### Docker Compose

```bash
git clone https://github.com/AYDJI/hey-jarvis.git
cd hey-jarvis
mkdir -p data
docker compose up -d --build
```

Open `http://<server-ip>:8787` in your browser.

On first visit, the UI asks you to set a password (minimum 12 characters). The password is stored as a salted PBKDF2-SHA256 hash in `data/auth.json`.

You can also set the initial password non-interactively with `APP_PASSWORD` before the first start (it is only applied if no password is set yet):

```bash
APP_PASSWORD='choose-a-long-password' docker compose up -d
```

### Docker without Compose

```bash
docker build -t hey-jarvis:latest .
mkdir -p data
docker run -d --name hey-jarvis --restart unless-stopped \
  -p 8787:8000 \
  -v "$(pwd)/data:/data" \
  --device /dev/snd:/dev/snd \
  -e DATA_DIR=/data \
  hey-jarvis:latest
```

## Usage

1. Open the web UI and sign in (or set the initial password).
2. Under **Listener**, select the microphone capture device and speaker playback device detected on the server. Click **Refresh devices** after plugging in hardware.
3. Click **Save settings**, then **Start listening**.
4. Under **Reply audio & volume**, upload the audio file that should play when the wake phrase is detected.
5. Use **Test play on server** to check playback, **Stop playback** to interrupt it, and the volume slider to adjust speaker volume.
6. Under **Wake phrase**, choose the model and adjust the threshold/cooldown. Lower thresholds are more sensitive; higher thresholds are stricter.

The listener can start automatically when the container starts (`auto_start` is enabled by default).

## Audio notes

- The wake listener runs `arecord` at 16 kHz mono `S16_LE` against the selected capture device.
- Reply playback runs `ffmpeg` against the selected playback device. If a non-`default` playback device fails, playback falls back to `default`.
- Device IDs look like `plughw:1,0` or `default`. `plughw` is usually the most compatible choice for USB microphones and speakers.
- Volume control targets ALSA card `0` and the `Master` control. It keeps `PCM`, `Speaker`, and `Headphone` at 100% and disables `Auto-Mute Mode` so attenuation is not compounded. If your sound card uses different control names, adjust `_set_volume()` in `app/main.py`.
- The container runs as root, which is usually sufficient with `--device /dev/snd:/dev/snd`. The Compose file also adds the host `audio` group.

## Configuration and data

Everything persistent lives in the mounted `/data` directory (set by `DATA_DIR`):

| File | Purpose |
| --- | --- |
| `config.json` | Wake model, threshold, cooldown, capture/playback devices, auto-start |
| `reply.mp3` | Uploaded reply audio |
| `auth.json` | PBKDF2 password hash, salt, and session signing secret (`chmod 600`) |

Environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `DATA_DIR` | `/data` | Persistent data directory inside the container |
| `APP_PASSWORD` | unset | Optional initial password, applied only when no password exists yet |

Default `config.json` values:

```json
{
  "wake_model": "hey_jarvis",
  "threshold": 0.5,
  "cooldown_seconds": 2.0,
  "capture_device": "default",
  "playback_device": "default",
  "auto_start": true
}
```

## Stopping playback

- Click **Stop playback** in the Reply audio card while audio is playing.
- Or call the authenticated endpoint directly:

```bash
curl -X POST http://<server-ip>:8787/api/reply/stop \
  -H 'Cookie: hj_session=<your-session-cookie>'
```

This terminates the reply playback process only; the wake listener keeps running.

**Voice-triggered stop ("Jarvis stop")** is not included out of the box because openWakeWord does not ship a `jarvis_stop` model. The `/api/reply/stop` endpoint and UI control are ready if you later add a custom wake model or second recognizer.

## Expose remotely (optional)

The API and WebSocket require authentication, but the login page itself is public. Use HTTPS when exposing the service outside your LAN, and prefer a reverse proxy/VPN over exposing port 8787 directly.

### Cloudflare Quick Tunnel

Quick tunnels are useful for temporary public access without opening firewall ports:

```bash
docker run -d --name hey-jarvis-tunnel --restart unless-stopped \
  cloudflare/cloudflared:latest tunnel --no-autoupdate --protocol http2 \
  --url http://<server-ip>:8787
docker logs hey-jarvis-tunnel 2>&1 | grep trycloudflare.com
```

The generated `https://*.trycloudflare.com` hostname changes whenever the quick tunnel is recreated. For a stable hostname, configure a named Cloudflare Tunnel with your own domain.

### Tailscale Serve or Funnel

If Tailscale is running on the host:

```bash
# Reachable only from devices in your tailnet (HTTPS)
tailscale serve --bg --https=443 http://127.0.0.1:8787

# Reachable from the public internet (HTTPS)
tailscale funnel --bg --https=443 http://127.0.0.1:8787
```

Useful commands:

```bash
tailscale serve status
tailscale funnel status
tailscale serve reset
tailscale funnel reset
```

Funnel requires the `funnel` node attribute in your tailnet policy. A minimal policy with the default allow-all rule and Funnel enabled looks like:

```json
{
  "acls": [
    { "action": "accept", "src": ["*"], "dst": ["*:*"] }
  ],
  "nodeAttrs": [
    { "target": ["*"], "attr": ["funnel"] }
  ]
}
```

Only one service can own HTTPS port 443 for a given Tailscale hostname at a time. If that hostname is used by another app, either use a different Funnel port (`8443` or `10000`) or keep the other app on a different node.

## API overview

All `/api/*` routes except the auth endpoints require a valid `hj_session` cookie. The WebSocket at `/ws/events` also requires authentication.

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/auth/status` | Setup/authentication status |
| `POST` | `/api/auth/setup` | Set initial password and sign in |
| `POST` | `/api/auth/login` | Sign in with password |
| `POST` | `/api/auth/logout` | Clear session cookie |
| `GET` | `/api/config` | Read configuration and available models |
| `POST` | `/api/config` | Update configuration |
| `GET` | `/api/audio-devices` | List ALSA capture and playback devices |
| `GET` | `/api/listener/status` | Current listener status |
| `POST` | `/api/listener/start` | Start wake listener |
| `POST` | `/api/listener/stop` | Stop wake listener |
| `POST` | `/api/reply` | Upload reply audio (`multipart/form-data`, field `file`) |
| `GET` | `/api/reply` | Download current reply audio |
| `DELETE` | `/api/reply` | Remove reply audio |
| `POST` | `/api/reply/test` | Play reply audio on the server |
| `POST` | `/api/reply/stop` | Stop current reply playback |
| `GET` | `/api/volume` | Read speaker volume/mute state |
| `POST` | `/api/volume` | Set volume (`{"volume": 0-100, "mute": true|false}`) |
| `WS` | `/ws/events` | Live status/wake/error events |

## Authentication and security notes

- Passwords are hashed with PBKDF2-SHA256 (200,000 iterations, random salt).
- Sessions use a signed, HttpOnly, SameSite=Lax cookie valid for 7 days.
- The cookie is not marked `Secure` so the UI also works over LAN HTTP; put the service behind HTTPS when exposing it remotely.
- There is no login rate limiting built in. If exposing publicly, add rate limiting at your reverse proxy or use a VPN/Tailscale-only setup.
- Forgot password? Stop the container, delete `/data/auth.json` (this resets auth and invalidates sessions, while keeping settings and reply audio), then start it again and complete first-run setup.

## Troubleshooting

- **No capture/playback devices in the UI** — Make sure the container was started with `--device /dev/snd:/dev/snd` and that `arecord -l` / `aplay -l` work on the host. Inside the container, `docker exec hey-jarvis arecord -l` should list devices.
- **`arecord exited` or device busy** — Another process may be holding the ALSA device. Try `plughw:<card>,<device>` or `default`.
- **Wake phrase not detected** — Lower the threshold, confirm the microphone is capturing audio, and check the activity log. The default model `hey_jarvis` expects spoken "Hey Jarvis".
- **No sound on wake** — Confirm a reply file is uploaded, the playback device is correct, and test with **Test play on server**. Check volume/mute in the UI.
- **Volume seems ineffective** — Verify `amixer -c 0 sget Master` changes. Some sound cards expose different controls; adapt `_get_volume()` / `_set_volume()` in `app/main.py`.
- **Playback stops early/timeout** — Playback commands have a 60-second timeout; long files beyond that are terminated.

## Project layout

```text
.
├── Dockerfile
├── docker-compose.yml
├── app/
│   ├── main.py
│   ├── requirements.txt
│   └── static/
│       └── index.html
├── .dockerignore
├── .gitignore
└── README.md
```

The Docker image uses Python 3.11, FastAPI/Uvicorn, openWakeWord with ONNX Runtime, ffmpeg, and ALSA utilities. openWakeWord models are downloaded at build time so the container can run offline later.

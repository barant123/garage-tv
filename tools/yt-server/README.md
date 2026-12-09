# Garage TV YouTube helper (`tools/yt-server`)

Lets YouTube keep playing on the car screen in Drive (for passengers). The car pauses the normal
YouTube player while moving. Drive mode in Garage TV can only play a raw H.264 stream, and a
static site cannot get one from YouTube. This small server, running on your PC, does that step:

```
car (Garage TV, drive mode)  --https-->  tunnel  -->  your PC: yt_server.py  --yt-dlp + ffmpeg-->  YouTube
```

For each video, yt-dlp finds the 720p H.264 video and the AAC audio. ffmpeg copies them, without
re-encoding, into 4-second MPEG-TS pieces (HLS). The car plays those through `canvas-player.js`.
A 10-minute video is fully prepared in about 20 seconds, and playback starts after about 3.

The PC has to be on and online while you want YouTube in the car. Each 720p stream uses about
2-5 Mbit/s of your home **upload**.

## 1. Install (Windows, once)

Open **PowerShell** and run:

```powershell
winget install Python.Python.3.12
winget install Gyan.FFmpeg
```

Close PowerShell and open a new one (so `python` and `ffmpeg` are found), then:

```powershell
cd C:\path\to\garage-tv\tools\yt-server
python -m pip install -r requirements.txt
```

## 2. Pick a secret token and run it

The token keeps strangers off your server once it is reachable from the internet. Use any long
random word, for example `tv-7f3k9q2m`.

```powershell
$env:GTV_TOKEN = "tv-7f3k9q2m"
python yt_server.py
```

It prints `Garage TV YouTube helper on http://127.0.0.1:8765/tv-7f3k9q2m`. Check it at
`http://127.0.0.1:8765/tv-7f3k9q2m/health`, which should say `ok yt-dlp ...`.

To start it by double-click, edit the token in `start-yt-server.bat` and run that. To start it
at sign-in, put a shortcut to the .bat in `shell:startup` (Win+R, type `shell:startup`).

## 3. Give it an https address (the car needs https)

Garage TV is an https page, so the browser refuses a plain `http://` helper. Pick one option.

**Option A, Tailscale Funnel (address never changes, no domain needed).**
1. Install Tailscale (`winget install Tailscale.Tailscale`) and sign in.
2. In the Tailscale admin console, turn on HTTPS certificates and Funnel for your tailnet
   (DNS page and Access controls; the CLI prints a link if anything is missing).
3. Run: `tailscale funnel --bg 8765`
4. Your address is `https://<pc-name>.<tailnet>.ts.net`. The helper URL for Garage TV is
   `https://<pc-name>.<tailnet>.ts.net/tv-7f3k9q2m`.

**Option B, Cloudflare quick tunnel (easiest, but the address changes every time it starts).**
1. `winget install Cloudflare.cloudflared`
2. `cloudflared tunnel --url http://localhost:8765`
3. It prints `https://something-random.trycloudflare.com`. The helper URL is
   `https://something-random.trycloudflare.com/tv-7f3k9q2m`. Update it in Settings after each restart.

**Option C, Cloudflare named tunnel (address never changes, needs a domain on your Cloudflare account).**
In the Cloudflare dashboard go to Zero Trust, then Networks, then Tunnels, and create a tunnel.
Install the connector it shows on the PC, then add a public hostname such as `yt.yourdomain.com`
pointing to `http://localhost:8765`. The helper URL is `https://yt.yourdomain.com/tv-7f3k9q2m`.

## 4. Turn it on in Garage TV

Settings, then Drive mode, then **YouTube helper URL**: paste the URL from step 3 (with the token),
Save, and re-bookmark the car link. In the car, YouTube videos now play through the helper
whenever drive mode is on. If a video fails, the title row shows the reason and a
**normal player** button.

## Endpoints

| Path | What |
|---|---|
| `/<token>/health` | `ok yt-dlp <version>` |
| `/<token>/yt/<id>.m3u8?t=<sec>&h=720` | HLS playlist (EVENT type; grows until the whole video is ready). `t` starts mid-video (resume) |
| `/<token>/yt/s/<session>/segNNNNN.ts` | segments from that playlist |
| `/<token>/yt/<id>.ts?t=<sec>&h=720` | the same video as one continuous MPEG-TS response |

Settings via environment variables: `GTV_TOKEN`, `GTV_ORIGINS` (CORS, default
`https://barant123.github.io,http://localhost:8080,http://127.0.0.1:8080`), `GTV_WORKDIR`
(temporary segments, deleted 3 minutes after the car stops asking), `GTV_MAX_SESSIONS` (default 2).

## When it stops working

YouTube changes things often. Update yt-dlp first: `python -m pip install -U yt-dlp`.
Errors that say "Sign in to confirm you're not a bot" mean YouTube is blocking your connection.
That is rare from a home connection and common from cloud servers.

Using yt-dlp this way is against YouTube's terms of service. This is a personal, non-commercial setup.

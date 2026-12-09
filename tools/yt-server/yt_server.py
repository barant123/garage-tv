"""Garage TV YouTube helper: turns a YouTube video id into an H.264/AAC HLS stream that the
drive-mode canvas player can play (no <video> element needed on the car side).

    python yt_server.py                      # listens on http://127.0.0.1:8765
    python yt_server.py --port 8765 --host 0.0.0.0

Endpoints (all GET, CORS for the Garage TV site):
    /health                       "ok" plus versions
    /yt/<id>.m3u8?t=<sec>&h=720   HLS playlist (EVENT type, grows until the video is fully remuxed)
    /yt/s/<session>/<seg>.ts      segments referenced by that playlist
    /yt/<id>.ts?t=<sec>&h=720     the same video as one continuous MPEG-TS response

How it works: yt-dlp picks the best H.264 video at or under the height limit (720p by default)
plus the AAC audio, and ffmpeg copies both into 4-second MPEG-TS segments without re-encoding.
YouTube slows down one big download to about playback speed, so ffmpeg does not read YouTube
directly: it reads a small loopback endpoint here that fetches the file in 8 MB ranges, which
YouTube serves at full speed.

Environment variables:
    GTV_TOKEN     optional secret. When set, every URL must start with /<token>/ (put
                  https://your-tunnel/<token> in Garage TV Settings). Strongly recommended
                  once the server is reachable from the internet.
    GTV_ORIGINS   comma separated origins allowed by CORS
                  (default: https://barant123.github.io,http://localhost:8080,http://127.0.0.1:8080)
    GTV_WORKDIR   where segments are written (default: a temp folder). Cleaned automatically.
    GTV_MAX_SESSIONS  concurrent videos kept (default 2; the oldest is stopped first)
"""
import argparse, asyncio, hashlib, os, re, secrets, shutil, sys, tempfile, time

import aiohttp
from aiohttp import web
import yt_dlp

ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
TOKEN = os.environ.get('GTV_TOKEN', '').strip().strip('/')
ORIGINS = [o.strip() for o in os.environ.get(
    'GTV_ORIGINS', 'https://barant123.github.io,http://localhost:8080,http://127.0.0.1:8080').split(',') if o.strip()]
WORKDIR = os.environ.get('GTV_WORKDIR') or os.path.join(tempfile.gettempdir(), 'garage-tv-yt')
MAX_SESSIONS = int(os.environ.get('GTV_MAX_SESSIONS', '2'))
IDLE_SECONDS = 180          # stop and delete a session nobody asked for in this long
READY_SEGMENTS = 2          # answer the first playlist request once this many segments exist
FFMPEG = shutil.which('ffmpeg') or 'ffmpeg'

CHUNK = 8 * 1024 * 1024     # bytes per ranged request to YouTube
INTERNAL = secrets.token_urlsafe(12)   # loopback path secret, new every start
PORT = [8765]

sessions = {}               # key -> Session
sources = {}                # source id -> {'url', 'headers', 'size'}


def cors_headers(request):
    origin = request.headers.get('Origin', '')
    allow = origin if origin in ORIGINS else ORIGINS[0]
    return {'Access-Control-Allow-Origin': allow, 'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Range', 'Vary': 'Origin'}


def pick_format(height):
    h = int(height)
    return (f'bv*[vcodec^=avc1][height<={h}][protocol^=http]+ba[acodec^=mp4a][protocol^=http]'
            f'/b[vcodec^=avc1][height<={h}]/b[height<={h}]/b')


def resolve(video_id, height):
    """Ask yt-dlp for direct media URLs (blocking; run in a thread)."""
    opts = {'quiet': True, 'no_warnings': True, 'skip_download': True, 'noplaylist': True,
            'format': pick_format(height)}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info('https://www.youtube.com/watch?v=' + video_id, download=False)
    fmts = info.get('requested_formats') or [info]
    inputs = [{'url': f['url'], 'headers': f.get('http_headers') or info.get('http_headers') or {},
               'vcodec': f.get('vcodec'), 'acodec': f.get('acodec'), 'height': f.get('height'),
               'size': f.get('filesize'), 'protocol': f.get('protocol') or ''} for f in fmts]
    return {'title': info.get('title', ''), 'live': bool(info.get('is_live')), 'duration': info.get('duration'),
            'inputs': inputs}


def ffmpeg_inputs(meta, start, owner):
    args = []
    for inp in meta['inputs']:
        if not meta['live'] and start > 0:
            args += ['-ss', str(start)]
        if inp['protocol'].startswith('http') and not meta['live']:
            sid = secrets.token_urlsafe(9)
            sources[sid] = {'url': inp['url'], 'headers': inp['headers'], 'size': inp['size'], 'owner': owner}
            args += ['-i', f'http://127.0.0.1:{PORT[0]}/_src/{INTERNAL}/{sid}']
        else:
            hdr = ''.join(f'{k}: {v}\r\n' for k, v in inp['headers'].items())
            if hdr:
                args += ['-headers', hdr]
            args += ['-i', inp['url']]
    if len(meta['inputs']) >= 2:
        args += ['-map', '0:v:0', '-map', '1:a:0']
    else:
        args += ['-map', '0:v:0', '-map', '0:a:0?']
    # copy H.264 as is; AAC also copies. Anything else (rare) is converted.
    v = (meta['inputs'][0].get('vcodec') or '')
    args += ['-c:v', 'copy' if v.startswith('avc1') or not v else 'libx264']
    a = ''.join((i.get('acodec') or '') for i in meta['inputs'])
    args += ['-c:a', 'copy' if 'mp4a' in a else 'aac']
    return args


class Session:
    def __init__(self, sid, video_id, start, height):
        self.sid, self.video_id, self.start, self.height = sid, video_id, start, height
        self.dir = os.path.join(WORKDIR, sid)
        self.proc = None
        self.error = None
        self.ready = asyncio.Event()
        self.last = time.time()
        self.created = time.time()
        self.meta = None

    @property
    def playlist(self):
        return os.path.join(self.dir, 'index.m3u8')

    async def run(self):
        try:
            os.makedirs(self.dir, exist_ok=True)
            self.meta = await asyncio.to_thread(resolve, self.video_id, self.height)
            cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-nostdin'] + ffmpeg_inputs(self.meta, self.start, self.sid) + [
                '-f', 'hls', '-hls_time', '4', '-hls_list_size', '0', '-hls_playlist_type', 'event',
                '-hls_flags', 'independent_segments+temp_file',
                '-hls_segment_filename', os.path.join(self.dir, 'seg%05d.ts'),
                '-hls_base_url', f's/{self.sid}/', self.playlist]
            self.proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                             stderr=asyncio.subprocess.PIPE)
            asyncio.create_task(self._watch_ready())
            _, err = await self.proc.communicate()
            if self.proc.returncode not in (0, None) and not self.ready.is_set():
                self.error = (err or b'').decode('utf-8', 'ignore').strip()[-400:] or f'ffmpeg exited {self.proc.returncode}'
        except Exception as e:  # yt-dlp errors land here (private video, age gate, region, bot check...)
            self.error = str(e)[-400:]
        finally:
            self.ready.set()

    async def _watch_ready(self):
        while not self.ready.is_set():
            try:
                with open(self.playlist, encoding='utf-8') as f:
                    txt = f.read()
                if txt.count('#EXTINF') >= READY_SEGMENTS or '#EXT-X-ENDLIST' in txt:
                    self.ready.set()
                    return
            except FileNotFoundError:
                pass
            if self.proc and self.proc.returncode is not None:
                return
            await asyncio.sleep(0.3)

    def stop(self):
        try:
            if self.proc and self.proc.returncode is None:
                self.proc.kill()
        except ProcessLookupError:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)
        drop_sources(self.sid)


def drop_sources(owner):
    for k in [k for k, v in sources.items() if v['owner'] == owner]:
        sources.pop(k, None)


def get_session(video_id, start, height):
    key = f'{video_id}:{start}:{height}'
    s = sessions.get(key)
    if s and s.error:
        s.stop(); sessions.pop(key, None); s = None
    if not s:
        while len(sessions) >= MAX_SESSIONS:
            old_key = min(sessions, key=lambda k: sessions[k].last)
            sessions.pop(old_key).stop()
        sid = hashlib.sha1((key + secrets.token_hex(4)).encode()).hexdigest()[:12]
        s = sessions[key] = Session(sid, video_id, start, height)
        asyncio.create_task(s.run())
    s.last = time.time()
    return s


def params(request):
    vid = request.match_info['vid']
    if not ID_RE.match(vid):
        raise web.HTTPBadRequest(text='bad video id')
    try:
        start = max(0, int(float(request.query.get('t', '0'))))
        height = min(1080, max(144, int(request.query.get('h', '720'))))
    except ValueError:
        raise web.HTTPBadRequest(text='bad t or h')
    return vid, start, height


async def playlist(request):
    vid, start, height = params(request)
    s = get_session(vid, start, height)
    try:
        await asyncio.wait_for(s.ready.wait(), timeout=40)
    except asyncio.TimeoutError:
        raise web.HTTPGatewayTimeout(text='still preparing, try again')
    if s.error:
        raise web.HTTPBadGateway(text='YouTube: ' + s.error)
    try:
        with open(s.playlist, encoding='utf-8') as f:
            body = f.read()
    except FileNotFoundError:
        raise web.HTTPBadGateway(text='no playlist produced')
    return web.Response(text=body, content_type='application/vnd.apple.mpegurl', headers={'Cache-Control': 'no-store'})


async def segment(request):
    sid, name = request.match_info['sid'], request.match_info['name']
    s = next((x for x in sessions.values() if x.sid == sid), None)
    if not s or not re.match(r'^seg\d{5}\.ts$', name):
        raise web.HTTPNotFound()
    s.last = time.time()
    path = os.path.join(s.dir, name)
    if not os.path.exists(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={'Content-Type': 'video/mp2t', 'Cache-Control': 'max-age=3600'})


async def ts_stream(request):
    """One continuous MPEG-TS response (an alternative to HLS)."""
    vid, start, height = params(request)
    try:
        meta = await asyncio.to_thread(resolve, vid, height)
    except Exception as e:
        raise web.HTTPBadGateway(text='YouTube: ' + str(e)[-400:])
    owner = 'ts-' + secrets.token_hex(4)
    cmd = [FFMPEG, '-hide_banner', '-loglevel', 'error', '-nostdin'] + ffmpeg_inputs(meta, start, owner) + ['-f', 'mpegts', 'pipe:1']
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    resp = web.StreamResponse(headers={'Content-Type': 'video/mp2t', 'Cache-Control': 'no-store', **cors_headers(request)})
    await resp.prepare(request)
    try:
        while True:
            chunk = await proc.stdout.read(188 * 512)
            if not chunk:
                break
            await resp.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
        drop_sources(owner)
    return resp


async def source(request):
    """Loopback only: serve a YouTube file to ffmpeg, fetched in CHUNK-sized ranges."""
    if request.match_info['secret'] != INTERNAL:
        raise web.HTTPNotFound()
    src = sources.get(request.match_info['sid'])
    if not src:
        raise web.HTTPNotFound()
    client = request.app['client']
    if not src['size']:
        async with client.get(src['url'], headers={**src['headers'], 'Range': 'bytes=0-0'}) as r:
            m = re.search(r'/(\d+)$', r.headers.get('Content-Range', ''))
            src['size'] = int(m.group(1)) if m else 0
    size = src['size']
    start, end = 0, size - 1
    m = re.match(r'bytes=(\d+)-(\d*)', request.headers.get('Range', ''))
    if m:
        start = int(m.group(1))
        if m.group(2):
            end = min(end, int(m.group(2)))
    if size and start >= size:
        raise web.HTTPRequestRangeNotSatisfiable(headers={'Content-Range': f'bytes */{size}'})
    headers = {'Content-Type': 'application/octet-stream', 'Accept-Ranges': 'bytes', 'Content-Length': str(end - start + 1)}
    if m:
        headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    resp = web.StreamResponse(status=206 if m else 200, headers=headers)
    await resp.prepare(request)
    pos = start
    try:
        while pos <= end:
            stop = min(pos + CHUNK - 1, end)
            for attempt in range(3):
                try:
                    async with client.get(src['url'], headers={**src['headers'], 'Range': f'bytes={pos}-{stop}'}) as r:
                        if r.status not in (200, 206):
                            raise aiohttp.ClientResponseError(r.request_info, (), status=r.status)
                        async for data in r.content.iter_chunked(1 << 16):
                            await resp.write(data)
                            pos += len(data)
                    break
                except aiohttp.ClientError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(1)
            pos = max(pos, stop + 1)
    except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientError):
        pass
    return resp


async def health(request):
    return web.Response(text=f'ok yt-dlp {yt_dlp.version.__version__}')


@web.middleware
async def guard(request, handler):
    headers = cors_headers(request)
    if request.method == 'OPTIONS':
        return web.Response(status=204, headers={**headers, 'Access-Control-Max-Age': '86400'})
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        e.headers.update(headers)
        raise
    if not resp.prepared:
        resp.headers.update(headers)
    return resp


async def janitor(app):
    app['client'] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=30))
    async def loop():
        while True:
            await asyncio.sleep(30)
            for sid, s in list(sessions.items()):
                if time.time() - s.last > IDLE_SECONDS:
                    s.stop(); sessions.pop(sid, None)
    task = asyncio.create_task(loop())
    yield
    task.cancel()
    for s in list(sessions.values()):
        s.stop()
    await app['client'].close()


def make_app():
    app = web.Application(middlewares=[guard])
    p = f'/{TOKEN}' if TOKEN else ''
    app.add_routes([
        web.get(p + '/health', health),
        web.get(p + '/yt/{vid}.m3u8', playlist),
        web.get(p + '/yt/{vid}.ts', ts_stream),
        web.get(p + '/yt/s/{sid}/{name}', segment),
        web.get('/_src/{secret}/{sid}', source),
    ])
    app.cleanup_ctx.append(janitor)
    return app


def main():
    ap = argparse.ArgumentParser(description='Garage TV YouTube helper')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8765)
    a = ap.parse_args()
    PORT[0] = a.port
    if not shutil.which(FFMPEG):
        sys.exit('ffmpeg not found. Install it (Windows: winget install Gyan.FFmpeg) and open a new terminal.')
    os.makedirs(WORKDIR, exist_ok=True)
    print(f'Garage TV YouTube helper on http://{a.host}:{a.port}{"/" + TOKEN if TOKEN else ""}  (Ctrl+C to stop)')
    web.run_app(make_app(), host=a.host, port=a.port, print=None)


if __name__ == '__main__':
    main()

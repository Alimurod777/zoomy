"""Rootless native Zoom fallback. Never treats an open app as admission."""
import asyncio
from collections import deque
import csv
import fcntl
import io
import json
import logging
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import time
import tempfile
from urllib.parse import parse_qsl, urlencode, urlparse

from meeting_state import classify_meeting
from login_link import BrowserLoginLink
from aiohttp import web
from desktop_auth_store import DesktopAuthStore, AccountDesktopAuthStore, AuthStoreError
from native_processes import living_pids

ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)


def native_join_uri(url, name):
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    match = re.search(r'/(?:j|wc)/(\d+)', parsed.path)
    if not (host == 'zoom.us' or host.endswith('.zoom.us')) or not match:
        raise ValueError('Invalid Zoom invitation')
    # Keep invitation/authentication-exception/registration tokens intact.
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
              if k not in {'action', 'confno', 'uname', 'zc'}]
    params += [('action', 'join'), ('confno', match.group(1)), ('zc', '0')]
    if name:
        params.append(('uname', name))
    return f'zoommtg://{host}/join?{urlencode(params)}'


def ocr_lines(tsv):
    groups = {}
    for row in csv.DictReader(io.StringIO(tsv), delimiter='\t', quoting=csv.QUOTE_NONE):
        try:
            if not row.get('text', '').strip() or float(row['conf']) < 35:
                continue
            key = tuple(row[k] for k in ('block_num', 'par_num', 'line_num'))
            groups.setdefault(key, []).append(row)
        except (KeyError, ValueError):
            continue
    lines = []
    for rows in groups.values():
        left = min(int(r['left']) for r in rows)
        top = min(int(r['top']) for r in rows)
        right = max(int(r['left']) + int(r['width']) for r in rows)
        bottom = max(int(r['top']) + int(r['height']) for r in rows)
        lines.append((' '.join(r['text'] for r in rows), (left + right)//2, (top + bottom)//2))
    return lines


def is_home_screen(lines):
    """Require the standalone welcome controls, including common OCR variants."""
    labels = {re.sub(r'[^a-z ]', '', label.casefold()).strip() for label, _, _ in lines}
    return ('sign in' in labels and 'sign up' in labels
            and bool(labels & {'join a meeting', 'jain a meeting'}))


def native_state(lines, meeting_window=False, previously_admitted=False):
    text = ' '.join(line[0] for line in lines)
    controls = 'participants' in text.lower() and ('leave' in text.lower() or 'share' in text.lower())
    # OCR can split Participants into “Parti” and “pants”. Require a toolbar row.
    if not controls:
        for label, right, baseline in lines:
            if label.strip().casefold() != 'leave':
                continue
            row = {name.strip().casefold() for name,x,y in lines
                   if x < right and abs(y-baseline) <= 12}
            if {'audio','video','share'} <= row and row & {'chat','react','more'}:
                controls = True
                break
    if is_home_screen(lines) and not controls:
        return 'ended' if previously_admitted else 'connecting'
    state = classify_meeting(text)
    if state != 'connecting':
        return state
    lower = text.lower().replace('’', "'")
    if 'enter meeting passcode' in lower or 'enter the meeting passcode' in lower:
        return 'passcode_required'
    # Linux Workplace's waiting card is OCR'd as separate lines; its
    # "We've let" prefix is often dropped while the rest stays readable.
    if ('host has joined' in lower and "them know you're here" in lower):
        return 'waiting_room'
    if (previously_admitted and not meeting_window and not controls
            and re.search(r'\b(?:join|jain) a meeting\b', lower)
            and ('sign in' in lower or 'new meeting' in lower or 'schedule' in lower)):
        return 'ended'
    # A launch/home window or video preview is never proof of admission.
    if controls or (previously_admitted and meeting_window):
        return 'admitted'
    # Home offers both Join and Sign in; that is not an authentication demand.
    # Explicit meeting authentication requirements are handled by the classifier.
    return 'connecting'


def blue_audio_buttons(image, preview=False):
    """Candidate filled buttons, only inside a positively identified dialog."""
    from PIL import ImageChops
    r,g,b=image.convert('RGB').split()
    mask=ImageChops.multiply(r.point(lambda v:255 if v<120 else 0),
                            b.point(lambda v:255 if v>160 else 0))
    mask=ImageChops.multiply(mask,g.point(lambda v:255 if 45<v<195 else 0))
    width,height=image.size
    pixels=bytearray(mask.tobytes())
    boxes=[]
    for start in range(len(pixels)):
        if not pixels[start]:
            continue
        pixels[start]=0
        todo=deque([start])
        left=right=start%width
        top=bottom=start//width
        count=0
        while todo:
            index=todo.popleft()
            x,y=index%width,index//width
            left,right=min(left,x),max(right,x)
            top,bottom=min(top,y),max(bottom,y)
            count+=1
            for neighbor in (index-width if y else -1,index+width if y<height-1 else -1,
                             index-1 if x else -1,index+1 if x<width-1 else -1):
                if neighbor>=0 and pixels[neighbor]:
                    pixels[neighbor]=0
                    todo.append(neighbor)
        w,h=right-left+1,bottom-top+1
        position = (left>width*.65 and top>height*.7) if preview else (
            abs((left+right)/2-width/2)<width*.2 and height*.2<top<height*.75)
        if ((35 if preview else 100)<=w<=width*.8 and 18<=h<=70 and count/(w*h)>.55 and position):
            boxes.append((left,top,right+1,bottom+1))
    return boxes


def transient_parent(display, window):
    """Read the WM owner of a dialog, independent of its translated title."""
    import ctypes as c
    try:
        xlib=c.CDLL('libX11.so.6')
        xlib.XOpenDisplay.argtypes=[c.c_char_p]
        xlib.XOpenDisplay.restype=c.c_void_p
        xlib.XGetTransientForHint.argtypes=[c.c_void_p,c.c_ulong,c.POINTER(c.c_ulong)]
        xlib.XCloseDisplay.argtypes=[c.c_void_p]
        xlib.XSync.argtypes=[c.c_void_p,c.c_int]
        xlib.XSetErrorHandler.argtypes=[c.c_void_p]
        xlib.XSetErrorHandler.restype=c.c_void_p
        connection=xlib.XOpenDisplay(display.encode())
        if not connection:
            return None
        # A popup may close between enumeration and this query. Xlib's default
        # BadWindow handler exits the entire bot, so contain that normal race.
        callback=c.CFUNCTYPE(c.c_int,c.c_void_p,c.c_void_p)(lambda _display,_error:0)
        previous=xlib.XSetErrorHandler(c.cast(callback,c.c_void_p))
        try:
            parent=c.c_ulong()
            return str(parent.value) if xlib.XGetTransientForHint(connection,int(window),c.byref(parent)) else None
        finally:
            xlib.XSync(connection,0)
            xlib.XCloseDisplay(connection)
            xlib.XSetErrorHandler(previous)
    except (OSError,ValueError):
        return None


class NativeDesktopLink(BrowserLoginLink):
    """Reuse the expiring VNC transport, with no browser-cookie save operation."""
    async def index(self, request):
        response = await super().index(request)
        html = response.text
        # A consistent native snapshot requires closing Zoom first.
        html = html.replace('id="save"', 'id="save" hidden')
        html = html.replace('Loginni saqlash', 'Zoom Desktop').replace('Zoom login', 'Zoom Desktop')
        return web.Response(text=html, content_type='text/html')

    async def status(self, request):
        sync = getattr(self.browser, 'profile_sync', 'disabled')
        detail = {
            'disabled': 'Profil shu serverda saqlanadi; MongoDB nusxalash o‘chirilgan.',
            'conflict': 'Mahalliy profil MongoDB nusxasidan farq qiladi; umumiy nusxa almashtirilmaydi.',
            'unavailable': 'MongoDB sinxronlash bajarilmadi; mahalliy profil saqlanadi.',
        }.get(sync, 'Profil Zoom yopilgach MongoDB’ga shifrlab nusxalanadi; boshqa serverda qayta login so‘ralishi mumkin.')
        return web.json_response({'phase': 'manual', 'message': 'Zoom Desktop maydonini bosing, so‘ng matn kiriting yoki o‘chiring. “Keep me signed in” bo‘lsa belgilang. ' + detail})

    async def save(self, request):
        return web.json_response({'ok': False, 'message': 'Desktop profilining nusxasi Zoom yopilgach avtomatik saqlanadi. Hozir Zoom oynasida davom eting.'}, status=409)

    async def reload(self, request):
        if getattr(self.browser,'uri',True) is None:
            try:
                async with self.lock:
                    await self.browser.login_status()
                    if await self.browser.click_label('Try again'):
                        return web.json_response({'ok':True,'message':'Zoom login sahifasida qayta urinish bosildi.'})
                return web.json_response({'ok':False,'message':'Try again tugmasi topilmadi. Telegram’da /zoomappretry ilovani qayta ochadi.'},status=409)
            except Exception:
                return web.json_response({'ok':False,'message':'Login yangilanmadi. /zoomappretry bilan qayta oching.'},status=503)
        return web.json_response({'ok': True, 'message': 'Zoom Desktop oynasida davom eting.'})

    async def viewport(self, request):
        return web.json_response({'ok': True})

    async def type_text(self, request):
        try:
            data = await request.json()
            text = data.get('text', '')
            if not isinstance(text, str) or not text or len(text) > 4096:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            return web.json_response({'ok': False, 'message': 'Kiritish uchun matn yozing (4096 belgigacha).'}, status=400)
        async with self.lock:
            try:
                if data.get('replace', True):
                    await self.browser.command('xdotool', 'key', '--clearmodifiers', 'ctrl+a', check=True)
                # stdin avoids putting passwords/OTP in the process command line.
                await self.browser.command('xdotool', 'type', '--clearmodifiers', '--file', '-', input=text.encode(), check=True)
                if data.get('enter'):
                    await self.browser.command('xdotool', 'key', 'Return', check=True)
            except (OSError, RuntimeError, asyncio.TimeoutError):
                return web.json_response({'ok': False, 'message': 'Matn kiritilmadi. Zoom maydonini qayta bosing.'}, status=503)
        return web.json_response({'ok': True, 'message': 'Matn faol maydonga kiritildi.'})

    async def enter(self, request):
        async with self.lock:
            try:
                await self.browser.command('xdotool', 'key', '--clearmodifiers', 'Return', check=True)
            except (OSError, RuntimeError, asyncio.TimeoutError):
                return web.json_response({'ok': False, 'message': 'Enter bajarilmadi. Zoom oynasini qayta bosing.'}, status=503)
        return web.json_response({'ok': True})

    async def edit(self, request):
        try:
            action = (await request.json()).get('action')
            keys = {'backspace': ('BackSpace',), 'select_all': ('ctrl+a',),
                    'clear': ('ctrl+a', 'BackSpace')}[action]
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({'ok': False, 'message': 'Noma’lum tahrirlash amali.'}, status=400)
        async with self.lock:
            try:
                await self.browser.command('xdotool', 'key', '--clearmodifiers', *keys, check=True)
            except (OSError, RuntimeError, asyncio.TimeoutError):
                return web.json_response({'ok': False, 'message': 'Tahrirlash bajarilmadi. Zoom maydonini qayta bosing.'}, status=503)
        return web.json_response({'ok': True, 'message': 'Tanlangan Zoom maydoni tahrirlandi.'})


class NativeZoom:
    def __init__(self, display, sink, stop_event, guest=False, account=False):
        if guest and account:
            raise ValueError('A native profile cannot be both guest and account')
        self.display = display
        self.display_num = int(display.lstrip(':').split('.')[0])
        self.sink = sink
        self.stop_event = stop_event
        self.process = None
        self.wm = None
        self.link = None
        self.lock_file = None
        self.log = None
        self.admitted = False
        self.mic_module = None
        self.mic_source_module = None
        self.lines = []
        self.meeting_window_id = None
        self._fullscreen_window_id = None
        self._share_panel_hidden = False
        self._last_view_attempt = float('-inf')
        self.auth_store = DesktopAuthStore()
        self.guest = guest
        self.account_home = None
        self._account_verified = False
        if account:
            identity=AccountDesktopAuthStore().identity
            name=hashlib.sha256(identity.encode()).hexdigest()[:20]
            self.account_home=ROOT/'.runtime/zoom-accounts'/name
            self.auth_store=AccountDesktopAuthStore(home=self.account_home)
        self.guest_home = None
        self.last_backup = 'not-saved'
        if guest:
            class GuestStore(DesktopAuthStore):
                @property
                def configured(self):
                    return False
            self.auth_store = GuestStore()
        self.profile_sync = 'disabled'
        self.share_seen = False
        self.audio_dialog_open = False
        self.audio_window_rect = None
        self._last_header_ocr = float('-inf')
        self._last_home_ocr = float('-inf')
        self._last_window_probe = float('-inf')
        self._last_state = None
        self._share_signature = None
        self.terminal_reference = None
        self._last_screen_png = None
        self._last_media_bounds = None
        self.preview_join = None
        self._preview_join_clicked_at = float('-inf')
        self.env = {**os.environ, 'DISPLAY': display, 'PULSE_SINK': sink,
                    'LIBGL_ALWAYS_SOFTWARE': '1', 'QT_QPA_PLATFORM': 'xcb',
                    'OMP_THREAD_LIMIT': '2', 'OMP_NUM_THREADS': '2',
                    'XDG_DATA_DIRS': str(ROOT / '.runtime/root/usr/share') + ':' + os.getenv('XDG_DATA_DIRS', '/usr/local/share:/usr/share')}

    async def command(self, *args, input=None, timeout=8, check=False):
        proc = await asyncio.create_subprocess_exec(*args, env=self.env,
                stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(input), timeout)
            if check and proc.returncode != 0:
                raise RuntimeError('Native desktop action failed')
            return out if proc.returncode == 0 else b''
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def open(self, url=None, name='', require_auth=False):
        binary = ROOT / '.runtime/zoom/opt/zoom/ZoomLauncher'
        if not binary.is_file() or not all(shutil.which(p) for p in ('xdotool', 'tesseract', 'openbox')):
            raise RuntimeError('Desktop tayyor emas. bash scripts/setup-zoom-desktop.sh ni bajaring.')
        existing = living_pids((await self.command('pgrep', '-u', str(os.getuid()), '-x', 'zoom')).decode().split())
        if existing:
            raise RuntimeError('Zoom Desktop allaqachon ochiq. Boshqa oynaga ulanmaslik uchun avval uni yoping.')
        # Zoom is a per-user singleton. Never reuse a different recording's app,
        # display, microphone or audio sink.
        self.lock_file = open(ROOT / '.runtime/zoom-desktop.lock', 'a')
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock_file.close()
            self.lock_file = None
            raise RuntimeError('Zoom Desktop boshqa yozuvda band. U tugagach qayta urinib ko‘ring.') from None
        if self.account_home:
            self.account_home.mkdir(parents=True,exist_ok=True,mode=0o700)
            self.account_home.chmod(0o700)
            home=str(self.account_home)
            self.env.update(HOME=home,XDG_CONFIG_HOME=home+'/.config',XDG_DATA_HOME=home+'/.local/share',
                            XDG_CACHE_HOME=home+'/.cache',XDG_STATE_HOME=home+'/.local/state')
        if self.guest:
            self.guest_home = tempfile.TemporaryDirectory(prefix='zoom-guest-',dir=ROOT/'.runtime')
            home = self.guest_home.name
            self.env.update(HOME=home,XDG_CONFIG_HOME=home+'/.config',XDG_DATA_HOME=home+'/.local/share',
                            XDG_CACHE_HOME=home+'/.cache',XDG_STATE_HOME=home+'/.local/state')
        try:
            outcome = await self.auth_store.prepare()
            self.profile_sync = outcome
            logger.info('Desktop profile sync: %s (profile restore does not verify account login)', outcome)
            if outcome == 'conflict':
                logger.warning('Local Desktop profile differs from another server; neither profile will be overwritten')
        except Exception as exc:
            self.profile_sync = 'unavailable'
            logger.warning('Desktop profile sync unavailable: %s; keeping local profile',
                           str(exc) if isinstance(exc, AuthStoreError) else type(exc).__name__)
        # A dedicated silent microphone prevents capturing the server/user's
        # microphone even if Zoom resets its own mute preference.
        mic = f'zoomy_native_mic_{self.display_num}'
        module = await self.command('pactl', 'load-module', 'module-null-sink', 'sink_name='+mic)
        if not module.strip().isdigit():
            raise RuntimeError('Desktop uchun ovozsiz mikrofon tayyorlanmadi.')
        self.mic_module = module.decode().strip()
        # Expose a regular source: Zoom omits sink-monitor sources from its
        # microphone list even when PULSE_SOURCE points to one.
        source = await self.command('pactl','load-module','module-remap-source',
                                    'master='+mic+'.monitor','source_name='+mic+'_source',
                                    'source_properties=device.description=Zoomy_Silent_Microphone')
        if not source.strip().isdigit():
            raise RuntimeError('Desktop uchun virtual mikrofon manbasi tayyorlanmadi.')
        self.mic_source_module = source.decode().strip()
        self.env['PULSE_SOURCE'] = mic+'_source'
        path = ROOT / '.runtime/zoom-desktop.log'
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        self.log = os.fdopen(fd, 'w')
        self.wm = await asyncio.create_subprocess_exec('openbox', '--sm-disable', env=self.env,
                stdout=self.log, stderr=self.log, start_new_session=True)
        self.uri = native_join_uri(url, name) if url else None
        args = [str(binary)] + (['--url='+self.uri] if self.uri and not require_auth else [])
        self.process = await asyncio.create_subprocess_exec(*args,
                env=self.env, cwd=binary.parent, stdout=self.log, stderr=self.log, start_new_session=True)
        if require_auth:
            deadline=time.monotonic()+20
            while time.monotonic()<deadline and not self.stop_event.is_set():
                try:
                    status=await asyncio.wait_for(self.login_status(),max(.1,deadline-time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if status=='signed-in':
                    if self.uri:
                        await self.command(str(binary),'--url='+self.uri,check=True)
                    return
                if status=='sign-in':
                    break
                await asyncio.sleep(.5)
            raise RuntimeError('Desktop akkaunti tasdiqlanmadi. /zoomapplogin orqali kiring, /zoomappdone bilan saqlang.')

    async def control_link(self):
        if not self.link:
            # No timeout: a new tunnel is slow to create, so the link lives
            # exactly as long as this Zoom session; close() tears it down.
            self.link = NativeDesktopLink(self, ttl=None)
            await self.link.open()
        return self.link.url

    async def login_status(self):
        """Positive account controls on the standalone Home screen only."""
        self._account_verified = False
        await self.read_screen()
        if self._last_screen_png:
            from PIL import Image
            image=Image.open(io.BytesIO(self._last_screen_png))
            image=image.resize((image.width*2,image.height*2))
            buffer=io.BytesIO()
            image.save(buffer,format='PNG')
            data=await self.command('tesseract','stdin','stdout','-l','eng','--psm','11','tsv',
                                    input=buffer.getvalue(),timeout=15)
            parsed=ocr_lines(data.decode(errors='replace'))
            self.lines.extend((label,x//2,y//2) for label,x,y in parsed)
            labels=[label.casefold().strip() for label,_,_ in parsed]
        else:
            labels=[label.casefold().strip() for label,_,_ in self.lines]
        if any(re.search(r'\btry again\b|unable to connect|no internet|check your (?:network|internet)',label)
               for label in labels):
            return 'retry-required'
        if any(re.fullmatch(r'sign out|switch account',label) for label in labels):
            self._account_verified = True
            return 'signed-in'
        if any(re.fullmatch(r'sign in|sign in with.*',label) for label in labels):
            return 'sign-in'
        if any(re.search(r'email or ph|or sign in with',label) for label in labels):
            return 'sign-in'
        if any('new meeting' in label for label in labels) and any('schedule' in label for label in labels):
            self._account_verified = True
            return 'signed-in'
        return 'unknown'

    async def network_status(self):
        """Probe public sign-in HTTPS on this host; never send account inputs."""
        import httpx
        try:
            async with httpx.AsyncClient(timeout=8,follow_redirects=False) as client:
                response=await client.get('https://zoom.us/signin',headers={'User-Agent':'Zoomy-network-check/1'})
            code=response.status_code
            logger.info('Native login public HTTPS probe: HTTP %s',code)
            return f'Zoom HTTPS: HTTP {code}'
        except Exception as exc:
            logger.warning('Native login public HTTPS probe failed (%s)',type(exc).__name__)
            return 'Zoom HTTPS: '+type(exc).__name__

    async def snapshot(self):
        if self.process and self.process.returncode is not None:
            return 'ended' if self.admitted and self.process.returncode == 0 else 'disconnected'
        class_ids = (await self.command('xdotool', 'search', '--onlyvisible', '--class', 'zoom')).decode().split()
        # Qt can recreate its Meeting window with no matching WM_CLASS during
        # admission. This display is dedicated to this one Zoom instance.
        title_ids = (await self.command('xdotool','search','--onlyvisible','--name',
                    '^(Zoom Workplace|Zoom Meeting.*|Zoom Webinar.*|Meeting|Webinar)$')).decode().split()
        window_ids = list(dict.fromkeys(class_ids + title_ids))
        if self.meeting_window_id and self.meeting_window_id not in window_ids:
            self.meeting_window_id = None
            self._fullscreen_window_id = None
        meeting_window = self.meeting_window_id is not None and self.meeting_window_id in window_ids
        main_candidates = []
        other_candidates = []
        audio_dialog = False
        self.audio_window_rect = None
        popup_regions = []
        for wid in window_ids[:20]:
            title = (await self.command('xdotool', 'getwindowname', wid)).decode(errors='replace').strip()
            is_audio = bool(re.search(r'(?:audio conference options|join audio)', title, re.I))
            owner = transient_parent(self.display,wid) if wid != self.meeting_window_id else None
            owned_modal = owner is not None and (owner==self.meeting_window_id or owner in window_ids)
            prejoin_window = not self.admitted
            if is_audio or title.casefold() == 'zoom' or owned_modal or prejoin_window:
                audio_dialog = audio_dialog or is_audio
                geometry=(await self.command('xdotool','getwindowgeometry','--shell',wid)).decode()
                values=dict(re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?\d+)$',geometry,re.M))
                if len(values)==4:
                    x,y,w,h=(int(values[k]) for k in ('X','Y','WIDTH','HEIGHT'))
                    if 0<=x<x+w<=1920 and 0<=y<y+h<=1200 and (self.admitted or w*h<1920*1200*.85):
                        if (x,y,x+w,y+h) not in popup_regions:
                            popup_regions.append((x,y,x+w,y+h))
                        if is_audio:
                            self.audio_window_rect=(x,y,x+w,y+h)
            if title.casefold() == 'zoom workplace':
                main_candidates.append(wid)
            elif not is_audio and re.search(r'\b(?:meeting|webinar)\b', title, re.I):
                # e.g. a topic title such as "Ali's Zoom Meeting"; controls must still confirm it.
                other_candidates.append(wid)
            if re.fullmatch(r'(?:Zoom )?(Meeting|Webinar)(?:\s.*)?', title, re.I):
                meeting_window = True
                if self.meeting_window_id != wid:
                    self._share_panel_hidden = False
                self.meeting_window_id = wid
        # The computer-audio dialog is centered, outside the status margins.
        await self.read_screen(margins_only=self.admitted and meeting_window, extra_regions=popup_regions)
        if self.preview_join and not self.admitted and time.monotonic()-self._preview_join_clicked_at>=5:
            x,y=self.preview_join
            await self.command('xdotool','mousemove',str(x),str(y),'click','1')
            self._preview_join_clicked_at=time.monotonic()
            await self.park_pointer()
            logger.info('Native pre-join preview: Join selected without account sign-in')
            return 'connecting'
        # The welcome/join window may cover a live meeting. Look behind it
        # before treating its controls as the end of a meeting.
        tracked = self.meeting_window_id if meeting_window else None
        candidates = list(dict.fromkeys(([tracked] if tracked else []) + main_candidates + other_candidates))
        visible_state = native_state(self.lines)
        home = is_home_screen(self.lines)
        if (candidates and not self.preview_join and not audio_dialog
                and (home or (not self.admitted and visible_state == 'connecting')
                     or (visible_state == 'admitted' and len(candidates)>1 and not (self.admitted and tracked)))):
            if (home and self.admitted) or time.monotonic()-self._last_window_probe >= 5:
                self._last_window_probe = time.monotonic()
                previous = (await self.command('xdotool','getactivewindow')).decode().strip()
                meeting_window = False
                raised = None
                for wid in candidates[:6]:
                    await self.activate_window(wid)
                    await self.hover_footer(wid)
                    await asyncio.sleep(.3)
                    await self.read_screen(extra_regions=popup_regions)
                    raised = wid
                    # Do not cover a waiting card or prompt with the next Home window.
                    candidate_state = native_state(self.lines)
                    if candidate_state not in {'connecting','admitted'} or self.preview_join:
                        break
                    # Only actual visible meeting controls prove which window
                    # to capture. A large Home window is never a substitute.
                    if candidate_state == 'admitted' and await self.window_has_controls(wid):
                        if self.meeting_window_id != wid:
                            self._share_panel_hidden = False
                            logger.info('Native meeting window found behind another Zoom window')
                        self.meeting_window_id = wid
                        meeting_window = True
                        break
                    # The tracked window survives and is not Home: the meeting is
                    # merely covered, with its controls hidden from this probe.
                    if self.admitted and wid == tracked and not is_home_screen(self.lines):
                        meeting_window = True
                        break
                else:
                    # Do not leave Home over a passcode, preview or waiting window.
                    if previous in window_ids and previous != raised:
                        await self.activate_window(previous)
                if self.admitted or not meeting_window:
                    # Before admission prepare() still needs the footer it just revealed.
                    await self.park_pointer()
        signature = next((label.strip().casefold() for label,_,y in self.lines if y < 150
                          and re.search(r"(?:['’]s\s+screen|you are viewing)",label,re.I)), None)
        self.share_seen = self.share_seen or signature is not None or any(
            y < 150 and label.strip().casefold() == 'view options' for label,_,y in self.lines)
        if signature and signature != self._share_signature:
            self._share_signature = signature
            self._share_panel_hidden = False
            self._last_view_attempt = float('-inf')
        self.audio_dialog_open = audio_dialog
        state_lines = list(self.lines)
        if audio_dialog:
            await self.join_computer_audio(refresh=False)
        if any('zoom quit unexpectedly' in line[0].lower() for line in self.lines):
            await self.click_label("Don't send") or await self.click_label('Don’t send')
            return 'connecting'
        state = native_state(state_lines, meeting_window, self.admitted)
        if state in {'ended','removed'} and self._last_screen_png:
            terminal_region = next((rect for rect in popup_regions if classify_meeting(' '.join(
                label for label,x,y in state_lines if rect[0]<=x<rect[2] and rect[1]<=y<rect[3]))
                in {'ended','removed'}), None)
            if terminal_region or not meeting_window:
                self.terminal_reference = (self._last_screen_png, terminal_region or (0,0,1920,1200))
        if state == 'admitted':
            if not self.meeting_window_id and main_candidates:
                for wid in main_candidates:
                    if await self.window_has_controls(wid):
                        self.meeting_window_id = wid
                        break
            if self.meeting_window_id is None:
                state = 'connecting'
            else:
                self.admitted = True
        if state != self._last_state:
            logger.info('Native Desktop state=%s (windows=%d, OCR lines=%d, meeting=%s)', state,
                        len(window_ids), len(state_lines), bool(meeting_window))
            self._last_state = state
        return state

    async def hover_footer(self, wid):
        """Zoom auto-hides its controls; without them a live meeting reads as Home."""
        geometry=(await self.command('xdotool','getwindowgeometry','--shell',wid)).decode()
        values=dict(re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?\d+)$',geometry,re.M))
        if len(values)==4:
            x,y,w,h=(int(values[k]) for k in ('X','Y','WIDTH','HEIGHT'))
            # Same spot ensure_audio_output() uses to reveal the footer.
            await self.command('xdotool','mousemove',str(x+50),str(y+h-20))

    async def window_has_controls(self, wid):
        geometry=(await self.command('xdotool','getwindowgeometry','--shell',wid)).decode()
        values=dict(re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?\d+)$',geometry,re.M))
        if len(values)!=4:
            return False
        x,y,w,h=(int(values[k]) for k in ('X','Y','WIDTH','HEIGHT'))
        lines=[line for line in self.lines if x<=line[1]<x+w and y<=line[2]<y+h]
        return native_state(lines) == 'admitted'

    async def read_screen(self, margins_only=False, extra_regions=()):
        # Read controls/status, never infer host removal from meeting chat text.
        self.preview_join = None
        image = await self.command('ffmpeg', '-loglevel', 'error', '-f', 'x11grab', '-draw_mouse', '0',
                '-s', '1920x1200', '-i', self.display, '-frames:v', '1', '-threads', '1', '-f', 'image2pipe', '-vcodec', 'png', '-')
        if not image:
            self.lines = []
            return
        self._last_screen_png = image
        if self.process is not None:
            diagnostic = ROOT / '.runtime/zoom-last-screen.png'
            try:
                fd = os.open(diagnostic, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    output.write(image)
            except OSError:
                logger.warning('Could not save private Desktop diagnostic frame')
        from PIL import Image, ImageOps
        source = Image.open(io.BytesIO(image))
        # Once admitted, OCR only toolbar/status margins while a meeting window
        # remains. Main content may itself contain words like "meeting ended".
        if margins_only:
            canvas = Image.new('RGB', (1920, 1200), 'white')
            canvas.paste(source.crop((0, 0, 1920, 100)), (0, 0))
            canvas.paste(source.crop((0, 1040, 1920, 1200)), (0, 1040))
            for rect in extra_regions:
                canvas.paste(source.crop(rect), rect[:2])
            out = io.BytesIO()
            canvas.save(out, format='PNG')
            image = out.getvalue()
        tsv = await self.command('tesseract', 'stdin', 'stdout', '-l', 'eng', '--psm', '11', 'tsv', input=image, timeout=12)
        self.lines = ocr_lines(tsv.decode(errors='replace'))
        # Zoom can reuse the meeting window ID for its welcome screen. Its
        # central controls disappear from margin OCR, so probe them separately.
        # Never feed arbitrary slide text into the meeting-state classifier.
        if margins_only and time.monotonic()-self._last_home_ocr >= 5:
            self._last_home_ocr = time.monotonic()
            full = await self.command('tesseract', 'stdin', 'stdout', '-l', 'eng',
                                      '--psm', '11', 'tsv', input=self._last_screen_png, timeout=12)
            home_lines = ocr_lines(full.decode(errors='replace'))
            if is_home_screen(home_lines):
                self.lines = home_lines
                return
        async def enhanced(region,rect,scale,psm='11',button=False):
            if button:
                region=ImageOps.invert(region.convert('L').point(lambda v:255 if v>200 else 0))
                # Rounded blue button corners otherwise become black OCR
                # noise, especially for the short "Join" label.
                clean=Image.new('L',region.size,'white')
                clean.paste(region.crop((5,4,region.width-5,region.height-4)),(5,4))
                region=clean
            region=region.resize((region.width*scale,region.height*scale))
            buffer=io.BytesIO()
            region.save(buffer,format='PNG')
            result=await self.command('tesseract','stdin','stdout','-l','eng','--psm',psm,'tsv',
                                      input=buffer.getvalue(),timeout=12)
            parsed=[(label,rect[0]+x//scale,rect[1]+y//scale)
                    for label,x,y in ocr_lines(result.decode(errors='replace'))]
            self.lines.extend(parsed)
            return parsed
        if time.monotonic()-self._last_header_ocr>5:
            self._last_header_ocr=time.monotonic()
            await enhanced(source.crop((0,0,1920,100)),(0,0,1920,100),3)
        if self.audio_window_rect:
            rect=self.audio_window_rect
            region=source.crop(rect)
            await enhanced(region,rect,2)
            for box in blue_audio_buttons(region):
                absolute=(rect[0]+box[0],rect[1]+box[1],rect[0]+box[2],rect[1]+box[3])
                await enhanced(region.crop(box),absolute,3,psm='7',button=True)
        for rect in extra_regions:
            if rect != self.audio_window_rect:
                await enhanced(source.crop(rect),rect,2)
            local=' '.join(label for label,x,y in self.lines if rect[0]<=x<rect[2] and rect[1]<=y<rect[3]).lower()
            if (not self.admitted and re.search(r'always show.*preview.*joining',local)
                    and not ('participants' in local and 'leave' in local)):
                region=source.crop(rect)
                for box in blue_audio_buttons(region,preview=True):
                    absolute=(rect[0]+box[0],rect[1]+box[1],rect[0]+box[2],rect[1]+box[3])
                    labels=await enhanced(region.crop(box),absolute,3,psm='7',button=True)
                    join=next(((x,y) for label,x,y in labels if re.fullmatch(r'join[.,]?',label.strip(),re.I)),None)
                    if join:
                        self.preview_join=join
        if self.admitted:
            from native_video import media_bounds, camera_bounds
            bounds = media_bounds(source) if self.share_seen else camera_bounds(source)
            if bounds:
                old = self._last_media_bounds
                if old is None or any(abs(a-b)>max(12,b*.05) for a,b in zip(bounds[2:],old[2:])):
                    logger.info('Native source size changed: %dx%d at (%d,%d)',bounds[2],bounds[3],bounds[0],bounds[1])
                if old and any(abs(a-b)>max(12,b*.05) for a,b in zip(bounds[2:],old[2:])):
                    self._share_panel_hidden = False
                    self._last_view_attempt = float('-inf')
                self._last_media_bounds = bounds

    async def enter_passcode(self, passcode):
        """Fill only a positively identified meeting passcode prompt."""
        if (native_state(self.lines) != 'passcode_required' or not isinstance(passcode,str)
                or not passcode or len(passcode)>256 or any(c in passcode for c in '\r\n')):
            return False
        field=next(((x,y) for label,x,y in self.lines
                    if label.strip().casefold() == 'passcode'),None)
        if field is None and self._last_screen_png:
            # OCR often misses the faint placeholder. Locate the focused blue
            # input outline directly below the confirmed passcode heading.
            heading=next(((x,y) for label,x,y in self.lines
                          if re.fullmatch(r'enter (?:the )?meeting passcode',label.strip(),re.I)),None)
            if heading:
                from PIL import Image, ImageChops
                hx,hy=heading
                rect=(max(0,hx-200),max(0,hy+20),min(1920,hx+300),min(1200,hy+140))
                crop=Image.open(io.BytesIO(self._last_screen_png)).convert('RGB').crop(rect)
                r,g,b=crop.split()
                mask=ImageChops.multiply(r.point(lambda v:255 if v<120 else 0),
                                        b.point(lambda v:255 if v>160 else 0))
                mask=ImageChops.multiply(mask,g.point(lambda v:255 if 45<v<195 else 0))
                box=mask.getbbox()
                if box and 100<=box[2]-box[0]<=500 and 20<=box[3]-box[1]<=90:
                    field=(rect[0]+(box[0]+box[2])//2,rect[1]+(box[1]+box[3])//2)
        if field is None:
            return False
        x,y=field
        await self.command('xdotool','mousemove',str(x),str(y),'click','1',check=True)
        await self.command('xdotool','key','--clearmodifiers','ctrl+a',check=True)
        await self.command('xdotool','type','--clearmodifiers','--file','-',input=passcode.encode(),check=True)
        await self.command('xdotool','key','--clearmodifiers','Return',check=True)
        await self.park_pointer()
        return True

    async def park_pointer(self):
        # The bottom/right edges reveal Zoom's auto-hidden controls. The
        # pointer itself is excluded by FFmpeg; leave it on the content edge.
        await self.command('xdotool', 'mousemove', '4', '600')

    async def audio_dialog_visible(self):
        ids=(await self.command('xdotool','search','--onlyvisible','--name',
                                'Choose one of the audio conference options')).decode().split()
        self.audio_window_rect = None
        if ids:
            geometry=(await self.command('xdotool','getwindowgeometry','--shell',ids[0])).decode()
            values=dict(re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?\d+)$',geometry,re.M))
            if len(values)==4:
                x,y,w,h=(int(values[k]) for k in ('X','Y','WIDTH','HEIGHT'))
                if 0<=x<x+w<=1920 and 0<=y<y+h<=1200:
                    self.audio_window_rect=(x,y,x+w,y+h)
        return bool(ids)

    async def join_computer_audio(self, refresh=True):
        """Positive Join actions only; never open the speaker/mic test wizard."""
        visible = await self.audio_dialog_visible()
        if refresh:
            await self.read_screen()
        footer = next(((x,y) for label,x,y in self.lines
                       if label.strip().casefold() == 'join audio'), None)
        if footer:
            await self.command('xdotool', 'mousemove', str(footer[0]), str(footer[1]), 'click', '1')
            await asyncio.sleep(0.3)
            await self.read_screen()
        join = next(((x, y) for label, x, y in self.lines
                     if re.fullmatch(r'(?:join\s+)?with computer audio|join with computer audio',
                                     label.strip(), re.I)), None)
        if join:
            x, y = join
            await self.command('xdotool', 'mousemove', str(x), str(y), 'click', '1')
            await self.park_pointer()
            # Refresh before any Mute action: the footer may just have changed.
            await asyncio.sleep(0.3)
            visible = await self.audio_dialog_visible()
            await self.read_screen()
            self.audio_dialog_open = visible or any('test speaker and microphone' in label.lower()
                     or re.fullmatch(r'(?:join\s+)?with computer audio|join with computer audio',label.strip(),re.I)
                     for label, _, _ in self.lines)
            return not self.audio_dialog_open
        self.audio_dialog_open = visible or any('test speaker and microphone' in label.lower()
                     or label.strip().casefold() == 'join audio'
                     for label, _, y in self.lines)
        return not self.audio_dialog_open

    async def audio_output_ready(self):
        """Verify only Zoom playback streams owned by this X display."""
        try:
            sinks=json.loads((await self.command('pactl','-f','json','list','sinks')).decode())
            streams=json.loads((await self.command('pactl','-f','json','list','sink-inputs')).decode())
        except (ValueError,UnicodeError):
            return False
        target=next((sink['index'] for sink in sinks if sink.get('name')==self.sink),None)
        owned=[]
        for stream in streams:
            properties=stream.get('properties',{})
            display=properties.get('window.x11.display','').split('.')[0]
            if properties.get('application.process.binary')=='zoom' and display==self.display.split('.')[0]:
                owned.append(stream)
        return target is not None and bool(owned) and all(stream.get('sink')==target for stream in owned)

    async def ensure_audio_output(self):
        if await self.audio_output_ready():
            return True
        # Zoom may pin its playback stream and reject pactl move-sink-input.
        # Select our sink using Zoom's own speaker menu instead of changing
        # the server-wide default or capturing another application's output.
        if not self.meeting_window_id:
            logger.warning('Speaker selection: meeting window not resolved')
            return False
        geometry=(await self.command('xdotool','getwindowgeometry','--shell',self.meeting_window_id)).decode()
        values=dict(re.findall(r'^(X|Y|WIDTH|HEIGHT)=(-?\d+)$',geometry,re.M))
        if len(values)!=4:
            logger.warning('Speaker selection: window %s geometry unavailable',self.meeting_window_id)
            return False
        left,top,width,height=(int(values[k]) for k in ('X','Y','WIDTH','HEIGHT'))
        await self.command('xdotool','mousemove',str(left+50),str(top+height-20))
        await asyncio.sleep(.3)
        await self.read_screen()
        footer=next(((x,y) for label,x,y in self.lines
                     if label.strip().casefold() in {'audio','mute','unmute'}
                     and left<=x<left+160 and top+height-80<y<top+height),None)
        if footer is None:
            logger.warning('Speaker selection: Audio footer not visible (window=%s, size=%sx%s, OCR lines=%d)',self.meeting_window_id,width,height,len(self.lines))
            return False
        x,y=footer
        await self.command('xdotool','mousemove',str(x+28),str(y-26),'click','1')
        await asyncio.sleep(.3)
        await self.read_screen()
        # OCR commonly reads the sink's underscore as a space or drops it.
        plain=lambda text:re.sub(r'[\W_]+','',text).casefold()
        speaker=next(((px,py) for label,px,py in self.lines
                      if plain(label)==plain(self.sink) and left<=px<left+360 and top<py<y),None)
        if speaker is None:
            logger.warning('Speaker selection: %s missing from opened menu',self.sink)
            await self.command('xdotool','mousemove',str(x+28),str(y-26),'click','1')
            await self.park_pointer()
            return False
        px,py=speaker
        await self.command('xdotool','mousemove',str(px),str(py),'click','1')
        await self.park_pointer()
        for _ in range(3):
            await asyncio.sleep(.3)
            if await self.audio_output_ready():
                logger.info('Native Zoom speaker verified: %s',self.sink)
                return True
        logger.warning('Speaker selection: playback still not routed to %s',self.sink)
        return False

    async def close_auxiliary_windows(self):
        """Close only named auxiliary Zoom windows, never the meeting itself."""
        if not shutil.which('wmctrl'):
            return
        ids = (await self.command('xdotool', 'search', '--onlyvisible', '--class', 'zoom')).decode().split()
        for wid in ids[:20]:
            if wid == self.meeting_window_id:
                continue
            title = (await self.command('xdotool', 'getwindowname', wid)).decode(errors='replace').strip()
            if re.fullmatch(r'(?:Participants|Meeting Chat|In-Meeting Chat|Notes)', title, re.I):
                await self.command('wmctrl', '-i', '-c', hex(int(wid)))

    async def click_label(self, text):
        for label, x, y in self.lines:
            if label.strip().casefold() == text.casefold():
                await self.command('xdotool', 'mousemove', str(x), str(y), 'click', '1')
                await self.park_pointer()
                return True
        return False

    async def clean_shared_view(self):
        """Use the app's Hide Video Panel command once the share menu exists.

        Positive hide commands are safe to repeat; show/hide shortcuts and
        unchecked side-by-side toggles could restore the panel instead.
        """
        if not self.admitted or self._share_panel_hidden or self.stop_event.is_set():
            return
        if time.monotonic() - self._last_view_attempt < 30:
            return
        anchor = next(((x, y) for label, x, y in self.lines
                       if label.strip().casefold() == 'view options' and y < 150), None)
        if not anchor:
            return
        self._last_view_attempt = time.monotonic()
        if not await self.click_label('View Options'):
            return
        try:
            await asyncio.sleep(0.3)
            await self.read_screen()
            # Read only the opened menu, not words inside a shared slide.
            x, y = anchor
            self.lines = [(label, px, py) for label, px, py in self.lines
                          if abs(px-x) < 360 and y < py < y+650]
            if await self.click_label('Hide Video Panel'):
                self._share_panel_hidden = True
            elif any(label.strip().casefold() == 'show video panel' for label, _, _ in self.lines):
                self._share_panel_hidden = True
                await self.command('xdotool', 'key', '--clearmodifiers', 'Escape')
            else:
                # Collapse only the menu we opened. Avoid Escape here, since
                # an absent menu could cause Zoom to exit its full-screen mode.
                await self.command('xdotool', 'mousemove', str(x), str(y), 'click', '1')
        finally:
            await self.park_pointer()

    async def activate_window(self, wid):
        # --sync can wait forever for a Qt window that won't take focus.
        # Raising it is sufficient for screen capture even without keyboard focus.
        await self.command('xdotool', 'windowactivate', wid)
        await self.command('xdotool', 'windowraise', wid)

    async def ensure_fullscreen(self):
        wid = self.meeting_window_id
        if wid and wid != self._fullscreen_window_id and shutil.which('wmctrl'):
            # Set state explicitly. Alt+F is a Windows shortcut and blindly
            # toggling full screen can shrink an already-full-screen meeting.
            await self.activate_window(wid)
            await self.command('wmctrl', '-i', '-r', hex(int(wid)), '-b', 'add,fullscreen')
            self._fullscreen_window_id = wid

    async def prepare(self):
        # Snapshot may have read only the footer; refresh the central dialog.
        for _ in range(3):
            if await self.join_computer_audio():
                break
            if self.stop_event.is_set():
                return
        if self.audio_dialog_open:
            raise RuntimeError('Zoom kompyuter audiosiga ulanmagan; audio oynasi ustidan yozuv boshlanmadi.')
        # Exact labels only: never toggle Unmute / Start Video / Share Screen.
        for label in ('Mute', 'Stop Video'):
            await self.click_label(label)
        try:
            await self.ensure_fullscreen()
            await self.close_auxiliary_windows()
            await self.clean_shared_view()
        except Exception:
            logger.warning('Could not apply native view preferences; preserving the full frame')
        for attempt in range(3):
            if self.stop_event.is_set():
                return
            if await self.ensure_audio_output():
                break
            if attempt < 2:
                # Admission replaces Qt windows and audio streams asynchronously.
                # Re-resolve both instead of failing on the first partial frame.
                await asyncio.sleep(.7)
                state = await self.snapshot()
                if state == 'ended' and is_home_screen(self.lines) and not self.stop_event.is_set():
                    # Qt can briefly expose Home while replacing the meeting window.
                    await asyncio.sleep(.7)
                    self._last_home_ocr = float('-inf')
                    state = await self.snapshot()
                if state in {'ended','removed'}:
                    raise RuntimeError('Audio tayyorlanayotganda konferensiya tugadi yoki kirish rad etildi.')
                await self.ensure_fullscreen()
        else:
            raise RuntimeError('Zoom ovozi yozuv qurilmasiga yo‘naltirilmadi; ovozsiz yozuv boshlanmadi.')
        await self.park_pointer()
        # Give Zoom's own auto-hide setting time to clear the toolbar before
        # FFmpeg starts. /stop remains responsive during this short wait.
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass

    async def close(self, save_profile=True):
        graceful = self.process is not None and self.process.returncode != -signal.SIGKILL
        if self.link:
            try:
                await self.link.close()
            except Exception:
                pass
        # Never press Enter on a host's leave dialog: its default can be
        # "End Meeting for All". Terminate only the processes this session owns.
        for proc in (self.process, self.wm):
            if proc and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    await asyncio.wait_for(proc.wait(), 5)
                except (ProcessLookupError, asyncio.TimeoutError):
                    if proc.returncode is None:
                        if proc is self.process:
                            graceful = False
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await proc.wait()
        # Zoom's CEF helpers can outlive the launcher and keep recreating cache
        # files in a guest HOME. Reap only this instance's remaining group.
        if self.process:
            try:
                os.killpg(self.process.pid,signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            if graceful and save_profile and (self.account_home is None or self._account_verified):
                outcome = await self.auth_store.backup()
                self.last_backup = outcome
                logger.info('Desktop profile backup: %s (account login not verified)', outcome)
        except Exception as exc:
            self.last_backup = 'failed'
            logger.warning('Desktop profile backup failed: %s; local profile preserved',
                           str(exc) if isinstance(exc, AuthStoreError) else type(exc).__name__)
        finally:
            await self.auth_store.close()
        if self.mic_source_module:
            await self.command('pactl','unload-module',self.mic_source_module)
            self.mic_source_module = None
        if self.mic_module:
            await self.command('pactl', 'unload-module', self.mic_module)
            self.mic_module = None
        if self.log:
            self.log.close()
        if self.lock_file:
            self.lock_file.close()
        if self.guest_home:
            for _ in range(10):
                try:
                    self.guest_home.cleanup()
                    break
                except OSError:
                    await asyncio.sleep(.2)
            else:
                logger.warning('Guest profile cleanup delayed; this profile will not be reused')
            self.guest_home = None

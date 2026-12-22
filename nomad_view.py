#!/usr/bin/env python3
"""
Atlas's own page on a NOMAD handheld (atlas-nomad-view.service).

NOMAD's processor cannot run a web browser. So a hidden browser on Atlas opens
Atlas's page, this service sends NOMAD pictures of it, and NOMAD sends back
touches and typing. One browser runs per NOMAD, started when it connects and
stopped LINGER seconds after it leaves.

A NOMAD connects with a WebSocket to https://<atlas>/nomad-view. nginx has the
app check its token first and passes on only a short view session
(pairing.open_view), which the browser signs in with: as that NOMAD, never as
the primary user. The app ends the session when the NOMAD is removed.

Messages from NOMAD, as text:
  a            the last picture is on the screen: send the next
  d x y        finger down, in picture pixels     m x y  moved
  u            finger up                          c      touch cancelled
  k<text>      typed text                         K<key> Backspace or Enter
  h<pixels>    height of the picture NOMAD has room for
  s0 / s1      NOMAD shows something else / shows Atlas again
  y / n        answer to a question
To NOMAD: binary messages are JPEG pictures; text messages are
  r            the page is ready
  f0 f1 f2     no text box is selected / one is / a password box is
  q<text>      the page asks yes or no            i<text> a message to show
  x<text>      the view is over, and why          .      still here
"""
import asyncio
import base64
import grp
import json
import logging
import os
import signal
import ssl
import struct
import sys
import time

from wsproto import ConnectionType, WSConnection
from wsproto.events import (AcceptConnection, BytesMessage, CloseConnection, Ping, RejectConnection, Request,
                            TextMessage)

logger = logging.getLogger("atlas.nomad_view")

SOCKET = os.environ.get("ATLAS_VIEW_SOCKET", "/run/atlas-nomad-view/socket")
PORT = int(os.environ.get("ATLAS_VIEW_HTTPS_PORT", "443"))
BROWSER = os.environ.get("ATLAS_VIEW_BROWSER", "/opt/atlas/browser/chrome-headless-shell")
BROWSER_ARGS = os.environ.get("ATLAS_VIEW_BROWSER_ARGS", "").split()
IDENTITY = os.environ.get("ATLAS_IDENTITY_FILE", "/etc/atlas/identity/device.json")
WIDTH, HEIGHT = 480, 768                    # of a picture; both divide by 16, for NOMAD's JPEG decoder
PAGE_WIDTH = 360                            # CSS pixels: Atlas's phone layout, at a scale of 4/3
SCALE = WIDTH / PAGE_WIDTH
QUALITY = 70
HOST = "atlas.local"                        # request_guard always accepts it; it only exists inside the browser
LINGER = float(os.environ.get("ATLAS_VIEW_LINGER", "60"))
MOST = 2                                    # NOMADs at once: each browser needs a few hundred MB
BEAT = 0.5                                  # NOMAD gives up after 1.8 s of silence

# Lays the page out PAGE_WIDTH wide on a WIDTH-pixel screen, like a phone. (The
# screencast ignores device_scale_factor, so pictures would be 360 wide.) It
# also tells which kind of text box is selected.
PAGE_SCRIPT = """(() => {
  const w = %d, z = %r, want = `width=${w}, initial-scale=${z}, minimum-scale=${z}, maximum-scale=${z}`;
  Object.defineProperty(window, 'devicePixelRatio', {get: () => z});
  const still = '*,*::before,*::after{animation-duration:.01s!important;animation-iteration-count:1!important;' +
    'backdrop-filter:none!important;-webkit-backdrop-filter:none!important}';
  const fix = () => {
    if (document.head && !document.getElementById('nomad-still')) {       // endless animations send endless pictures; blur is slow without a GPU
      const s = document.createElement('style');
      s.id = 'nomad-still';
      s.textContent = still;
      document.head.append(s);
    }
    const m = document.querySelector('meta[name=viewport]');
    if (m && m.content !== want) m.content = want;
  };
  new MutationObserver(fix).observe(document, {childList: true, subtree: true});
  let last = 0;
  const tell = () => {
    const e = document.activeElement;
    const text = e && !e.readOnly && !e.disabled && (e.tagName === 'TEXTAREA' || e.isContentEditable ||
      (e.tagName === 'INPUT' && !/^(button|checkbox|radio|range|file|color|submit|reset|image|hidden)$/.test(e.type)));
    const now = !text ? 0 : e.type === 'password' ? 2 : 1;
    if (now !== last) window.__nomadField(last = now);
    if (text) setTimeout(() => e.scrollIntoView({block: 'nearest'}), 250);
  };
  addEventListener('focusin', () => setTimeout(tell), true);
  addEventListener('focusout', () => setTimeout(tell), true);
})()""" % (PAGE_WIDTH, SCALE)


def own_key():
    """The hash of this Atlas's TLS key. The identity file has it URL-safe and unpadded; Chromium wants plain base64."""
    with open(IDENTITY, encoding="utf-8") as f:
        pin = json.load(f)["tls_spki_sha256"]
    return base64.b64encode(base64.urlsafe_b64decode(pin + "=" * (-len(pin) % 4))).decode()


class Browser:
    """One Chromium with one page, for one NOMAD."""

    def __init__(self, service, client_id, token):
        self.service, self.client_id, self.token = service, client_id, token
        self.link = None                    # the connected NOMAD
        self.chrome = self.page = self.cdp = None
        self.picture = None                 # the newest one that was not sent
        self.waiting = 0.0                  # when the one NOMAD has not confirmed yet was sent
        self.shown = False
        self.casting = False
        self.field = 0
        self.question = None
        self.height = HEIGHT
        self.finger = False
        self.touches = []                   # not passed on yet
        self.touched = asyncio.Event()
        self.left_at = time.monotonic()
        self.lock = asyncio.Lock()
        self.tasks = []
        self.over = False

    async def start(self):
        self.origin = f"https://{HOST}" + ("" if PORT == 443 else f":{PORT}")
        playwright = await self.service.playwright()
        self.chrome = await playwright.chromium.launch(
            executable_path=BROWSER,
            args=[f"--host-resolver-rules=MAP {HOST}:{PORT} 127.0.0.1:{PORT}, MAP * ~NOTFOUND",   # Atlas and nothing else
                  f"--ignore-certificate-errors-spki-list={own_key()}",                    # this Atlas's own key
                  "--renderer-process-limit=1", "--disable-dev-shm-usage", *BROWSER_ARGS])
        self.chrome.on("disconnected", lambda _: self.service.spawn(self.stop("Atlas's browser stopped")))
        context = await self.chrome.new_context(
            viewport={"width": WIDTH, "height": self.height}, device_scale_factor=1, is_mobile=True, has_touch=True,
            accept_downloads=False, service_workers="block")
        await context.add_cookies([{"name": "atlas_client", "value": self.token, "url": self.origin,
                                    "httpOnly": True, "secure": True, "sameSite": "Strict"}])
        await context.expose_binding("__nomadField", lambda _source, kind: self.on_field(kind))
        await context.add_init_script(PAGE_SCRIPT)
        self.page = await context.new_page()
        context.on("page", lambda page: self.service.spawn(page.close()))                         # no second windows
        self.page.on("dialog", lambda dialog: self.service.spawn(self.on_dialog(dialog)))
        self.page.on("framenavigated", self.on_navigated)
        self.page.on("crash", lambda _: self.service.spawn(self.stop("Atlas's page stopped")))
        self.cdp = await context.new_cdp_session(self.page)
        answer = await self.page.goto(self.origin + "/", wait_until="domcontentloaded", timeout=45000)
        if not answer or not answer.ok:
            raise OSError(f"Atlas answered {answer.status if answer else 'nothing'}")
        self.tasks.append(asyncio.create_task(self.watch_session()))
        self.tasks.append(asyncio.create_task(self.look_after()))
        self.tasks.append(asyncio.create_task(self.pass_touches()))

    async def stop(self, why):
        if self.over:
            return
        self.over = True
        self.service.browsers.pop(self.client_id, None)
        logger.info("view of NOMAD %s ended: %s", self.client_id, why)
        if self.link:
            await self.link.end(why)
        for t in self.tasks:
            if t is not asyncio.current_task():
                t.cancel()
        try:
            if self.chrome:
                await self.chrome.close()
        except Exception:
            pass
        await self.service.rest()

    # ── NOMAD comes and goes ─────────────────────────────────────────────
    async def attach(self, link):
        if self.link and self.link is not link:
            await self.link.end("NOMAD connected again")
        self.link = link
        self.waiting = 0.0
        await link.text("r")
        await link.text(f"f{self.field}")
        if self.question:
            await link.text("q" + self.question.message[:300])
        await self.show(True)

    async def detach(self, link):
        if self.link is link:
            self.link = None
            await self.show(False)
            self.touch("c")

    async def show(self, on):
        """Pictures are only made while NOMAD shows them."""
        async with self.lock:
            self.shown = on
            self.waiting = 0.0
            if not on:
                self.left_at = time.monotonic()
                self.picture = None
            if self.over or on == self.casting:
                return
            self.casting = on
            if on:
                await self.page.screencast.start(on_frame=self.on_picture, quality=QUALITY,
                                                 size={"width": WIDTH, "height": HEIGHT})
            else:
                await self.page.screencast.stop()

    async def watch_session(self):
        """Holds a request open at Atlas, which answers the moment this NOMAD is removed."""
        failures = 0
        while True:
            try:
                status = await self.service.get("/api/nomad/view/wait", self.token)
            except (OSError, asyncio.TimeoutError, ValueError):
                status = 0
            if status in (401, 403, 410):
                await self.stop("This NOMAD was removed, or Atlas restarted")
                return
            failures = 0 if status == 200 else failures + 1
            if failures > 5:
                await self.stop("Atlas does not answer")
                return
            await asyncio.sleep(0 if status == 200 else 1)

    async def look_after(self):
        while True:
            await asyncio.sleep(BEAT)
            if self.link:
                await self.link.text(".")
            if self.waiting and time.monotonic() - self.waiting > 5:
                self.waiting = 0.0          # a confirmation that was never sent must not stop the pictures
                await self.pump()
            if not self.shown and time.monotonic() - self.left_at > LINGER:
                await self.stop("NOMAD left")
                return

    # ── pictures ─────────────────────────────────────────────────────────
    async def on_picture(self, frame):
        self.picture = frame["data"]        # newest wins
        await self.pump()

    async def pump(self):
        if self.link and self.shown and self.picture and not self.waiting:
            data, self.picture = self.picture, None
            self.waiting = time.monotonic()
            await self.link.picture(data)

    # ── the page ─────────────────────────────────────────────────────────
    async def on_field(self, kind):
        self.field = kind if kind in (0, 1, 2) else 0
        if self.link:
            await self.link.text(f"f{self.field}")

    async def on_dialog(self, dialog):
        if dialog.type == "alert":
            await dialog.accept()
            if self.link:
                await self.link.text("i" + dialog.message[:300])
        elif dialog.type == "confirm" and self.link and not self.question:
            self.question = dialog
            await self.link.text("q" + dialog.message[:300])
        else:
            await dialog.dismiss()

    def on_navigated(self, frame):
        if frame == self.page.main_frame and not frame.url.startswith(self.origin + "/") and frame.url != "about:blank":
            self.service.spawn(self.page.goto(self.origin + "/"))                                 # a link that leads out of Atlas

    def touch(self, kind, x=0, y=0):
        if kind == "d":
            self.finger = True
        elif not self.finger:
            return
        elif kind in "uc":
            self.finger = False
        if kind == "m" and self.touches and self.touches[-1][0] == "m":
            self.touches.pop()              # the page is behind: only where the finger is now matters
        self.touches.append((kind, x, y))
        self.touched.set()

    async def pass_touches(self):
        names = {"d": "touchStart", "m": "touchMove", "u": "touchEnd", "c": "touchCancel"}
        while True:
            await self.touched.wait()
            self.touched.clear()
            while self.touches:
                kind, x, y = self.touches.pop(0)
                points = [{"x": x / SCALE, "y": y / SCALE}] if kind in "dm" else []
                try:
                    # Playwright's own touchscreen can only tap: no drags or long presses.
                    await self.cdp.send("Input.dispatchTouchEvent", {"type": names[kind], "touchPoints": points})
                except Exception as exc:
                    logger.info("%s", str(exc).split("\n")[0][:200])

    async def heard(self, message):
        kind, rest = message[:1], message[1:]
        if kind == "a":
            self.waiting = 0.0
            await self.pump()
        elif kind in ("d", "m"):
            x, y = (int(v) for v in rest.split())
            self.touch(kind, min(max(x, 0), WIDTH - 1), min(max(y, 0), HEIGHT - 1))
        elif kind in ("u", "c"):
            self.touch(kind)
        elif kind == "k":
            await self.page.keyboard.insert_text(rest[:200])
        elif kind == "K" and rest in ("Backspace", "Enter"):
            await self.page.keyboard.press(rest)
        elif kind == "h":
            self.height = min(max(int(rest) // 16 * 16, 320), HEIGHT)
            await self.page.set_viewport_size({"width": WIDTH, "height": self.height})
        elif kind == "s":
            await self.show(rest == "1")
        elif kind in ("y", "n") and self.question:
            question, self.question = self.question, None
            await (question.accept() if kind == "y" else question.dismiss())


class Link:
    """The WebSocket to one NOMAD."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.ws = WSConnection(ConnectionType.SERVER)
        self.open = False

    async def send(self, event):
        if self.open and not self.writer.is_closing():
            self.writer.write(self.ws.send(event))
            try:
                await asyncio.wait_for(self.writer.drain(), 5)
            except (OSError, asyncio.TimeoutError):
                self.open = False
                self.writer.close()

    async def text(self, s):
        await self.send(TextMessage(data=s))

    async def picture(self, data):
        await self.send(BytesMessage(data=data))

    async def end(self, why):
        if self.open:
            await self.text("x" + why)
            await self.send(CloseConnection(code=1000))
        self.open = False
        self.writer.close()


class Service:
    def __init__(self):
        self.browsers = {}
        self.starting = asyncio.Lock()
        self._playwright = None
        self._background = set()

    def spawn(self, coroutine):
        async def quietly():
            try:
                await coroutine
            except Exception as exc:
                logger.info("%s", str(exc).split("\n")[0][:200])
        task = asyncio.ensure_future(quietly())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def playwright(self):
        if not self._playwright:
            from playwright.async_api import async_playwright
            self._playwright = await async_playwright().start()
        return self._playwright

    async def rest(self):
        """Without a NOMAD only this small process stays."""
        if not self.browsers and self._playwright and not self.starting.locked():
            old, self._playwright = self._playwright, None
            await old.stop()

    async def get(self, path, token):
        """GET from this Atlas through nginx. Returns the status."""
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE                                # only root can listen on this port here
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", PORT, ssl=ctx, server_hostname=HOST), 10)
        try:
            writer.write(f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: Bearer {token}\r\n"
                         "Connection: close\r\n\r\n".encode())
            line = await asyncio.wait_for(reader.readline(), 40)
            return int(line.split()[1]) if line.startswith(b"HTTP/") else 0
        except IndexError:
            return 0
        finally:
            writer.close()

    async def browser_for(self, client_id, token):
        async with self.starting:
            browser = self.browsers.get(client_id)
            if browser and browser.token != token:
                await browser.stop("a new session")
                browser = None
            if browser:
                return browser
            if len(self.browsers) >= MOST:
                raise RuntimeError("Too many NOMADs are showing Atlas")
            if not os.access(BROWSER, os.X_OK):
                raise RuntimeError("Atlas has no browser for NOMAD yet. Run its installer again")
            browser = self.browsers[client_id] = Browser(self, client_id, token)
            try:
                await browser.start()
            except Exception as exc:
                logger.warning("the browser did not start: %s", str(exc).split("\n")[0][:300])
                await browser.stop("Atlas could not open its page")
                raise RuntimeError("Atlas could not open its page")
            return browser

    async def connected(self, reader, writer):
        link, browser = Link(reader, writer), None
        try:
            while True:
                data = await asyncio.wait_for(reader.read(65536), 60)
                if not data:
                    return
                link.ws.receive_data(data)
                for event in link.ws.events():
                    if isinstance(event, Request):
                        headers = {k.lower(): v.decode("latin-1") for k, v in event.extra_headers}
                        client_id, token = headers.get(b"x-atlas-view-client"), headers.get(b"x-atlas-view")
                        if not client_id or not token:                                            # did not come through nginx
                            writer.write(link.ws.send(RejectConnection(status_code=403)))
                            return
                        writer.write(link.ws.send(AcceptConnection()))
                        link.open = True
                        browser = await self.begin(link, client_id, token)                        # NOMAD says nothing before "r"
                        if not browser:
                            return
                    elif isinstance(event, TextMessage) and browser:
                        try:
                            await browser.heard(event.data)
                        except (ValueError, IndexError):
                            logger.info("a message from NOMAD made no sense")
                        except Exception as exc:                                                  # the page may be going away
                            logger.info("%s", str(exc).split("\n")[0][:200])
                    elif isinstance(event, Ping):
                        writer.write(link.ws.send(event.response()))
                    elif isinstance(event, CloseConnection):
                        return
        except (OSError, asyncio.TimeoutError):
            pass
        except Exception as exc:
            logger.info("the connection ended: %s", str(exc).split("\n")[0][:200])
        finally:
            link.open = False
            if browser and not browser.over:
                try:
                    await browser.detach(link)
                except Exception:
                    pass
            writer.close()

    async def begin(self, link, client_id, token):
        beat = asyncio.create_task(self.beat(link))
        try:
            browser = await self.browser_for(client_id, token)
            await browser.attach(link)
            return browser
        except Exception as exc:
            await link.end(str(exc) if isinstance(exc, RuntimeError) else "Atlas could not open its page")
            return None
        finally:
            beat.cancel()

    async def beat(self, link):
        while True:
            await link.text(".")
            await asyncio.sleep(BEAT)

    async def run(self):
        try:
            os.unlink(SOCKET)
        except FileNotFoundError:
            pass
        old = os.umask(0o117)
        server = await asyncio.start_unix_server(self.connected, SOCKET)
        os.umask(old)
        try:
            os.chown(SOCKET, -1, grp.getgrnam("www-data").gr_gid)                                 # for nginx only
        except (KeyError, PermissionError):
            pass
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        logger.info("ready")
        await stop.wait()
        server.close()
        for browser in list(self.browsers.values()):
            await browser.stop("Atlas is restarting")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    asyncio.run(Service().run())

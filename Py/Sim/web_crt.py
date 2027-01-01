"""WebCrt: a Whirlwind scope shown in a web browser.

Same methods as wwinfra.XwinCrt, so ww_io_sim.py can use either one.
Uses only the Python standard library.

Flow control
    Draw calls go into a table with one entry per distinct item, so a redraw
    replaces the earlier entry.  The browser collects the whole table, shows it,
    and only then asks for the next one.  If the table has waited longer than
    MAX_LAG seconds to be collected, the draw call blocks until it is.  So the
    simulator pauses when the browser is slow, hidden, closed or not yet open.

Coordinates are Whirlwind's throughout: 0,0 at the center, +/-1023, y goes up.
"""
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_LAG = 0.1        # seconds the simulator may run ahead of the browser
MAX_ITEMS = 5000     # also block if this many distinct items are waiting
LONG_POLL = 5.0      # seconds to hold a browser request when nothing is drawn


class PenPoint:
    """A point as ww_io_sim.py expects it: x0,y0 when drawn, getX/getY when clicked."""
    def __init__(self, x, y):
        self.x0, self.y0 = x, y

    def getX(self):
        return self.x0

    def getY(self):
        return self.y0


class WebWindow:
    """The few GraphWin calls that wwsim.py makes directly on crt.win."""
    def __init__(self, crt):
        self.crt = crt
        self.items = []

    def checkMouse(self):
        with self.crt.cond:
            click, self.crt.click = self.crt.click, None
        return click if click else (None, 0)

    def getMouse(self):
        while True:
            pt, button = self.checkMouse()
            if pt is not None:
                return pt, button
            time.sleep(0.05)

    def checkKey(self):
        with self.crt.cond:
            key, self.crt.key = self.crt.key, ""
        return key

    def undrawAll(self):
        pass

    def close(self):
        self.crt.server.shutdown()
        self.crt.server.server_close()


class WebCrt:
    host = "127.0.0.1"
    port = 8080

    WW_MAX_COORD = 1024.0
    WIN_MAX_COORD = 2048.0                    # full width, in Whirlwind units
    WIN_MOUSE_BOX = WIN_MAX_COORD / 50.0      # same proportion as XwinCrt
    # Seven-segment strokes: same sizes as XwinCrt, before its pixel rounding
    WW_CHAR_HSTROKE = 25.6 / 2
    WW_CHAR_VSTROKE = 19.2 / 2
    WW_CHAR_SEQ = ((0, -1), (1, 0), (0, 1), (-1, 0), (0, 1), (1, 0), (0, -1))

    def __init__(self, cb):
        self.cb = cb
        self.cond = threading.Condition()
        self.pending = {}            # item -> time last drawn
        self.pending_since = 0.0     # when the oldest uncollected item arrived
        self.viewer = None           # id of the browser page that has the screen
        self.frame_no = 0
        self.last_frame = []         # kept in case the browser never received it
        self.click = None            # most recent unread (PenPoint, button)
        self.key = ""
        self.draw_calls = 0
        self.blocked_seconds = 0.0

        # used by ww_io_sim.py
        self.last_pen_point = None
        self.last_mouse = None
        self.last_button = 0

        self.server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self.server.daemon_threads = True
        self.server.crt = self
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.win = WebWindow(self)
        print("Whirlwind scope: open http://%s:%d in a browser"
              % (self.host, self.server.server_address[1]), flush=True)

    # ------------------------------------------------ calls from the simulator
    def ww_draw_point(self, ww_x, ww_y, color=(0.0, 1.0, 0.0), scope=None, light_gun=False):
        self._add(("D", ww_x, ww_y, color))
        if light_gun:
            self.last_pen_point = PenPoint(ww_x, ww_y)

    def ww_draw_line(self, ww_x0, ww_y0, ww_xd, ww_yd, scope=None):
        self._add(("L", ww_x0, ww_y0, ww_x0 + ww_xd, ww_y0 + ww_yd))

    def ww_draw_char(self, ww_x, ww_y, mask, expand, scope=None):
        self._add(("C", ww_x, ww_y, mask, expand))    # made into lines in _encode

    def ww_highlight_point(self):
        if self.last_pen_point is not None:
            self._add(("H", self.last_pen_point.x0, self.last_pen_point.y0))
            self.last_pen_point = None

    def ww_scope_reset(self):
        with self.cond:
            self.pending.clear()
        self._add(("R",))

    def ww_check_light_gun(self, cb):
        """Return (alarm, point, button).  ww_io_sim.py decides if it was a hit."""
        # Leave a click unread until there is a point to compare it with.
        if self.click is None or (self.last_pen_point is None
                                  and not self._is_red_x(*self.click)):
            return cb.NO_ALARM, None, 0
        pt, button = self.win.checkMouse()
        panel = cb.panel
        if panel and panel.hnf_program_dispatcher:
            panel.hnf_program_dispatcher.reset_inactivity_timer()
        if panel and panel.panel_mWW and not panel.panel_mWW.is_light_gun_trigger_pulled():
            return cb.NO_ALARM, None, 0
        if self._is_red_x(pt, button):
            cb.log.info("**Quit**")
            return cb.QUIT_ALARM, None, 0
        return cb.NO_ALARM, pt, button

    def ww_scope_update(self, cm, cb):
        # Fading happens in the browser, so only the Red-X needs checking here.
        # Always check it, as a program may stop reading the light gun part-way.
        click = self.click
        if click and self._is_red_x(*click):
            cb.log.info("** Quit due to Red-X Click **")
            return cb.QUIT_ALARM
        return cb.NO_ALARM

    def get_mouse_blocking(self):
        return self.win.getMouse()

    def close_display(self):
        self.win.close()

    # ---------------------------------------------------------------- internals
    def _is_red_x(self, pt, button):
        edge = self.WW_MAX_COORD - self.WIN_MOUSE_BOX
        return button == 1 and pt.getX() > edge and pt.getY() > edge

    def _add(self, item):
        now = time.monotonic()
        with self.cond:
            self.draw_calls += 1
            if self.pending and (now - self.pending_since > MAX_LAG
                                 or len(self.pending) >= MAX_ITEMS):
                now = self._wait_for_browser(now)
            if not self.pending:
                self.pending_since = now
                self.cond.notify_all()
            self.pending[item] = now

    def _wait_for_browser(self, start):
        told = False
        while self.pending:
            self.cond.wait(0.5)              # short, so Ctrl-C still works
            if not told and time.monotonic() - start > 2:
                told = True
                print("Simulator paused, waiting for the browser display", flush=True)
        now = time.monotonic()
        self.blocked_seconds += now - start
        return now

    def claim(self):
        with self.cond:
            self.viewer = secrets.token_hex(8)
            self.last_frame = []
            self.cond.notify_all()
            return {"viewer": self.viewer, "n": self.frame_no}

    def next_frame(self, viewer, got):
        """Called when a browser has shown frame `got` and wants the next one."""
        with self.cond:
            if viewer == self.viewer and got == self.frame_no - 1 and self.last_frame:
                return {"n": self.frame_no, "d": self.last_frame}    # it got lost
            self.cond.wait_for(lambda: self.pending or viewer != self.viewer, LONG_POLL)
            if viewer != self.viewer:
                return None                  # another page has taken the screen
            if not self.pending:
                return {"n": self.frame_no, "d": []}
            items, self.pending = self.pending, {}
            self.frame_no += 1
            n = self.frame_no
            self.cond.notify_all()           # release the simulator
        frame = self._encode(items)
        with self.cond:
            self.last_frame = frame
        return {"n": n, "d": frame}

    def _encode(self, items):
        """Each entry: [age in ms, kind, ...]; characters become line segments."""
        now = time.monotonic()
        out = []
        for item, drawn in items.items():
            age, kind = int((now - drawn) * 1000), item[0]
            if kind == "D":
                rgb = [min(255, int(c * 255)) for c in item[3]]
                out.append([age, "D", item[1], item[2], "rgb(%d,%d,%d)" % tuple(rgb)])
            elif kind == "L":
                out.append([age, "L", *item[1:], 2])
            elif kind == "C":
                _, x, y, mask, expand = item
                for i, (dx, dy) in enumerate(self.WW_CHAR_SEQ):
                    x1 = x + dx * self.WW_CHAR_HSTROKE * expand
                    y1 = y + dy * self.WW_CHAR_VSTROKE * expand
                    if mask & (1 << (6 - i)):
                        out.append([age, "L", round(x, 1), round(y, 1),
                                    round(x1, 1), round(y1, 1), 1.3])
                    x, y = x1, y1
            else:
                out.append([age, *item])
        return out

    def browser_event(self, e):
        with self.cond:
            if e.get("viewer") != self.viewer:
                return
            if "key" in e:
                self.key = str(e["key"])[:10]
            else:
                self.click = (PenPoint(float(e["x"]), float(e["y"])), int(e["button"]))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"            # keep the connection open
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", status=200):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return self.reply(PAGE, "text/html; charset=utf-8")
        if url.path == "/frame":
            try:
                q = parse_qs(url.query)
                viewer, got = q["viewer"][0], int(q["got"][0])
            except (KeyError, ValueError):
                return self.reply({}, status=400)
            frame = self.server.crt.next_frame(viewer, got)
            return self.reply(frame or {}, status=200 if frame else 409)
        self.reply({}, status=404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, 1000))
        # Other web sites can't send this header, so they can't click for you.
        if length > 1000 or self.headers.get("X-WebCrt") != "1":
            self.close_connection = True
            return self.reply({}, status=403)
        if self.path == "/claim":
            return self.reply(self.server.crt.claim())
        if self.path == "/event":
            try:
                self.server.crt.browser_event(json.loads(body))
            except (KeyError, ValueError, TypeError, AttributeError):
                return self.reply({}, status=400)
            return self.reply({})
        self.reply({}, status=404)

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass                             # the browser went away


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Whirlwind scope</title>
<meta name="viewport" content="width=device-width">
<style>
 body{margin:0;background:#111;color:#bbb;font:15px system-ui,sans-serif;
      display:flex;flex-wrap:wrap;gap:24px;justify-content:center;padding:16px}
 canvas{width:min(94vw,calc(100vh - 32px));aspect-ratio:1;border-radius:4px;
        cursor:crosshair;touch-action:none}
 aside{width:210px} input{width:100%} p{line-height:1.45}
</style></head><body>
<canvas id="crt"></canvas>
<aside>
 <p id="status" role="status">Connecting…</p>
 <label>Fade time: <span id="fadeText"></span> s
  <input id="fade" type="range" min="0.3" max="5" step="0.1" value="1.5"></label>
 <p>Click a point to use the light gun. Right-click is the second gun switch.
    Click the red X or press Q to stop the simulator.</p>
</aside>
<script>
const canvas = document.getElementById('crt'), g = canvas.getContext('2d');
const fade = document.getElementById('fade'), statusEl = document.getElementById('status');
const glowing = new Map();       // item -> {d, t: time drawn}
const FULL = 2048, RED_X = FULL / 50, RED_MS = 300;
let viewer = null;

const say = s => { if (statusEl.textContent !== s) statusEl.textContent = s; };
const showFade = () => document.getElementById('fadeText').textContent = (+fade.value).toFixed(1);
fade.oninput = showFade; showFade();
const post = (path, body) => fetch(path, {method: 'POST', body: JSON.stringify(body),
                                          headers: {'X-WebCrt': '1'}});

function life(v) { return v.d[1] === 'H' ? RED_MS : fade.value * 1000; }
// Full brightness when drawn, fading smoothly to black.
function glow(v, now) {
  const f = Math.min(1, Math.max(0, (now - v.t) / life(v)));
  return v.d[1] === 'H' ? 1 : Math.exp(-3 * f) * (1 - f);
}
function draw() {
  const now = performance.now(), u = devicePixelRatio;
  const px = Math.round(canvas.clientWidth * u);
  if (canvas.width !== px) canvas.width = canvas.height = px;
  const s = px / FULL, X = x => (x + FULL / 2) * s, Y = y => (FULL / 2 - y) * s;
  const dot = (d, r, c) => { g.fillStyle = c; g.beginPath();
                             g.arc(X(d[2]), Y(d[3]), r * u, 0, 7); g.fill(); };
  g.globalAlpha = 1; g.globalCompositeOperation = 'source-over';
  g.fillStyle = '#070b09'; g.fillRect(0, 0, px, px);
  g.strokeStyle = '#d33'; g.lineWidth = 2 * u; g.beginPath();
  const b = RED_X * s;
  g.moveTo(px - b, 0); g.lineTo(px, b); g.moveTo(px, 0); g.lineTo(px - b, b); g.stroke();
  g.globalCompositeOperation = 'lighter'; g.lineCap = 'round';
  const hits = [];
  for (const [k, v] of glowing) {
    if (now - v.t > life(v)) { glowing.delete(k); continue; }
    const d = v.d, a = glow(v, now);
    if (d[1] === 'H') { hits.push(d); continue; }
    if (d[1] === 'D') {
      const big = d[4] === 'rgb(0,255,0)' ? 1 : 1.6;     // second scope: larger
      g.globalAlpha = a * .25; dot(d, 5 * big, d[4]);
      g.globalAlpha = a;       dot(d, 2.2 * big, d[4]);
    } else {
      g.strokeStyle = 'rgb(0,255,0)';
      g.beginPath(); g.moveTo(X(d[2]), Y(d[3])); g.lineTo(X(d[4]), Y(d[5]));
      g.globalAlpha = a * .2; g.lineWidth = d[6] * 3.5 * u; g.stroke();
      g.globalAlpha = a;      g.lineWidth = d[6] * u;       g.stroke();
    }
  }
  g.globalCompositeOperation = 'source-over'; g.globalAlpha = 1;
  for (const d of hits) dot(d, 6, '#ff2a2a');
}
(function loop() { draw(); requestAnimationFrame(loop); })();

const nextRepaint = () => new Promise(r => requestAnimationFrame(r));
async function run() {
  while (true) {
    try {
      const c = await (await post('/claim', {})).json();
      viewer = c.viewer;
      let got = c.n;
      say('Connected');
      while (true) {
        const r = await fetch(`/frame?viewer=${viewer}&got=${got}`);
        if (r.status === 409) {
          viewer = null;
          return say('This scope was opened in another window. Reload to bring it back here.');
        }
        if (!r.ok) throw new Error(r.status);
        const f = await r.json(), now = performance.now();
        for (const d of f.d) {
          if (d[1] === 'R') glowing.clear();
          else glowing.set(d.slice(1).join(), {d, t: now - d[0]});
        }
        got = f.n;
        await nextRepaint();     // ask for more only once this is on screen
      }
    } catch (e) {
      viewer = null;
      say('Waiting for the simulator…');
      await new Promise(r => setTimeout(r, 1000));
    }
  }
}
run();

canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('pointerdown', e => {
  if (!viewer) return;
  const r = canvas.getBoundingClientRect(), k = FULL / r.width;
  post('/event', {viewer, button: e.button === 2 ? 3 : 1,
                  x: (e.clientX - r.left) * k - FULL / 2,
                  y: FULL / 2 - (e.clientY - r.top) * k}).catch(() => {});
});
addEventListener('keydown', e => {
  if (!viewer || e.target === fade || e.ctrlKey || e.metaKey || e.altKey) return;
  const key = e.key.startsWith('Arrow') ? e.key.slice(5) : e.key;
  if (key.length > 1 && !e.key.startsWith('Arrow')) return;
  if (key.length > 1) e.preventDefault();
  post('/event', {viewer, key}).catch(() => {});
});
</script></body></html>
"""

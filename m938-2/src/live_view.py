#!/usr/bin/env python3
"""AF Live View — watch and control the browser without VNC/X11 (project m938-2).

VNC streams the whole X11 desktop: heavy, needs Xvfb + x11vnc + websockify, and it
shows the OS, not the browser. This server instead bridges Chrome DevTools Protocol
straight to a web page:

  * frames come from ``Page.startScreencast`` (only dirty pixels, JPEG, ~15 fps)
  * input goes to ``Input.dispatchMouseEvent`` / ``Input.dispatchKeyEvent`` — trusted
    events, the same kind Do.ink's Svelte modals require for commit buttons
  * no Xvfb, no x11vnc, no websockify, no /tmp/.X99-lock, nothing to un-break after a
    restart

It needs only the ``websocket`` package (plus stdlib) and a Chromium started with
``--remote-debugging-port=9222``. AF's own agent keeps using CDP directly, so both AF
and K can drive the same browser session at the same time.

Run:  python3 live_view.py [--port 12000]
Open: https://work-1-<host>/            (port 12000 is the public port for this sandbox)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
import urllib.request

import websocket  # websocket-client

CDP_HTTP = "http://127.0.0.1:9222"
FRAME_INTERVAL_MS = 60  # ask Chromium for a frame at most ~16/s


# ----------------------------------------------------------------------------- CDP

def page_ws_url() -> str:
    with urllib.request.urlopen(CDP_HTTP + "/json", timeout=10) as r:
        for t in json.loads(r.read().decode()):
            if t.get("type") == "page":
                return t["webSocketDebuggerUrl"]
    raise RuntimeError("no page target on :9222")


class Browser:
    """One CDP connection shared by the screencast pump and input dispatch.

    A single reader thread owns ``ws.recv``: it delivers command replies to the
    waiting caller (matched by id) and pushes events to ``_sink``. Without this,
    ``send`` and the pump would steal each other's frames off the socket.
    """

    def __init__(self):
        self._id = 0
        self._waiters: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._sink = lambda payload: None
        self.latest: dict | None = None
        self.last_frame_at = 0.0
        self._size = (1280, 800)
        self.ws = websocket.create_connection(page_ws_url(), timeout=30,
                                              max_size=32 * 1024 * 1024)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        while True:
            try:
                msg = json.loads(self.ws.recv())
            except Exception:
                return
            mid = msg.get("id")
            if mid is not None:
                with self._lock:
                    slot = self._waiters.pop(mid, None)
                if slot is not None:
                    slot["msg"] = msg
                    slot["ev"].set()
                continue
            method = msg.get("method")
            if method == "Page.screencastFrame":
                p = msg["params"]
                meta = p.get("metadata") or {}
                # Chromium only pushes frames when pixels change, so a client that
                # connects while the page is static would see nothing. Cache the last
                # frame and replay it to every new client.
                self.last_frame_at = time.time()
                self.latest = {"type": "frame", "data": p["data"],
                               "w": meta.get("deviceWidth"), "h": meta.get("deviceHeight")}
                self._sink(self.latest)
                self._raw({"method": "Page.screencastFrameAck",
                           "params": {"sessionId": p["sessionId"]}})
            elif method == "Page.screencastVisibilityChanged":
                self._sink({"type": "visible",
                            "value": msg["params"].get("visible")})

    def _raw(self, payload: dict) -> None:
        with self._lock:
            self._id += 1
            payload["id"] = self._id
            self.ws.send(json.dumps(payload))

    def send(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        slot = {"ev": threading.Event(), "msg": None}
        with self._lock:
            self._id += 1
            mid = self._id
            self._waiters[mid] = slot
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        if not slot["ev"].wait(timeout):
            raise RuntimeError(f"{method}: timeout")
        msg = slot["msg"]
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    def keepalive(self, every: float = 2.0) -> None:
        """Ensure a watching client sees current pixels even while the page is idle.

        Chromium's screencast only pushes frames when something changes, which is
        exactly what we want for bandwidth — but a client that joined mid-stream or
        missed a frame would stare at a stale picture. So: if no frame arrived for
        ``every`` seconds, grab one.
        """
        while True:
            time.sleep(every)
            if time.time() - self.last_frame_at < every:
                continue
            try:
                r = self.send("Page.captureScreenshot",
                              {"format": "jpeg", "quality": 60, "fromSurface": True})
            except Exception:
                return
            if r.get("data"):
                self.last_frame_at = time.time()
                self.latest = {"type": "frame", "data": r["data"], "w": None, "h": None}
                self._sink(self.latest)

    def start(self, sink) -> None:
        self._sink = sink
        r = self.send("Page.getLayoutMetrics")
        css = r.get("cssLayoutViewport") or r.get("layoutViewport") or {}
        self._size = (int(css.get("clientWidth", 1280)), int(css.get("clientHeight", 800)))
        self.send("Page.enable")
        self.send("Page.startScreencast",
                  {"format": "jpeg", "quality": 60, "maxWidth": 1600,
                   "maxHeight": 1000, "everyNthFrame": 1})

    # ---- input -----------------------------------------------------------------
    def move(self, x: float, y: float) -> None:
        self.send("Input.dispatchMouseEvent",
                  {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0})

    def click(self, x: float, y: float, button: str = "left", count: int = 1) -> None:
        for ev in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent",
                      {"type": ev, "x": x, "y": y, "button": button,
                       "buttons": 1 if ev == "mousePressed" else 0, "clickCount": count})

    def wheel(self, x: float, y: float, dy: float) -> None:
        self.send("Input.dispatchMouseEvent",
                  {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy})

    def key(self, text: str, key: str = "", code: str = "", vk: int = 0) -> None:
        base = {"key": key or text, "code": code, "windowsVirtualKeyCode": vk}
        if text and len(text) == 1 and ord(text) < 128:
            self.send("Input.insertText", {"text": text})
            return
        self.send("Input.dispatchKeyEvent", {"type": "keyDown", **base, "text": text})
        self.send("Input.dispatchKeyEvent", {"type": "keyUp", **base})

    def paste(self, text: str) -> None:
        self.send("Input.insertText", {"text": text})

    def goto(self, url: str) -> None:
        self.send("Page.navigate", {"url": url})


# ------------------------------------------------------- minimal WebSocket server

def _recv_exact(conn, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def ws_accept(conn):
    """Do the HTTP upgrade handshake; return the socket ready for frames."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    headers = {}
    for line in data.decode("latin-1").split("\r\n")[1:]:
        if ": " in line:
            k, v = line.split(": ", 1)
            headers[k.lower()] = v.strip()
    key = headers.get("sec-websocket-key", "")
    accept = base64.b64encode(hashlib.sha1(
        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                  "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
    return conn


def ws_send(conn, payload: str) -> None:
    data = payload.encode()
    n = len(data)
    head = bytearray([0x81])
    if n < 126:
        head.append(n)
    elif n < 65536:
        head += struct.pack("!BH", 126, n)
    else:
        head += struct.pack("!BQ", 127, n)
    conn.sendall(bytes(head) + data)


def ws_recv(conn) -> str | None:
    b1, b2 = _recv_exact(conn, 2)
    opcode = b1 & 0x0F
    masked = b2 & 0x80
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", _recv_exact(conn, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _recv_exact(conn, 8))[0]
    if opcode == 0x8:
        return None
    if opcode == 0x9:  # ping -> echo a pong with the same payload
        mask = _recv_exact(conn, 4) if masked else b"\0\0\0\0"
        raw = _recv_exact(conn, n) if n else b""
        payload = bytes(c ^ mask[i % 4] for i, c in enumerate(raw))
        head = bytearray([0x8A, len(payload)])
        conn.sendall(bytes(head) + payload)
        return ""
    mask = _recv_exact(conn, 4) if masked else b"\0\0\0\0"
    raw = _recv_exact(conn, n) if n else b""
    return bytes(c ^ mask[i % 4] for i, c in enumerate(raw)).decode("utf-8", "replace")


# ------------------------------------------------------------------------- client

def handle_client(conn, browser: Browser) -> None:
    try:
        ws_accept(conn)
    except Exception:
        conn.close()
        return
    conn.settimeout(None)
    q: list = []
    lock = threading.Lock()
    w = {"w": browser._size[0], "h": browser._size[1]}

    def sink(msg):
        with lock:
            if len(q) < 12:  # drop frames instead of buffering stale ones
                q.append(msg)

    browser._sink = sink
    ws_send(conn, json.dumps({"type": "ready", "w": w["w"], "h": w["h"]}))
    if browser.latest:  # repaint immediately, do not wait for the next pixel change
        cached = dict(browser.latest, w=w["w"], h=w["h"])
        ws_send(conn, json.dumps(cached))

    def reader():
        while True:
            try:
                raw = ws_recv(conn)
            except Exception:
                break
            if raw is None:
                break
            if not raw:
                continue
            try:
                m = json.loads(raw)
            except Exception:
                continue
            kind = m.get("t")
            try:
                if kind == "move":
                    browser.move(m["x"], m["y"])
                elif kind == "click":
                    browser.click(m["x"], m["y"], m.get("b", "left"))
                elif kind == "wheel":
                    browser.wheel(m["x"], m["y"], m["dy"])
                elif kind == "key":
                    browser.key(m.get("text", ""), m.get("key", ""), m.get("code", ""),
                                m.get("vk", 0))
                elif kind == "paste":
                    browser.paste(m.get("text", ""))
                elif kind == "goto":
                    browser.goto(m["url"])
                elif kind == "resize":
                    w["w"], w["h"] = m.get("w", w["w"]), m.get("h", w["h"])
            except Exception:
                pass
        with lock:
            q.append({"type": "close"})

    threading.Thread(target=reader, daemon=True).start()
    last = time.time()
    while True:
        with lock:
            batch = q[:]
            q.clear()
        if not batch:
            if time.time() - last > 10:
                break  # client gone silent for 10s
            time.sleep(0.01)
            continue
        last = time.time()
        for msg in batch:
            if msg["type"] == "frame":
                msg["w"], msg["h"] = w["w"], w["h"]
            try:
                ws_send(conn, json.dumps(msg))
            except Exception:
                conn.close()
                return
        if any(m["type"] == "close" for m in batch):
            break
    try:
        conn.close()
    except Exception:
        pass


PAGE = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>AF Live View</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0b0f14;color:#e6edf3;font:14px/1.5 system-ui,sans-serif;
  display:flex;flex-direction:column;height:100dvh}
header{display:flex;gap:8px;align-items:center;padding:8px 10px;border-bottom:1px solid #1e2732;
  background:#111823;flex:0 0 auto;flex-wrap:wrap}
h1{font-size:13px;margin:0;font-weight:600;letter-spacing:.3px;color:#8b98a5}
input{flex:1;min-width:140px;background:#0b1117;border:1px solid #253242;color:#e6edf3;
  border-radius:6px;padding:6px 9px;font-size:13px}
button{background:#1d2735;border:1px solid #2b3a4d;color:#c9d6e2;border-radius:6px;
  padding:6px 11px;font-size:13px;cursor:pointer}
button:hover{background:#26344a}
button.on{background:#164e33;border-color:#2c7a52;color:#7be3a4}
#wrap{flex:1;overflow:auto;display:flex;justify-content:center;align-items:flex-start;
  background:#070a0e;padding:8px}
#screen{position:relative;line-height:0;box-shadow:0 6px 28px #0008;max-width:100%}
#screen img{width:100%;height:auto;display:block;image-rendering:auto}
#coat{position:absolute;inset:0;cursor:crosshair;touch-action:none}
#hint{position:absolute;right:8px;bottom:8px;background:#000a;border-radius:6px;padding:3px 8px;
  font-size:11px;color:#9fb0c0;pointer-events:none}
.status{font-size:11px;padding:2px 8px;border-radius:9px;background:#3a1717;color:#f87171}
.status.ok{background:#16351f;color:#4ade80}
#keys{position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0}
</style>
<header>
  <h1>AF LIVE VIEW</h1>
  <input id="url" placeholder="URL แล้วกด Enter" spellcheck=false>
  <button id="go">ไป</button>
  <button id="ctrlmode" title="สลับ: ดูอย่างเดียว / ควบคุม">ควบคุม</button>
  <span id="st" class="status">กำลังเชื่อม…</span>
</header>
<div id="wrap"><div id="screen">
  <img id="img" alt="browser live view">
  <div id="coat"></div><div id="hint">คลิกบนภาพเพื่อควบคุม</div>
</div></div>
<input id="keys" autocomplete=off>
<script>
const img=document.getElementById('img'), coat=document.getElementById('coat'),
      st=document.getElementById('st'), keys=document.getElementById('keys'),
      url=document.getElementById('url'), btn=document.getElementById('ctrlmode');
let ws, ctrl=false, W=1280, H=800, busy=false;
function setSt(t,ok){ st.textContent=t; st.className='status'+(ok?' ok':''); }
function connect(){
  const proto = location.protocol==='https:'?'wss':'ws';
  ws = new WebSocket(proto+'://'+location.host+'/ws');
  ws.binaryType='arraybuffer';
  ws.onopen = ()=> setSt('เชื่อมแล้ว', true);
  ws.onclose = ()=>{ setSt('ขาดการเชื่อมต่อ — ลองใหม่', false); setTimeout(connect, 1500); };
  ws.onmessage = ev=>{
    const m = JSON.parse(ev.data);
    if(m.type==='frame'){
      img.src = 'data:image/jpeg;base64,'+m.data;
      if(m.w) W=m.w; if(m.h) H=m.h;
      setSt('สด · '+W+'×'+H, true);
    } else if(m.type==='ready'){ W=m.w; H=m.h; setSt('พร้อม', true); }
  };
}
function send(o){ if(ws && ws.readyState===1) ws.send(JSON.stringify(o)); }
function pos(e){
  const r = img.getBoundingClientRect();
  return {x: (e.clientX-r.left)*W/r.width, y: (e.clientY-r.top)*H/r.height};
}
coat.addEventListener('mousemove', e=>{ if(ctrl) send({t:'move',...pos(e)}); });
coat.addEventListener('mousedown', e=>{ if(ctrl){ e.preventDefault(); send({t:'click',...pos(e),b:'left'}); } });
coat.addEventListener('wheel', e=>{ if(ctrl){ e.preventDefault(); send({t:'wheel',...pos(e),dy:e.deltaY}); } }, {passive:false});
coat.addEventListener('touchstart', e=>{ if(ctrl){ e.preventDefault(); const t=e.touches[0]; t.clientX; send({t:'click',x:(t.clientX-img.getBoundingClientRect().left)*W/img.getBoundingClientRect().width,y:(t.clientY-img.getBoundingClientRect().top)*H/img.getBoundingClientRect().height,b:'left'}); } }, {passive:false});
btn.onclick = ()=>{ ctrl=!ctrl; btn.textContent = ctrl?'ควบคุมอยู่':'ควบคุม'; btn.classList.toggle('on',ctrl);
  keys.focus(); if(ctrl) keys.focus(); };
document.getElementById('go').onclick = ()=>{ if(url.value.trim()) send({t:'goto',url:url.value.trim()}); };
url.onkeydown = e=>{ if(e.key==='Enter') document.getElementById('go').click(); };
// keyboard: capture on the hidden field so the browser page gets real key events
keys.addEventListener('keydown', e=>{
  if(!ctrl) return;
  const k=e.key;
  if(k==='Backspace'||k==='Enter'||k==='Tab'||k==='ArrowUp'||k==='ArrowDown'||k==='ArrowLeft'||k==='ArrowRight'||k==='Escape'){
    e.preventDefault();
    const vk={Backspace:8,Enter:13,Tab:9,ArrowUp:38,ArrowDown:40,ArrowLeft:37,ArrowRight:39,Escape:27}[k];
    send({t:'key',key:k,code:k,vk});
  } else if(k.length===1){ e.preventDefault(); send({t:'key',text:k,key:k}); }
});
document.addEventListener('click', e=>{ if(ctrl) keys.focus(); });
connect();
</script>
"""


def serve(port: int) -> None:
    browser = Browser()
    browser.start(lambda m: None)
    threading.Thread(target=browser.keepalive, daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(16)
    print(f"AF Live View on :{port}  (CDP {CDP_HTTP})", flush=True)
    while True:
        conn, addr = srv.accept()
        peek = conn.recv(4096, socket.MSG_PEEK)
        if peek.startswith(b"GET /ws"):
            threading.Thread(target=handle_client, args=(conn, browser), daemon=True).start()
        else:
            body = PAGE.encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                         b"Content-Length: " + str(len(body)).encode() +
                         b"\r\nConnection: close\r\n\r\n" + body)
            conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("LIVE_VIEW_PORT", 12000)))
    serve(ap.parse_args().port)

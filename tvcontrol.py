# tvcontrol.py
"""Pure-Python LAN TV remote server.

Serves a touch-friendly control page and a small JSON API:

    GET /                          -> control page
    GET /api/devices               -> {"devices": [{"name", "type"}]}
    GET /api/cmd?device=&action=   -> {"ok": bool, "result": str}

Supported device types: roku (ECP), webos (LG SSAP), tizen (Samsung),
androidtv (raw ADB with RSA auth), cec (ESP32 HDMI-CEC bridge).

Only third-party dependency: websockets (LG/Samsung); everything else
is standard library.
"""

import asyncio
import base64
import hashlib
import json
import math
import os
import secrets
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "0.1"

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_DEVICES = []
_DEVICES_PATH = None
_DEVICES_LOCK = threading.Lock()

_ADB_KEY = None
_ADB_KEY_LOCK = threading.Lock()


class TVError(Exception):
    """Raised for any user-facing failure of a device command."""


# ---------------------------------------------------------------------------
# devices.json


def load_devices(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, dict):
        data = data.get("devices", [])
    devices = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        if "name" not in entry or "host" not in entry:
            continue
        entry.setdefault("type", "roku")
        devices.append(entry)
    return devices


def _save_devices():
    if not _DEVICES_PATH:
        return
    tmp_path = _DEVICES_PATH + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump({"devices": _DEVICES}, handle, indent=2)
        os.replace(tmp_path, _DEVICES_PATH)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _save_device_field(device, field, value):
    with _DEVICES_LOCK:
        if device.get(field) == value:
            return
        device[field] = value
        _save_devices()


def _writable_dir():
    if _DEVICES_PATH:
        return os.path.dirname(os.path.abspath(_DEVICES_PATH))
    return _BASE_DIR


# ---------------------------------------------------------------------------
# shared helpers


def _insecure_ssl_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _wake_on_lan(device):
    mac = (device.get("mac") or "").replace(":", "").replace("-", "")
    if not mac or len(mac) != 12:
        raise TVError("device has no usable mac address for wake-on-lan")
    packet = b"\xff" * 6 + bytes.fromhex(mac) * 16
    last_error = None
    for target in ("255.255.255.255", device["host"]):
        for port in (9, 7):
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(2)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(packet, (target, port))
                sock.close()
                last_error = None
            except OSError as exc:
                last_error = exc
    if last_error is not None:
        raise TVError("wake-on-lan failed: %s" % last_error)


def _http_get(url, timeout=6):
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace").strip()


def _http_post(url, timeout=6):
    request = urllib.request.Request(url, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()


# ---------------------------------------------------------------------------
# Roku (ECP over HTTP, port 8060)

ROKU_KEYS = {
    "home": "Home",
    "exit": "Home",
    "back": "Back",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "select": "Select",
    "play": "Play",
    "pause": "Pause",
    "volume_up": "VolumeUp",
    "volume_down": "VolumeDown",
    "mute": "VolumeMute",
    "on": "PowerOn",
    "off": "PowerOff",
}


def roku_cmd(device, action):
    key = ROKU_KEYS.get(action)
    if key is None:
        raise TVError("action %r is not supported on Roku" % action)
    host = device["host"]
    port = int(device.get("port", 8060))
    url = "http://%s:%d/keypress/%s" % (host, port, key)
    try:
        if action == "on" and device.get("mac"):
            try:
                _wake_on_lan(device)
            except TVError:
                pass
        _http_post(url)
    except urllib.error.HTTPError as exc:
        raise TVError("roku: HTTP %d" % exc.code)
    except urllib.error.URLError as exc:
        raise TVError("roku: %s" % exc.reason)
    except OSError as exc:
        raise TVError("roku: %s" % exc)
    return key


# ---------------------------------------------------------------------------
# LG webOS (SSAP over WebSocket, port 3000)

WEBOS_SIGNATURE = (
    "eyJhbGdvcml0aG0iOiJSU0EtU0hBMjU2Iiwia2V5SWQiOiJ0ZXN0LXNpZ25pbm"
    "ctY2VydCIsInNpZ25hdHVyZVZlcnNpb24iOjF9.hrVRgjCwXVvE2OOSpDZ58hR"
    "+59aFNwYDyjQgKk3auukd7pcegmE2CzPCa0bJ0ZsRAcKkCTJrWo5iDzNhMBWRy"
    "aMOv5zWSrthlf7G128qvIlpMT0YNY+n/FaOHE73uLrS/g7swl3/qH/BGFG2Hu4"
    "RlL48eb3lLKqTt2xKHdCs6Cd4RMfJPYnzgvI4BNrFUKsjkcu+WD4OO2A27Pq1n"
    "50cMchmcaXadJhGrOqH5YmHdOCj5NSHzJYrsW0HPlpuAx/ECMeIZYDh6RMqaFM"
    "2DXzdKX9NmmyqzJ3o/0lkk/N97gfVRLW5hA29yeAwaCViZNCP8iC9aO0q9fQoj"
    "oa7NQnAtw=="
)

WEBOS_REGISTRATION_PAYLOAD = {
    "forcePairing": False,
    "pairingType": "PROMPT",
    "manifest": {
        "manifestVersion": 1,
        "appVersion": "1.1",
        "permissions": [
            "LAUNCH", "LAUNCH_WEBAPP", "APP_TO_APP", "CLOSE", "TEST_OPEN",
            "TEST_PROTECTED", "CONTROL_AUDIO", "CONTROL_DISPLAY",
            "CONTROL_INPUT_JOYSTICK", "CONTROL_INPUT_MEDIA_RECORDING",
            "CONTROL_INPUT_MEDIA_PLAYBACK", "CONTROL_INPUT_TV",
            "CONTROL_POWER", "CONTROL_TV_SCREEN", "READ_APP_STATUS",
            "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST",
            "READ_NETWORK_STATE", "READ_RUNNING_APPS", "READ_TV_CHANNEL_LIST",
            "WRITE_NOTIFICATION_TOAST", "READ_POWER_STATE", "READ_COUNTRY_INFO",
            "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD",
            "READ_INSTALLED_APPS", "READ_SETTINGS",
        ],
        "signatures": [{"signature": WEBOS_SIGNATURE, "signatureVersion": 1}],
        "signed": {
            "appId": "com.lge.test",
            "created": "20140509",
            "localizedAppNames": {"": "LG Remote App", "ko-KR": "리모컨 앱"},
            "localizedVendorNames": {"": "LG Electronics"},
            "permissions": [
                "TEST_SECURE", "CONTROL_INPUT_TEXT", "CONTROL_MOUSE_AND_KEYBOARD",
                "READ_INSTALLED_APPS", "READ_LGE_SDX", "READ_NOTIFICATIONS",
                "SEARCH", "WRITE_SETTINGS", "WRITE_NOTIFICATION_ALERT",
                "CONTROL_POWER", "READ_CURRENT_CHANNEL", "READ_RUNNING_APPS",
                "READ_UPDATE_INFO", "UPDATE_FROM_REMOTE_APP",
                "READ_LGE_TV_INPUT_EVENTS", "READ_TV_CURRENT_TIME",
            ],
            "serial": "2f930e2d2cfe083771f68e4fe7bb07",
            "vendorId": "com.lge",
        },
    },
}

WEBOS_BUTTONS = {
    "home": "HOME",
    "back": "BACK",
    "up": "UP",
    "down": "DOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "select": "ENTER",
    "exit": "EXIT",
    "ch_up": "CHANNELUP",
    "ch_down": "CHANNELDOWN",
}

_WEBOS_ID = 0


def _webos_next_id():
    global _WEBOS_ID
    _WEBOS_ID += 1
    return "req_%d" % _WEBOS_ID


async def _webos_request(ws, uri, payload=None, wait=True):
    message = {"type": "request", "id": _webos_next_id(), "uri": uri}
    if payload:
        message["payload"] = payload
    await ws.send(json.dumps(message))
    if not wait:
        return None
    while True:
        response = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
        if response.get("id") != message["id"]:
            continue
        if response.get("type") == "error":
            raise TVError("webOS: %s" % (response.get("error") or "request failed"))
        return response.get("payload")


async def _webos_button(ws, name):
    result = await _webos_request(
        ws, "ssap://com.webos.service.networkinput/getPointerInputSocket"
    )
    path = (result or {}).get("socketPath")
    if not path:
        raise TVError("webOS: TV did not provide an input socket")
    import websockets

    ssl_context = _insecure_ssl_context() if path.startswith("wss") else None
    async with websockets.connect(
        path, ssl=ssl_context, open_timeout=8, close_timeout=2
    ) as input_socket:
        await input_socket.send("type:button\nname:%s\n\n" % name)
        await asyncio.sleep(0.2)


async def _webos_session(device, action):
    import websockets

    host = device["host"]
    port = int(device.get("port", 3000))
    stored_key = device.get("client_key")
    insecure = _insecure_ssl_context()

    ws = None
    last_error = None
    for scheme, ssl_context in (("ws", None), ("wss", insecure)):
        try:
            ws = await websockets.connect(
                "%s://%s:%d" % (scheme, host, port),
                ssl=ssl_context,
                open_timeout=8,
                close_timeout=2,
            )
            break
        except Exception as exc:
            last_error = exc
    if ws is None:
        raise TVError("webOS: cannot connect (%s)" % last_error)

    try:
        payload = json.loads(json.dumps(WEBOS_REGISTRATION_PAYLOAD))
        if stored_key:
            payload["client-key"] = stored_key
        await ws.send(json.dumps({
            "type": "register",
            "id": "register_0",
            "payload": payload,
        }))
        client_key = None
        deadline = 12 if stored_key else 40
        while True:
            message = json.loads(
                await asyncio.wait_for(ws.recv(), timeout=deadline)
            )
            mtype = message.get("type")
            if mtype == "registered":
                client_key = (message.get("payload") or {}).get("client-key")
                break
            if mtype == "error":
                raise TVError(
                    "webOS: %s" % (message.get("error") or "registration failed")
                )
        if client_key and client_key != stored_key:
            _save_device_field(device, "client_key", client_key)

        if action == "off":
            await _webos_request(ws, "ssap://system/turnOff", wait=False)
        elif action == "on":
            if device.get("mac"):
                _wake_on_lan(device)
            else:
                await _webos_request(ws, "ssap://system/turnOn")
        elif action == "volume_up":
            await _webos_request(ws, "ssap://audio/volumeUp")
        elif action == "volume_down":
            await _webos_request(ws, "ssap://audio/volumeDown")
        elif action == "mute":
            await _webos_request(ws, "ssap://audio/setMute", {"muted": True})
        elif action == "play":
            await _webos_request(ws, "ssap://media.controls/play")
        elif action == "pause":
            await _webos_request(ws, "ssap://media.controls/pause")
        elif action in WEBOS_BUTTONS:
            await _webos_button(ws, WEBOS_BUTTONS[action])
        else:
            raise TVError("action %r is not supported on webOS" % action)
    finally:
        try:
            await ws.close()
        except Exception:
            pass


def webos_cmd(device, action):
    try:
        return asyncio.run(_webos_session(device, action))
    except TVError:
        raise
    except asyncio.TimeoutError:
        raise TVError(
            "webOS: timed out (pairing prompt must be accepted on the TV)"
        )
    except Exception as exc:
        raise TVError("webOS: %s" % exc)


# ---------------------------------------------------------------------------
# Samsung Tizen (WebSocket remote channel, port 8002)

TIZEN_KEYS = {
    "off": "KEY_POWER",
    "home": "KEY_HOME",
    "back": "KEY_RETURN",
    "exit": "KEY_EXIT",
    "up": "KEY_UP",
    "down": "KEY_DOWN",
    "left": "KEY_LEFT",
    "right": "KEY_RIGHT",
    "select": "KEY_ENTER",
    "volume_up": "KEY_VOLUP",
    "volume_down": "KEY_VOLDOWN",
    "mute": "KEY_MUTE",
    "play": "KEY_PLAY",
    "pause": "KEY_PAUSE",
    "ch_up": "KEY_CH_UP",
    "ch_down": "KEY_CH_DOWN",
}


async def _tizen_session(device, action):
    import websockets

    if action == "on":
        _wake_on_lan(device)
        return
    key = TIZEN_KEYS.get(action)
    if key is None:
        raise TVError("action %r is not supported on Samsung Tizen" % action)

    host = device["host"]
    port = int(device.get("port", 8002))
    name = base64.b64encode(
        device.get("name", "TVRemote").encode("utf-8")
    ).decode("ascii")
    token = device.get("token", "")
    path = (
        "wss://%s:%d/api/v2/channels/samsung.remote.control"
        "?name=%s" % (host, port, name)
    )
    if token:
        path += "&token=%s" % token

    async with websockets.connect(
        path, ssl=_insecure_ssl_context(), open_timeout=8, close_timeout=2
    ) as ws:
        await ws.send(json.dumps({
            "method": "ms.remote.control",
            "params": {
                "Cmd": "Click",
                "DataOfCmd": key,
                "Option": {"type": "press"},
                "TypeOfRemote": "SendRemoteKey",
            },
        }))
        while True:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=6))
            if message.get("event") == "ms.channel.connect":
                new_token = (message.get("data") or {}).get("token")
                if new_token and new_token != token:
                    _save_device_field(device, "token", new_token)
                break


def tizen_cmd(device, action):
    try:
        return asyncio.run(_tizen_session(device, action))
    except TVError:
        raise
    except asyncio.TimeoutError:
        raise TVError("tizen: TV did not answer (wrong token or TV asleep)")
    except Exception as exc:
        raise TVError("tizen: %s" % exc)


# ---------------------------------------------------------------------------
# Android TV (raw ADB protocol over TCP 5555, RSA auth)

ADB_CNXN = 0x4E584E43
ADB_AUTH = 0x45545541
ADB_OPEN = 0x4E45504F
ADB_OKAY = 0x59414B4F
ADB_WRTE = 0x45545257
ADB_CLSE = 0x45534C43
ADB_VERSION = 0x01000001
ADB_MAXDATA = 4096
ADB_SHA256_PREFIX = bytes.fromhex(
    "3031300d060960864801650304020105000420"
)

ANDROIDTV_KEYCODES = {
    "on": 224,
    "off": 223,
    "volume_up": 24,
    "volume_down": 25,
    "mute": 164,
    "home": 3,
    "back": 4,
    "exit": 4,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "select": 23,
    "play": 126,
    "pause": 127,
    "ch_up": 166,
    "ch_down": 167,
}


def _is_probable_prime(n, rounds=24):
    if n < 2:
        return False
    for small in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % small == 0:
            return n == small
    d = n - 1
    r = 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(bits):
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(candidate):
            return candidate


class AdbKey:
    def __init__(self, path):
        self.path = path
        self.n = None
        self.d = None
        self._load_or_create()

    def _load_or_create(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.n = int(data["n"], 16)
            self.d = int(data["d"], 16)
            if self.n.bit_length() != 2048:
                raise ValueError("bad key size")
            return
        except (OSError, ValueError, KeyError):
            pass
        while True:
            p = _gen_prime(1024)
            q = _gen_prime(1024)
            if p == q:
                continue
            n = p * q
            if n.bit_length() != 2048:
                continue
            lam = (p - 1) * (q - 1) // math.gcd(p - 1, q - 1)
            if math.gcd(65537, lam) != 1:
                continue
            self.n = n
            self.d = pow(65537, -1, lam)
            break
        try:
            with open(self.path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"n": format(self.n, "x"), "d": format(self.d, "x")}, handle
                )
        except OSError:
            pass

    def sign(self, token):
        digest = hashlib.sha256(token).digest()
        tail = ADB_SHA256_PREFIX + digest
        padded = b"\x00\x01" + b"\xff" * (256 - len(tail) - 3) + b"\x00" + tail
        message = int.from_bytes(padded, "big")
        return pow(message, self.d, self.n).to_bytes(256, "big")

    def public_key(self):
        n0inv = (-pow(self.n, -1, 1 << 32)) & 0xFFFFFFFF
        rr = pow(2, 4096, self.n)
        payload = struct.pack("<II", 64, n0inv)
        payload += self.n.to_bytes(256, "little")
        payload += rr.to_bytes(256, "little")
        payload += struct.pack("<I", 65537)
        encoded = base64.b64encode(payload)
        return encoded + b" tvremote@localhost\x00"


def _adb_key():
    global _ADB_KEY
    with _ADB_KEY_LOCK:
        if _ADB_KEY is None:
            path = os.path.join(_writable_dir(), "adb_key.json")
            _ADB_KEY = AdbKey(path)
        return _ADB_KEY


def _recv_exact(sock, size):
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise TVError("adb: connection closed")
        chunks.extend(chunk)
    return bytes(chunks)


def _adb_send(sock, cmd, arg0, arg1, data=b""):
    header = struct.pack(
        "<IIIIII",
        cmd, arg0, arg1, len(data),
        zlib.crc32(data) & 0xFFFFFFFF,
        cmd ^ 0xFFFFFFFF,
    )
    sock.sendall(header + data)


def _adb_recv(sock):
    header = _recv_exact(sock, 24)
    cmd, arg0, arg1, length, checksum, magic = struct.unpack("<IIIIII", header)
    if magic != (cmd ^ 0xFFFFFFFF):
        raise TVError("adb: corrupt packet header")
    data = _recv_exact(sock, length) if length else b""
    if checksum != (zlib.crc32(data) & 0xFFFFFFFF):
        raise TVError("adb: corrupt packet payload")
    return cmd, arg0, arg1, data


def _adb_handshake(sock, deadline):
    key = _adb_key()
    sent_public = False
    _adb_send(sock, ADB_CNXN, ADB_VERSION, ADB_MAXDATA,
              b"host::features=shell_v2\x00")
    while True:
        if time.time() > deadline:
            raise TVError(
                "adb: not authorized in time; accept the USB/network "
                "debugging prompt on the TV"
            )
        cmd, arg0, arg1, data = _adb_recv(sock)
        if cmd == ADB_CNXN:
            return
        if cmd != ADB_AUTH:
            raise TVError("adb: unexpected packet during handshake")
        if arg0 == 1 and not sent_public:
            sock_send = data
            _adb_send(sock, ADB_AUTH, 2, 0, key.sign(sock_send))
            sent_public = True
        elif arg0 == 1:
            _adb_send(sock, ADB_AUTH, 3, 0, key.public_key())
            sent_public = False


def _adb_run(sock, command, deadline):
    local_id = 1
    remote_id = None
    _adb_send(sock, ADB_OPEN, local_id, 0, command.encode("utf-8") + b"\x00")
    output = bytearray()
    while time.time() < deadline:
        cmd, arg0, arg1, data = _adb_recv(sock)
        if cmd == ADB_OKAY and arg1 == local_id:
            remote_id = arg0
        elif cmd == ADB_WRTE:
            output.extend(data)
            if remote_id is not None:
                _adb_send(sock, ADB_OKAY, local_id, remote_id)
        elif cmd == ADB_CLSE:
            break
    return output.decode("utf-8", "replace").strip()


def androidtv_cmd(device, action):
    keycode = ANDROIDTV_KEYCODES.get(action)
    if keycode is None:
        raise TVError("action %r is not supported on Android TV" % action)
    if action == "on" and device.get("mac"):
        try:
            _wake_on_lan(device)
        except TVError:
            pass
    host = device["host"]
    port = int(device.get("port", 5555))
    deadline = time.time() + 15
    try:
        sock = socket.create_connection((host, port), timeout=6)
    except OSError as exc:
        raise TVError("androidtv: cannot connect: %s" % exc)
    sock.settimeout(5)
    try:
        _adb_handshake(sock, deadline)
        return _adb_run(sock, "input keyevent %d" % keycode, deadline) or "ok"
    except socket.timeout:
        raise TVError("androidtv: device timed out")
    except TVError:
        raise
    except OSError as exc:
        raise TVError("androidtv: %s" % exc)
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# ESP32 HDMI-CEC bridge (plain HTTP)


def cec_cmd(device, action):
    host = device["host"]
    port = int(device.get("port", 80))
    url = "http://%s:%d/%s" % (host, port, urllib.parse.quote(action))
    try:
        return _http_get(url) or "ok"
    except urllib.error.HTTPError as exc:
        raise TVError("cec: HTTP %d" % exc.code)
    except urllib.error.URLError as exc:
        raise TVError("cec: %s" % exc.reason)
    except OSError as exc:
        raise TVError("cec: %s" % exc)


DEVICE_HANDLERS = {
    "roku": roku_cmd,
    "webos": webos_cmd,
    "tizen": tizen_cmd,
    "androidtv": androidtv_cmd,
    "cec": cec_cmd,
}


def run_action(device, action):
    device_type = str(device.get("type", "")).lower()
    handler = DEVICE_HANDLERS.get(device_type)
    if handler is None:
        raise TVError("unknown device type %r" % device.get("type"))
    return handler(device, action)


# ---------------------------------------------------------------------------
# control page

PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1,
      maximum-scale=1, user-scalable=no">
<title>TV Remote</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body { margin: 0; background: #101418; color: #e8ecef;
         font-family: system-ui, sans-serif; padding: 12px 12px 90px; }
  h1 { font-size: 1.05rem; margin: 8px 4px; }
  .tabs { display: flex; gap: 8px; overflow-x: auto; padding: 4px; }
  .tab { flex: 0 0 auto; padding: 10px 16px; border-radius: 20px;
         background: #1c2430; color: #9fb0bf; border: none; font-size: 1rem; }
  .tab.active { background: #2f81f7; color: #fff; }
  .grid { display: grid; grid-template-columns: repeat(3, 1fr);
          gap: 10px; margin-top: 14px; }
  button.key { padding: 16px 6px; font-size: 1rem; border: none;
               border-radius: 12px; background: #1c2430; color: #e8ecef; }
  button.key:active { background: #31405a; }
  button.key.wide { grid-column: span 3; }
  button.key.power { background: #3a1c24; }
  #toast { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%);
           background: #263242; color: #fff; padding: 10px 18px;
           border-radius: 10px; opacity: 0; transition: opacity .25s;
           pointer-events: none; max-width: 90vw; text-align: center; }
  #toast.show { opacity: 1; }
</style>
</head>
<body>
<h1>TV Remote</h1>
<div class="tabs" id="tabs"></div>
<div class="grid" id="keys"></div>
<div id="toast"></div>
<script>
const KEYS = [
  ['on', 'Power On', 'power'], ['off', 'Power Off', 'power'],
  ['mute', 'Mute'], ['volume_up', 'Vol +'], ['volume_down', 'Vol −'],
  ['up', '▲'], ['select', 'OK'], ['down', '▼'],
  ['left', '◀'], ['home', 'Home'], ['right', '▶'],
  ['back', 'Back'], ['play', 'Play'], ['pause', 'Pause'],
  ['ch_up', 'Ch +'], ['exit', 'Exit'], ['ch_down', 'Ch −']
];
let device = null;
const tabs = document.getElementById('tabs');
const keys = document.getElementById('keys');
const toastEl = document.getElementById('toast');
let toastTimer = null;
function toast(text) {
  toastEl.textContent = text;
  toastEl.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove('show'), 2200);
}
function send(action) {
  if (!device) return;
  const url = '/api/cmd?device=' + encodeURIComponent(device) +
              '&action=' + encodeURIComponent(action);
  fetch(url).then(r => r.json()).then(j => {
    toast(j.ok ? device + ': ' + action + ' ✓' : (j.result || 'error'));
  }).catch(() => toast('network error'));
}
function render(devices) {
  tabs.innerHTML = '';
  keys.innerHTML = '';
  if (!devices.length) {
    keys.innerHTML = '<button class="key wide">No devices in devices.json</button>';
    return;
  }
  devices.forEach((dev, index) => {
    const tab = document.createElement('button');
    tab.className = 'tab' + (index === 0 ? ' active' : '');
    tab.textContent = dev.name;
    tab.onclick = () => {
      device = dev.name;
      document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
      tab.classList.add('active');
    };
    tabs.appendChild(tab);
  });
  device = devices[0].name;
  KEYS.forEach(([action, label, cls]) => {
    const btn = document.createElement('button');
    btn.className = 'key' + (cls ? ' ' + cls : '');
    btn.textContent = label;
    btn.onclick = () => send(action);
    keys.appendChild(btn);
  });
}
fetch('/api/devices').then(r => r.json()).then(j => render(j.devices || []))
  .catch(() => render([]));
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP server


class TVRequestHandler(BaseHTTPRequestHandler):
    server_version = "TVRemote/" + __version__

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            body = PAGE_TEMPLATE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/devices":
            with _DEVICES_LOCK:
                devices = [
                    {"name": d["name"], "type": d["type"]} for d in _DEVICES
                ]
            self._send_json({"devices": devices})
            return
        if parsed.path == "/api/cmd":
            self._handle_cmd(parsed)
            return
        self._send_json({"ok": False, "result": "not found"}, 404)

    def _handle_cmd(self, parsed):
        query = urllib.parse.parse_qs(parsed.query)
        name = (query.get("device") or [""])[0]
        action = (query.get("action") or [""])[0]
        if not name or not action:
            self._send_json(
                {"ok": False, "result": "device and action are required"}, 400
            )
            return
        with _DEVICES_LOCK:
            device = next((d for d in _DEVICES if d.get("name") == name), None)
        if device is None:
            self._send_json(
                {"ok": False, "result": "unknown device %r" % name}, 404
            )
            return
        try:
            result = run_action(device, action)
        except TVError as exc:
            self._send_json({"ok": False, "result": str(exc)}, 502)
            return
        except Exception as exc:
            self._send_json(
                {"ok": False, "result": "%s: %s" % (type(exc).__name__, exc)},
                500,
            )
            return
        self._send_json({"ok": True, "result": str(result) or "ok"})


class TVServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host="0.0.0.0", port=8080, devices_path=None):
    global _DEVICES, _DEVICES_PATH
    if devices_path is None:
        devices_path = os.path.join(_BASE_DIR, "devices.json")
    try:
        devices = load_devices(devices_path)
    except (OSError, ValueError):
        devices = []
    _DEVICES = devices
    _DEVICES_PATH = devices_path if os.path.isfile(devices_path) else None
    return TVServer((host, port), TVRequestHandler)


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="LAN TV remote server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--devices", default=None,
                        help="path to devices.json")
    args = parser.parse_args(argv)
    server = make_server(args.host, args.port, args.devices)
    print("TV remote server on http://%s:%d" % (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()

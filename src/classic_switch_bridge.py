#!/usr/bin/env python3
# classic_switch_bridge.py
#
# Userspace bridge that connects a PowerA wireless Switch controller
# (Bluetooth name "Lic Pro Controller") over raw L2CAP HID and re-emits its
# inputs as a virtual uinput gamepad ("Switch-Classic-Bridge"), so apps that
# can't talk to the controller directly (Dolphin, Steam, emulators) can use it.
#
# Original author: carlip (Linux Mint forums, thread "[SOLVED] Lic Pro Controller").
# Packaged for Arch Linux + systemd in this repository; see README.md and CREDITS.
#
# Usage:
#   PAD_MAC=AA:BB:CC:DD:EE:FF sudo -E python3 classic_switch_bridge.py [--spy|--wizard]
# Optional: BRIDGE_CONF=/path/to/config.json   (default ~/.config/classic_switch_bridge.json)

import os
import sys
import json
import time
import math
import socket
import struct
import select
import traceback
import statistics
from typing import Dict, Any, List, Tuple

from evdev import UInput, ecodes as e, AbsInfo

# ===== CLI / ENV =====
PAD_MAC   = os.environ.get("PAD_MAC") or (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else None)
SPY_MODE  = ("--spy" in sys.argv)
WIZ_MODE  = ("--wizard" in sys.argv)
CONF_PATH = os.environ.get("BRIDGE_CONF", os.path.expanduser("~/.config/classic_switch_bridge.json"))
DEBUG     = os.environ.get("BRIDGE_DEBUG","0") == "1"

if not PAD_MAC:
    print("Usage:\n  PAD_MAC=AA:BB:CC:DD:EE:FF sudo -E python3 classic_switch_bridge.py [--wizard|--spy]\n"
          "Optional: BRIDGE_CONF=/path/to/map.json", file=sys.stderr)
    sys.exit(2)

# ===== Bluetooth L2CAP =====
AF_BLUETOOTH   = getattr(socket, "AF_BLUETOOTH", 31)
BTPROTO_L2CAP  = getattr(socket, "BTPROTO_L2CAP", 6)
SOCK_SEQPACKET = getattr(socket, "SOCK_SEQPACKET", 5)
SOL_BLUETOOTH  = getattr(socket, "SOL_BLUETOOTH", 274)
BT_SECURITY    = getattr(socket, "BT_SECURITY", 4)
BT_SECURITY_LOW, BT_SECURITY_MEDIUM, BT_SECURITY_HIGH = 1, 2, 3

PSM_CTRL = 0x11
PSM_INTR = 0x13

def set_security(sock, level=BT_SECURITY_MEDIUM):
    try:
        sock.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("I", level))
    except Exception:
        pass

def l2cap_connect(addr, psm, nonblock=True):
    s = socket.socket(AF_BLUETOOTH, SOCK_SEQPACKET, BTPROTO_L2CAP)
    set_security(s, BT_SECURITY_MEDIUM)
    s.connect((addr, psm))
    if nonblock:
        s.setblocking(False)
    return s

def kick_controller(s_ctrl):
    """Send a few harmless HIDP control messages to wake some pads."""
    try:
        s_ctrl.send(b'\x70\x01')  # Set_Protocol: Report
        time.sleep(0.02)
    except Exception:
        pass
    try:
        s_ctrl.send(b'\x0A\x00')  # Set_Idle: 0
        time.sleep(0.02)
    except Exception:
        pass
    try:
        s_ctrl.send(b'\x72\x00')  # Set_Report(Output) empty
        time.sleep(0.02)
    except Exception:
        pass

# ===== Packet parsing =====
def parse_interrupt(pkt: bytes) -> bytes:
    """Strip HID Input header and common 1-byte report-id for stable indexing."""
    if not pkt:
        return pkt
    if pkt[0] == 0xA1:          # HID Input prefix
        pkt = pkt[1:]
    # common single-byte report-ids seen on pads
    if pkt and pkt[0] in (0x01, 0x30):
        pkt = pkt[1:]
    if DEBUG:
        print(f"INT({len(pkt)}): {pkt.hex()}")
    return pkt

# ===== Scaling / deadzone / smoothing =====
AX_MAX = 32767

def scale(v, lo, mid, hi, invert=False):
    """Scale raw axis value to signed 16-bit using learned min/center/max."""
    if v is None:
        return 0
    if v >= mid:
        rng = (hi - mid) or 1
        out = int((v - mid) * 32767 / rng)
    else:
        rng = (mid - lo) or 1
        out = -int((mid - v) * 32768 / rng)
    return -out if invert else out

def apply_radial_deadzone(x, y, inner=0.12, outer=0.98):
    """
    Radial deadzone.
    inner: fraction of full range where output is 0
    outer: where output reaches full-scale after rescale
    """
    r = math.hypot(x, y)
    if r <= AX_MAX * inner or r < 1e-6:
        return 0, 0
    if r >= AX_MAX * outer:
        k = AX_MAX / r
        return int(x * k), int(y * k)
    num = (r/AX_MAX - inner)
    den = max(1e-6, (outer - inner))
    scale_k = (num / den) * (AX_MAX / r)
    return int(x * scale_k), int(y * scale_k)

_filter_state = {"lx": None, "ly": None, "rx": None, "ry": None}
def lp(key, val, alpha=0.35):
    """Simple EMA low-pass filter per axis."""
    prev = _filter_state.get(key)
    if prev is None:
        _filter_state[key] = val
        return val
    out = int(alpha * val + (1.0 - alpha) * prev)
    _filter_state[key] = out
    return out

# ===== Auto-cal / recenter (optional) =====
_CAL_ENABLED = True
_CAL_FRAMES_DEFAULT = 80        # ~1s worth on many pads
_CAL_ACC = {"lx": [], "ly": [], "rx": [], "ry": []}
_CAL_OFF = {"lx": 0,  "ly": 0,  "rx": 0,  "ry": 0}
_CAL_DONE = False

_RECENTER_HELD_FRAMES = 30
_recenter_counter = 0

def _median(lst):
    s = sorted(lst)
    return s[len(s)//2] if s else 0

def _accumulate_cal(lx, ly, rx, ry, need_more):
    global _CAL_DONE, _CAL_OFF
    if not need_more:
        return 0
    _CAL_ACC["lx"].append(lx); _CAL_ACC["ly"].append(ly)
    _CAL_ACC["rx"].append(rx); _CAL_ACC["ry"].append(ry)
    total = min(len(_CAL_ACC["lx"]), len(_CAL_ACC["ly"]), len(_CAL_ACC["rx"]), len(_CAL_ACC["ry"]))
    return total

def _finalize_cal():
    global _CAL_DONE, _CAL_OFF, _CAL_ACC
    _CAL_OFF["lx"] = -_median(_CAL_ACC["lx"])
    _CAL_OFF["ly"] = -_median(_CAL_ACC["ly"])
    _CAL_OFF["rx"] = -_median(_CAL_ACC["rx"])
    _CAL_OFF["ry"] = -_median(_CAL_ACC["ry"])
    _CAL_DONE = True
    _CAL_ACC = {"lx": [], "ly": [], "rx": [], "ry": []}

def _button_pressed(payload, conf, evname):
    try:
        bidx, bit = conf["buttons"][evname]
        return 1 if (payload[bidx] & (1<<bit)) else 0
    except Exception:
        return 0

def _check_recenter_combo(payload, conf, combo, hold_frames):
    global _recenter_counter
    pressed = all(_button_pressed(payload, conf, name) for name in combo)
    if pressed:
        _recenter_counter += 1
    else:
        _recenter_counter = 0
    return _recenter_counter >= hold_frames

def _reset_cal_runtime():
    global _CAL_DONE, _CAL_ACC, _CAL_OFF, _recenter_counter
    _CAL_DONE = False
    _CAL_ACC = {"lx": [], "ly": [], "rx": [], "ry": []}
    _CAL_OFF = {"lx": 0, "ly": 0, "rx": 0, "ry": 0}
    _recenter_counter = 0

# ===== Virtual device caps =====
CAPS = {
    e.EV_KEY: [
        e.BTN_SOUTH, e.BTN_EAST, e.BTN_NORTH, e.BTN_WEST,
        e.BTN_TL, e.BTN_TR, e.BTN_TL2, e.BTN_TR2,
        e.BTN_SELECT, e.BTN_START, e.BTN_THUMBL, e.BTN_THUMBR,
        e.BTN_MODE, e.BTN_DPAD_UP, e.BTN_DPAD_RIGHT, e.BTN_DPAD_DOWN, e.BTN_DPAD_LEFT
    ],
    e.EV_ABS: {
        e.ABS_X:  AbsInfo(0, -32768, 32767, 4, 2000, 0),
        e.ABS_Y:  AbsInfo(0, -32768, 32767, 4, 2000, 0),
        e.ABS_RX: AbsInfo(0, -32768, 32767, 4, 2000, 0),
        e.ABS_RY: AbsInfo(0, -32768, 32767, 4, 2000, 0),
    }
}

# ===== Axis reader =====
def read_axis_raw(a: Dict[str, Any], payload: bytes) -> int:
    """
    Accepts either:
      {"byte": 3}                           # 8-bit axis
      {"bytes": [3,4], "le": true}          # 16-bit axis (little-endian by default)
      + optional {"bits": 12, "shift": 0}   # e.g., 12-bit packed in 16
    """
    if "bytes" in a:
        bs = a["bytes"]
        le = a.get("le", True)
        val = 0
        if le:
            for i, b in enumerate(bs):
                val |= (payload[b] << (8*i))
        else:
            for b in bs:
                val = (val << 8) | payload[b]
        if "shift" in a:
            val >>= int(a["shift"])
        if "bits" in a:
            mask = (1 << int(a["bits"])) - 1
            val &= mask
        return val
    else:
        return payload[a["byte"]]

# ===== Config handling =====
TEMPLATE_CONF = {
  "buttons": {
    "BTN_SOUTH": [0,0], "BTN_EAST":  [0,1], "BTN_NORTH":[0,2], "BTN_WEST":[0,3],
    "BTN_TL":    [0,4], "BTN_TR":    [0,5], "BTN_TL2": [0,6], "BTN_TR2":[0,7],
    "BTN_SELECT":[1,0], "BTN_START": [1,1], "BTN_THUMBL":[1,2], "BTN_THUMBR":[1,3],
    "BTN_MODE":  [1,4]
  },
  "hat": { "byte": 2, "neutral": 15 },
  "axes": {
    # Reasonable defaults for many pads; use --wizard to learn exact mapping.
    "lx": { "bytes": [4,5],  "le": True, "min": 0, "center": 32768, "max": 65535, "invert": False },
    "ly": { "bytes": [6,7],  "le": True, "min": 0, "center": 32768, "max": 65535, "invert": True  },
    "rx": { "bytes": [8,9],  "le": True, "min": 0, "center": 32768, "max": 65535, "invert": False },
    "ry": { "bytes": [10,11],"le": True, "min": 0, "center": 32768, "max": 65535, "invert": True  }
  },
  "deadzone": { "left_inner": 0.12, "left_outer": 0.98, "right_inner": 0.12, "right_outer": 0.98 },
  "filter":   { "alpha": 0.35 },
  "autocal":  { "enabled": False, "frames": 80 },
  "recenter": { "combo": ["BTN_THUMBL","BTN_THUMBR","BTN_START"], "hold_frames": 30 }
}

def ensure_conf(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(TEMPLATE_CONF, f, indent=2)
        print(f"[bridge] Wrote template config to {path}. Use --wizard to customize.", file=sys.stderr)
    with open(path, "r") as f:
        return json.load(f)

# ===== Emit one packet =====
def emit_packet(payload: bytes, ui: UInput, conf: Dict[str,Any]):
    # Buttons
    inv = set(conf.get("buttons_invert", []))
    for name, pair in conf.get("buttons", {}).items():
        try:
            bidx, bit = int(pair[0]), int(pair[1])
            val = 1 if (payload[bidx] & (1<<bit)) else 0
            if name in inv:
                val ^= 1
            ui.write(e.EV_KEY, getattr(e, name), val)
        except Exception:
            pass

    # D-pad
    if "hat" in conf:
        try:
            hatb = conf["hat"]["byte"]; hat = payload[hatb] & 0x0F
            up=rt=dn=lf=0
            if   hat==0:  up=1
            elif hat==1:  up=rt=1
            elif hat==2:  rt=1
            elif hat==3:  rt=dn=1
            elif hat==4:  dn=1
            elif hat==5:  dn=lf=1
            elif hat==6:  lf=1
            elif hat==7:  up=lf=1
            ui.write(e.EV_KEY, e.BTN_DPAD_UP, up)
            ui.write(e.EV_KEY, e.BTN_DPAD_RIGHT, rt)
            ui.write(e.EV_KEY, e.BTN_DPAD_DOWN, dn)
            ui.write(e.EV_KEY, e.BTN_DPAD_LEFT, lf)
        except Exception:
            pass
    elif "dpad_bits" in conf:
        db = conf["dpad_bits"]
        def bitv(p): return 1 if (payload[p[0]] & (1<<p[1])) else 0
        ui.write(e.EV_KEY, e.BTN_DPAD_UP,    bitv(db["up"]))
        ui.write(e.EV_KEY, e.BTN_DPAD_RIGHT, bitv(db["right"]))
        ui.write(e.EV_KEY, e.BTN_DPAD_DOWN,  bitv(db["down"]))
        ui.write(e.EV_KEY, e.BTN_DPAD_LEFT,  bitv(db["left"]))

    # Axes (raw → scaled → (auto-cal offsets) → deadzone → smoothing)
    axc = conf["axes"]
    def sval(ax_name):
        a = axc[ax_name]
        raw = read_axis_raw(a, payload)
        return scale(raw, a["min"], a["center"], a["max"], a.get("invert", False))

    lx = sval("lx"); ly = sval("ly")
    rx = sval("rx"); ry = sval("ry")

    # Auto-calibration on startup (optional)
    auto = conf.get("autocal", {})
    enabled = auto.get("enabled", _CAL_ENABLED)
    needed_frames = int(auto.get("frames", _CAL_FRAMES_DEFAULT))
    if enabled and not _CAL_DONE:
        total = _accumulate_cal(lx, ly, rx, ry, need_more=True)
        if total and total >= needed_frames:
            _finalize_cal()

    # Manual recenter combo (optional)
    rc = conf.get("recenter", {})
    combo = rc.get("combo", ["BTN_THUMBL", "BTN_THUMBR", "BTN_START"])
    hold_frames = int(rc.get("hold_frames", _RECENTER_HELD_FRAMES))
    if _check_recenter_combo(payload, conf, combo, hold_frames):
        _reset_cal_runtime()

    # Apply learned offsets so current center becomes 0
    lx += _CAL_OFF["lx"]; ly += _CAL_OFF["ly"]
    rx += _CAL_OFF["rx"]; ry += _CAL_OFF["ry"]

    # Deadzone
    dz = conf.get("deadzone", {})
    l_inner = float(dz.get("left_inner", 0.12));  l_outer = float(dz.get("left_outer", 0.98))
    r_inner = float(dz.get("right_inner", 0.12)); r_outer = float(dz.get("right_outer", 0.98))
    lx, ly = apply_radial_deadzone(lx, ly, inner=l_inner, outer=l_outer)
    rx, ry = apply_radial_deadzone(rx, ry, inner=r_inner, outer=r_outer)

    # Smoothing
    filt = conf.get("filter", {})
    alpha = float(filt.get("alpha", 0.35))
    lx = lp("lx", lx, alpha); ly = lp("ly", ly, alpha)
    rx = lp("rx", rx, alpha); ry = lp("ry", ry, alpha)

    # Emit
    ui.write(e.EV_ABS, e.ABS_X,  lx)
    ui.write(e.EV_ABS, e.ABS_Y,  ly)
    ui.write(e.EV_ABS, e.ABS_RX, rx)
    ui.write(e.EV_ABS, e.ABS_RY, ry)
    ui.syn()

# ===== Bridge runner =====
def run_bridge(mac: str, conf_path: str):
    print(f"[bridge] connecting to {mac} …")
    # Control channel (optional but stabilizes many pads)
    s_ctrl = None
    try:
        s_ctrl = l2cap_connect(mac, PSM_CTRL, nonblock=False)
        kick_controller(s_ctrl)
        s_ctrl.setblocking(False)
        print("[bridge] control up")
    except Exception as e:
        print(f"[bridge] control open failed ({e}); continuing")

    # Interrupt channel (required)
    s_intr = l2cap_connect(mac, PSM_INTR, nonblock=True)
    print("[bridge] interrupt up")

    conf = ensure_conf(conf_path)
    ui = UInput(CAPS, name="Switch-Classic-Bridge", bustype=0x03)
    print(f"[bridge] virtual device ready (using {conf_path})")

    try:
        while True:
            r, _, _ = select.select([s_intr], [], [], 1.0)
            if s_intr in r:
                try:
                    data = s_intr.recv(128)
                except BlockingIOError:
                    data = b""
                if not data:
                    continue
                payload = parse_interrupt(data)
                emit_packet(payload, ui, conf)
    except KeyboardInterrupt:
        pass
    except Exception:
        traceback.print_exc()
    finally:
        try: ui.close()
        except: pass
        try: s_intr.close()
        except: pass
        try:
            if s_ctrl: s_ctrl.close()
        except: pass

# ===== Wizard helpers =====
def get_samples(s_intr, seconds=1.2) -> List[bytes]:
    end = time.time() + seconds
    out: List[bytes] = []
    while time.time() < end:
        r, _, _ = select.select([s_intr], [], [], 0.3)
        if s_intr in r:
            try: data = s_intr.recv(128)
            except BlockingIOError: data = b""
            if data:
                out.append(parse_interrupt(data))
    return out

def baseline_payload(s_intr) -> bytes:
    samp = get_samples(s_intr, 1.0)
    if not samp: raise RuntimeError("no input packets received; is the controller connected?")
    L = max(len(p) for p in samp)
    padded = [p + bytes(L-len(p)) for p in samp]
    return bytes([int(statistics.median([p[i] for p in padded])) for i in range(L)])

def diff_bits(a: bytes, b: bytes) -> List[Tuple[int,int]]:
    diffs=[]
    L=min(len(a),len(b))
    for i in range(L):
        x=a[i]^b[i]
        if x:
            for bit in range(8):
                if x & (1<<bit): diffs.append((i,bit))
    return diffs

def pick_button_bit(s_intr, base: bytes, prompt: str) -> Tuple[int,int]:
    print(f"   Hold {prompt} for ~1s, then release.")
    before = get_samples(s_intr, 0.5)
    hold   = get_samples(s_intr, 1.2)
    after  = get_samples(s_intr, 0.5)
    if not hold: raise RuntimeError("didn't capture frames while holding")

    scores = {}
    for frame in hold:
        for (i,bit) in diff_bits(base, frame):
            scores[(i,bit)] = scores.get((i,bit),0)+1
    for frame in before+after:
        for k in set(diff_bits(base, frame)):
            scores[k] = max(0, scores.get(k,0)-1)

    if not scores: raise RuntimeError("no dominant bit detected; try again")
    (i,bit),_ = max(scores.items(), key=lambda kv: kv[1])
    print(f"     → byte {i}, bit {bit}")
    return i,bit

def pick_hat_or_dpad(s_intr, base: bytes):
    print("\n[D-pad] Press and HOLD: Up, then Right, then Down, then Left when prompted.")
    vals = {}
    for name in ("Up","Right","Down","Left"):
        input(f"   Press Enter, then hold {name} now…")
        frames = get_samples(s_intr, 1.0)
        if not frames: raise RuntimeError("no frames while holding dpad")
        vals[name]=frames[-1]

    L = min(len(base), *(len(v) for v in vals.values()))
    for b in range(L):
        hats = { vals[k][b] & 0x0F for k in vals }
        neutral = base[b] & 0x0F
        if len(hats)==4 and neutral not in hats:
            print(f"     → HAT at byte {b} (neutral {neutral})")
            return {"hat": {"byte": b, "neutral": int(neutral)}}

    print("     → No hat nibble found; using 4 discrete bits")
    bits = {}
    for name in ("Up","Right","Down","Left"):
        diffs = diff_bits(base, vals[name])
        if not diffs: raise RuntimeError("could not find bit for "+name)
        cnt={}
        for i,bit in diffs: cnt[(i,bit)] = cnt.get((i,bit),0)+1
        (i,bit),_=max(cnt.items(), key=lambda kv: kv[1])
        bits[name.lower()] = [i,bit]
        print(f"       {name}: byte {i}, bit {bit}")
    return {"dpad_bits": bits}

def pick_axis_byte(s_intr, base: bytes, prompt: str) -> Tuple[int,int,int,bool,List[int]]:
    print(f"   Move {prompt} fully both ways, then let it rest.")
    frames = get_samples(s_intr, 2.5)
    if not frames: raise RuntimeError("no frames while moving axis")

    L = min(len(base), *(len(f) for f in frames))
    vari = []
    for b in range(L):
        series = [f[b] for f in frames]
        vari.append((statistics.pstdev(series), b, min(series), int(statistics.median(series)), max(series)))
    vari.sort(reverse=True)
    std,b,lo,mid,hi = vari[0]

    # Try adjacent pair as two-byte little-endian by default
    pair = [b, b+1] if b+1 < L else [b-1, b]
    invert = False
    if frames[-1][b] < mid:
        invert = True
    print(f"     → {prompt}: candidate bytes {pair}, range {lo}-{hi}, center ~{mid}, invert={invert}")
    return b, lo, mid, hi, invert, pair

def run_wizard(mac: str, conf_path: str):
    print(f"[wizard] connecting to {mac} …")
    s_ctrl = None
    try:
        s_ctrl = l2cap_connect(mac, PSM_CTRL, nonblock=False)
        kick_controller(s_ctrl)
        s_ctrl.setblocking(False)
        print("[wizard] control up")
    except Exception as e:
        print(f"[wizard] control open failed ({e}); continuing")

    s_intr = l2cap_connect(mac, PSM_INTR, nonblock=True)
    print("[wizard] interrupt up")
    print("\nKeep Steam/AntiMicroX CLOSED during mapping. Keep sticks centered unless asked.\n")

    base = baseline_payload(s_intr)
    conf: Dict[str,Any] = {"buttons":{}, "axes":{}}

    # Buttons (skippable)
    btn_order = [
        ("BTN_SOUTH","A"), ("BTN_EAST","B"), ("BTN_NORTH","X"), ("BTN_WEST","Y"),
        ("BTN_TL","L"), ("BTN_TR","R"), ("BTN_TL2","ZL"), ("BTN_TR2","ZR"),
        ("BTN_SELECT","Minus (-)"), ("BTN_START","Plus (+)"),
        ("BTN_THUMBL","L3"), ("BTN_THUMBR","R3"), ("BTN_MODE","Home")
    ]
    for evname, label in btn_order:
        ans = input(f"Map {label}? (Enter=Yes, n=Skip): ").strip().lower()
        if ans=="n": continue
        try:
            b,bit = pick_button_bit(s_intr, base, label)
            conf["buttons"][evname] = [b,bit]
        except Exception as ex:
            print(f"   skipped: {ex}")

    # D-pad
    try:
        dp = pick_hat_or_dpad(s_intr, base); conf.update(dp)
    except Exception as ex:
        print(f"   dpad mapping skipped: {ex}")

    # Axes
    for key, prompt in (("lx","Left Stick X"), ("ly","Left Stick Y"), ("rx","Right Stick X"), ("ry","Right Stick Y")):
        try:
            b,lo,mid,hi,inv,pair = pick_axis_byte(s_intr, base, prompt)
            conf["axes"][key] = {
                "bytes": pair, "le": True,
                "min": int(lo if len(pair)==1 else 0),
                "center": int(mid if len(pair)==1 else 32768),
                "max": int(hi if len(pair)==1 else 65535),
                "invert": bool(inv)
            }
        except Exception as ex:
            print(f"   {prompt} skipped: {ex}")

    # Defaults for feel
    conf.setdefault("deadzone", { "left_inner": 0.12, "left_outer": 0.98, "right_inner": 0.12, "right_outer": 0.98 })
    conf.setdefault("filter",   { "alpha": 0.35 })
    conf.setdefault("autocal",  { "enabled": False, "frames": 80 })
    conf.setdefault("recenter", { "combo": ["BTN_THUMBL","BTN_THUMBR","BTN_START"], "hold_frames": 30 })

    os.makedirs(os.path.dirname(conf_path), exist_ok=True)
    with open(conf_path, "w") as f: json.dump(conf, f, indent=2)
    print(f"\n[wizard] Saved mapping to {conf_path}")
    print("Run the bridge normally:\n  PAD_MAC=%s sudo -E python3 classic_switch_bridge.py\n" % mac)

# ===== Spy mode =====
def run_spy(mac: str):
    # Open control first to avoid interrupt resets
    for attempt in range(3):
        try:
            s_ctrl = l2cap_connect(mac, PSM_CTRL, nonblock=False)
            kick_controller(s_ctrl)
            s_ctrl.setblocking(False)
            s_intr = l2cap_connect(mac, PSM_INTR, nonblock=True)
            print("[spy] control+interrupt up")
            base = baseline_payload(s_intr)
            print(f"BASE ({len(base)}B): {base.hex()}")
            while True:
                frames = get_samples(s_intr, 0.5)
                if frames:
                    diffs = diff_bits(base, frames[-1])
                    if diffs:
                        print("DIFF:", ", ".join([f"b{i} bit{bit}" for i,bit in diffs]))
        except ConnectionResetError:
            print("[spy] peer reset; retrying…")
            time.sleep(0.5)
            continue
        break

# ===== Entry =====
if __name__ == "__main__":
    if WIZ_MODE:
        run_wizard(PAD_MAC, CONF_PATH)
    elif SPY_MODE:
        run_spy(PAD_MAC)
    else:
        run_bridge(PAD_MAC, CONF_PATH)

# Author session: ses_d54d7b311ffdALMNVJRR8RVEfu
r"""vmic - make your own virtual audio devices on Windows and wire audio in/out.

Create/rename/remove virtual microphone+speaker device pairs (instances of the
signed VB-Audio Virtual Cable driver, each with your own names), set Windows
defaults, loop the PC's audio into a virtual mic, and send/receive audio over
TCP between machines.

Examples:
  vmic list
  vmic create "Space Audio"                       # mic "Space Audio", speaker "Space Audio Feed", device "Space Audio"
  vmic create "Loopback Mic" --speaker-name "Loopback Mic Feed" --device-name "Loopback Audio"
  vmic rename "Space Audio" --mic-name "Space Mic" --speaker-name "Space Speakers"
  vmic default "Space Audio" --mic                 # make its mic the default recording device
  vmic remove "Space Audio"
  vmic loopback --device "Space Audio"             # default speaker loopback -> that virtual mic
  vmic tone --device "Space Audio" --freq 440 --seconds 2
  vmic test [--device NAME] [--network]              # end-to-end self-test of the virtual mic
  vmic send --to 192.168.1.50:5055 --source loopback   # stream default speaker audio
  vmic receive --port 5055 --device "Space Audio"      # play the stream into the device's speaker side

Run with:  C:\LunarProjects\OC-Lab\.venv\Scripts\python.exe C:\LunarProjects\OC-Lab\scripts\audio\vmic.py
or shorthand: vmic <command>   (C:\LunarProjects\OC-Lab\scripts\audio\vmic.cmd)
"""
from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
import json
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings
import winreg

# soundcard initialises COM as MTA on Windows; let comtypes/pycaw join it.
sys.coinit_flags = 0

import numpy as np
import soundcard as sc

try:
    from soundcard.mediafoundation import SoundcardRuntimeWarning
    warnings.filterwarnings("ignore", category=SoundcardRuntimeWarning)
except Exception:
    pass

VERSION = "1.1.0"
SR = 48000
BLOCK = 960          # 20 ms at 48 kHz
CH = 2
MAX_BLOCKS = 10     # ~200 ms jitter buffer
MEDIA_CLASS_GUID = "{4d36e96c-e325-11ce-bfc1-08002be10318}"
HWID = "VBAudioVACWDM"
INF_PATH = None     # resolved by find_vbcable_inf()
MM_ROOT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio"
ENUM_ROOT = r"SYSTEM\CurrentControlSet\Enum\ROOT\MEDIA"
PKEY_DEVICE_DESC = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
PKEY_DEVICE_INTERFACE = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
PKEY_DEVICE_ASSOC = "{b3f8fa53-0004-438e-9003-51a46e139bfc},2"
PK_DEVICE_CONTAINER = "{8c7ed206-3f8a-4827-b3ab-ae9e1faefc6c},2"
STREAM_MAGIC = b"VMIC"
STREAM_HEADER = struct.Struct("<4sBBHI")  # magic, version, format(1=int16), channels, samplerate


def _state_dir() -> str:
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "vmic")
    return os.path.dirname(os.path.abspath(__file__))


STATE_PATH = os.path.join(_state_dir(), "vmic_devices.json")


def find_vbcable_inf():
    """Locate the published INF of the installed VB-Audio Virtual Cable driver."""
    global INF_PATH
    if INF_PATH and os.path.exists(INF_PATH):
        return INF_PATH
    inf_dir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "INF")
    candidates = []
    try:
        for name in os.listdir(inf_dir):
            low = name.lower()
            if low.startswith("oem") and low.endswith(".inf"):
                full = os.path.join(inf_dir, name)
                try:
                    with open(full, "rb") as f:
                        raw = f.read()
                except OSError:
                    continue
                ascii_hit = b"VBAudioVACWDM" in raw
                utf16_hit = "VBAudioVACWDM".encode("utf-16-le") in raw
                if ascii_hit or utf16_hit:
                    candidates.append(full)
    except OSError:
        return None
    if candidates:
        INF_PATH = candidates[0]
        return INF_PATH
    return None


def load_state() -> dict:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("devices", {})
    except Exception:
        return {}


def save_state(devices: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"devices": devices}, f, indent=2)
    except OSError as exc:
        print(f"[vmic] warning: could not write {STATE_PATH}: {exc}", flush=True)


# --------------------------------------------------------------------------
# Windows registry: virtual devices and audio endpoints
# --------------------------------------------------------------------------

def _reg_get(subkey: str, name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def _reg_set_string(subkey: str, name: str, value: str) -> None:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _reg_set_binary(subkey: str, name: str, value: bytes) -> None:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, value)


def read_endpoints():
    """All MMDevices capture/render endpoints (active and not)."""
    eps = []
    for flow, prefix in (("capture", "{0.0.1.00000000}"), ("render", "{0.0.0.00000000}")):
        base = f"{MM_ROOT}\\{flow.capitalize()}"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
                guids = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
        except OSError:
            continue
        for guid in guids:
            props = f"{base}\\{guid}\\Properties"
            state = _reg_get(f"{base}\\{guid}", "DeviceState")
            desc = _reg_get(props, PKEY_DEVICE_DESC) or ""
            iface = _reg_get(props, PKEY_DEVICE_INTERFACE) or ""
            assoc = _reg_get(props, PKEY_DEVICE_ASSOC) or ""
            instance = assoc.split(".", 1)[1] if isinstance(assoc, str) and assoc.startswith("{1}.") else (assoc or "")
            samplerate = None
            fmt = _reg_get(props, "{f19f064d-082c-4e27-bc73-6882a1bb8e4c},0")
            if isinstance(fmt, (bytes, bytearray)) and len(fmt) >= 16:
                sr = int.from_bytes(fmt[12:16], "little")
                if 8000 <= sr <= 192000:
                    samplerate = sr
            eps.append({
                "flow": flow,
                "guid": guid,
                "id": f"{prefix}.{guid}",
                "desc": str(desc),
                "interface": str(iface),
                "instance": str(instance),
                "state": state,
                "samplerate": samplerate,
                "display": f"{desc} ({iface})" if iface else str(desc),
            })
    return eps


def read_enum_devices():
    """ROOT\\MEDIA devices that use the VB-Audio Virtual Cable hardware id."""
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ENUM_ROOT) as k:
            names = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
    except OSError:
        return out
    for inst in names:
        sub = f"{ENUM_ROOT}\\{inst}"
        hwid = _reg_get(sub, "HardwareID")
        hwids = hwid if isinstance(hwid, (list, tuple)) else ([hwid] if hwid else [])
        if not any(str(x).upper() == HWID.upper() for x in hwids):
            continue
        desc = str(_reg_get(sub, "DeviceDesc") or "")
        if ";" in desc:
            desc = desc.split(";")[-1]
        friendly = _reg_get(sub, "FriendlyName")
        out[f"ROOT\\MEDIA\\{inst}"] = {
            "instance": f"ROOT\\MEDIA\\{inst}",
            "name": str(friendly or desc or "VB-Audio Virtual Cable"),
            "driver": str(_reg_get(sub, "Driver") or ""),
        }
    return out


def virtual_devices():
    """For each VB-Audio device instance: its capture (mic) and render (speaker) endpoint."""
    eps = read_endpoints()
    out = []
    for inst, info in sorted(read_enum_devices().items()):
        cap = next((e for e in eps if e["flow"] == "capture" and e["instance"].upper() == inst.upper()), None)
        ren = next((e for e in eps if e["flow"] == "render" and e["instance"].upper() == inst.upper()), None)
        out.append({
            "instance": inst,
            "name": info["name"],
            "mic": cap,
            "speaker": ren,
            "is_original": inst.upper() == "ROOT\\MEDIA\\0000",
        })
    return out


def _dev_names(d):
    names = [d.get("instance"), d.get("name")]
    for key in ("mic", "speaker"):
        ep = d.get(key)
        if ep:
            names += [ep.get("desc"), ep.get("interface"), ep.get("display")]
    return [n for n in names if n]


def resolve_device(query: str | None, default: bool = False):
    devs = virtual_devices()
    if query:
        q = query.strip().lower()
        exact = [d for d in devs if any(n.lower() == q for n in _dev_names(d))]
        if len(exact) == 1:
            return exact[0]
        sub = [d for d in devs if any(q in n.lower() for n in _dev_names(d))]
        if len(sub) == 1:
            return sub[0]
        if not sub:
            raise SystemExit(f"no virtual device matching {query!r}. Use 'vmic list'.")
        raise SystemExit("ambiguous virtual device %r; matches: %s" % (query, ", ".join(d["instance"] + " (" + d["name"] + ")" for d in sub)))
    if not devs:
        raise SystemExit("no virtual devices found; create one with: vmic create NAME")
    custom = [d for d in devs if not d["is_original"]]
    lb = [d for d in custom if any("loopback" in n.lower() for n in _dev_names(d))]
    if lb:
        return lb[0]
    if len(custom) == 1:
        return custom[0]
    raise SystemExit("several virtual devices; pass --device. Use 'vmic list'.")


# --------------------------------------------------------------------------
# Admin: create / rename / remove virtual devices (root-enumerated VB-Audio instances)
# --------------------------------------------------------------------------

def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _create_root_media_device() -> str:
    """Register a new ROOT\\MEDIA device node and bind the signed VB-Audio driver to it."""
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    newdev = ctypes.WinDLL("newdev", use_last_error=True)

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", GUID), ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]

    fn = setupapi.SetupDiCreateDeviceInfoList
    fn.argtypes = [ctypes.POINTER(GUID), wintypes.HWND]
    fn.restype = wintypes.HANDLE

    fn = setupapi.SetupDiCreateDeviceInfoW
    fn.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD, ctypes.POINTER(SP_DEVINFO_DATA)]
    fn.restype = wintypes.BOOL

    fn = setupapi.SetupDiSetDeviceRegistryPropertyW
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA), wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    fn.restype = wintypes.BOOL

    fn = setupapi.SetupDiCallClassInstaller
    fn.argtypes = [wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA)]
    fn.restype = wintypes.BOOL

    fn = setupapi.SetupDiGetDeviceInstanceIdW
    fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(SP_DEVINFO_DATA), wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.BOOL

    fn = setupapi.SetupDiDestroyDeviceInfoList
    fn.argtypes = [wintypes.HANDLE]
    fn.restype = wintypes.BOOL

    fn = newdev.UpdateDriverForPlugAndPlayDevicesW
    fn.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.BOOL)]
    fn.restype = wintypes.BOOL

    class_guid = GUID(0x4D36E96C, 0xE325, 0x11CE, (ctypes.c_ubyte * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18))
    h = setupapi.SetupDiCreateDeviceInfoList(ctypes.byref(class_guid), None)
    if not h or h == ctypes.c_void_p(-1).value:
        raise OSError(f"SetupDiCreateDeviceInfoList failed (err {ctypes.get_last_error()})")
    try:
        did = SP_DEVINFO_DATA()
        did.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
        if not setupapi.SetupDiCreateDeviceInfoW(h, "MEDIA", ctypes.byref(class_guid), None, None, 1, ctypes.byref(did)):
            raise OSError(f"SetupDiCreateDeviceInfo failed (err {ctypes.get_last_error()})")
        hwid_buf = ctypes.create_unicode_buffer(HWID + "\0")
        if not setupapi.SetupDiSetDeviceRegistryPropertyW(h, ctypes.byref(did), 0x00000001, ctypes.cast(hwid_buf, ctypes.c_void_p), ctypes.sizeof(hwid_buf)):
            raise OSError(f"SetupDiSetDeviceRegistryProperty failed (err {ctypes.get_last_error()})")
        if not setupapi.SetupDiCallClassInstaller(0x00000019, h, ctypes.byref(did)):
            raise OSError(f"DIF_REGISTERDEVICE failed (err {ctypes.get_last_error()})")
        sb = ctypes.create_unicode_buffer(512)
        req = wintypes.DWORD()
        if not setupapi.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(did), sb, 512, ctypes.byref(req)):
            raise OSError(f"SetupDiGetDeviceInstanceId failed (err {ctypes.get_last_error()})")
        instance = sb.value
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(h)

    inf = find_vbcable_inf()
    if not inf:
        raise RuntimeError("VB-Audio Virtual Cable driver is not installed. Install VB-CABLE from https://vb-audio.com/Cable/ as administrator, then retry.")
    reboot = wintypes.BOOL()
    ok = newdev.UpdateDriverForPlugAndPlayDevicesW(None, HWID, inf, 0x00000001, ctypes.byref(reboot))
    if not ok:
        raise OSError(f"UpdateDriverForPlugAndPlayDevices failed (err {ctypes.get_last_error()})")
    return instance


def _find_endpoints_for_instance(instance: str):
    eps = read_endpoints()
    cap = next((e for e in eps if e["flow"] == "capture" and e["instance"].upper() == instance.upper()), None)
    ren = next((e for e in eps if e["flow"] == "render" and e["instance"].upper() == instance.upper()), None)
    return cap, ren


def _wait_for_endpoints(instance: str, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cap, ren = _find_endpoints_for_instance(instance)
        if cap and ren:
            return cap, ren
        time.sleep(0.5)
    cap, ren = _find_endpoints_for_instance(instance)
    return cap, ren


def _restart_endpoint_builder(timeout: float = 15.0) -> None:
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Restart-Service AudioEndpointBuilder -Force"],
        capture_output=True, text=True, timeout=timeout,
    )
    time.sleep(2.0)


def _apply_names(instance: str, device_name: str, mic_name: str, speaker_name: str) -> None:
    inst = instance.split("\\")[-1]
    enum_key = f"{ENUM_ROOT}\\{inst}"
    _reg_set_string(enum_key, "FriendlyName", device_name)
    _reg_set_string(enum_key, "DeviceDesc", device_name)
    cap, ren = _find_endpoints_for_instance(instance)
    if cap:
        sub = f"{MM_ROOT}\\Capture\\{cap['guid']}\\Properties"
        _reg_set_string(sub, PKEY_DEVICE_DESC, mic_name)
        _reg_set_string(sub, PKEY_DEVICE_INTERFACE, device_name)
    if ren:
        sub = f"{MM_ROOT}\\Render\\{ren['guid']}\\Properties"
        _reg_set_string(sub, PKEY_DEVICE_DESC, speaker_name)
        _reg_set_string(sub, PKEY_DEVICE_INTERFACE, device_name)
    driver = str(_reg_get(enum_key, "Driver") or "")
    if driver:
        try:
            _reg_set_string(f"SYSTEM\\CurrentControlSet\\Control\\Class\\{driver}", "DriverDesc", device_name)
        except OSError:
            pass


def _admin_dispatch(payload: dict) -> int:
    action = payload["action"]
    try:
        if action == "create":
            instance = _create_root_media_device()
            print(f"[vmic-admin] created {instance}", flush=True)
            cap, ren = _wait_for_endpoints(instance)
            if not (cap and ren):
                print(f"[vmic-admin] ERROR: endpoints not found for {instance}", flush=True)
                return 1
            _apply_names(instance, payload["device_name"], payload["mic_name"], payload["speaker_name"])
            # Re-installing the INF can reset the names of the other VB-Audio instances; put them back.
            existing = {d["instance"].upper() for d in virtual_devices()}
            for item in payload.get("reapply", []):
                if item["instance"].upper() == instance.upper() or item["instance"].upper() not in existing:
                    continue
                _apply_names(item["instance"], item["device_name"], item["mic_name"], item["speaker_name"])
                print(f"[vmic-admin] re-applied names to {item['instance']} -> device={item['device_name']!r} mic={item['mic_name']!r} speaker={item['speaker_name']!r}", flush=True)
            _restart_endpoint_builder()
            cap, ren = _wait_for_endpoints(instance, 10.0)
            print(f"[vmic-admin] device={instance} name={payload['device_name']!r} mic={cap['display'] if cap else None!r} speaker={ren['display'] if ren else None!r}", flush=True)
            return 0
        if action == "rename":
            instance = payload["instance"]
            cur = read_enum_devices().get(instance.upper()) or read_enum_devices().get(instance)
            dev = next((d for d in virtual_devices() if d["instance"].upper() == instance.upper()), None)
            if dev is None:
                print(f"[vmic-admin] ERROR: device {instance} not found", flush=True)
                return 1
            device_name = payload.get("device_name") or dev["name"]
            mic_name = payload.get("mic_name") or (dev["mic"]["desc"] if dev["mic"] else device_name)
            speaker_name = payload.get("speaker_name") or (dev["speaker"]["desc"] if dev["speaker"] else device_name + " Feed")
            _apply_names(instance, device_name, mic_name, speaker_name)
            _restart_endpoint_builder()
            print(f"[vmic-admin] renamed {instance} -> device={device_name!r} mic={mic_name!r} speaker={speaker_name!r}", flush=True)
            return 0
        if action == "remove":
            instance = payload["instance"]
            res = subprocess.run(["pnputil", "/remove-device", instance], capture_output=True, text=True)
            print(f"[vmic-admin] pnputil /remove-device {instance} exit={res.returncode}", flush=True)
            print((res.stdout or "").strip(), flush=True)
            if res.stderr:
                print(res.stderr.strip(), flush=True)
            time.sleep(1.5)
            return 0 if res.returncode in (0, 3010) else 1  # 3010 = success, reboot suggested
        print(f"[vmic-admin] unknown action {action}", flush=True)
        return 2
    except Exception as exc:
        import traceback
        print(f"[vmic-admin] ERROR: {exc!r}", flush=True)
        traceback.print_exc()
        return 1


def _self_command(extra: list) -> list:
    if getattr(sys, "frozen", False):
        return [sys.executable] + extra
    return [sys.executable, os.path.abspath(__file__)] + extra


def _run_elevated(payload: dict) -> int:
    if _is_admin():
        return _admin_dispatch(payload)
    b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    cmd = _self_command(["__admin", b64])
    uac = shutil.which("UACPass") or r"C:\Users\Lunar\.local\bin\UACPass.exe"
    if os.path.exists(uac) or shutil.which(uac):
        print("[vmic] elevating via UACPass ...", flush=True)
        return subprocess.run([uac] + cmd).returncode
    # Standard Windows elevation (UAC prompt).
    print("[vmic] requesting administrator rights (UAC) ...", flush=True)
    return _run_as_admin(cmd[0], subprocess.list2cmdline(cmd[1:]))


def _run_as_admin(exe: str, params: str) -> int:
    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
        ]
    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params
    sei.nShow = 0  # SW_HIDE
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error() or ctypes.GetLastError()
        print(f"[vmic] elevation failed (UAC cancelled or unavailable), error {err}", flush=True)
        return 1
    if not sei.hProcess:
        return 1
    try:
        ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        ctypes.windll.kernel32.CloseHandle(sei.hProcess)


# --------------------------------------------------------------------------
# Default audio devices (Windows PolicyConfig via pycaw)
# --------------------------------------------------------------------------

def _get_defaults():
    return {"speaker": sc.default_speaker().id, "mic": sc.default_microphone().id}


def _set_defaults(ids: dict) -> None:
    from pycaw.utils import AudioUtilities
    from pycaw.constants import ERole
    roles = [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications]
    if ids.get("speaker"):
        AudioUtilities.SetDefaultDevice(ids["speaker"], roles)
    if ids.get("mic"):
        AudioUtilities.SetDefaultDevice(ids["mic"], roles)


# --------------------------------------------------------------------------
# Audio plumbing
# --------------------------------------------------------------------------

def _render_exact(player, frames: np.ndarray) -> None:
    """soundcard's _Player.play() releases the whole available WASAPI buffer even for a
    shorter block (stale audio in the gap). Release only frames we actually wrote."""
    from soundcard.mediafoundation import _ffi
    buf = player._render_buffer(len(frames))
    raw = np.ascontiguousarray(frames, dtype=np.float32).ravel().tobytes()
    _ffi.memmove(buf[0], raw, len(raw))
    player._render_release(len(frames))


class SpeakerSink:
    """Blocking-free writer into a render endpoint: write() buffers, pump() plays what fits."""

    def __init__(self, speaker, blocksize: int = BLOCK):
        self.speaker = speaker
        self.blocksize = blocksize
        self._ctx = None
        self.player = None
        self._pending = np.zeros((0, CH), dtype=np.float32)

    def __enter__(self):
        self._ctx = self.speaker.player(samplerate=SR, channels=CH, blocksize=self.blocksize)
        self.player = self._ctx.__enter__()
        return self

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)

    def write(self, frames: np.ndarray) -> None:
        frames = np.asarray(frames, dtype=np.float32)
        if frames.ndim == 1:
            frames = frames[:, None]
        if frames.shape[1] == 1:
            frames = np.repeat(frames, CH, axis=1)
        elif frames.shape[1] > CH:
            frames = frames[:, :CH]
        self._pending = np.vstack([self._pending, frames]) if len(self._pending) else frames

    @property
    def backlog(self) -> int:
        return len(self._pending)

    def pump(self) -> bool:
        wrote = False
        while len(self._pending) > 0:
            avail = self.player.buffersize - self.player.currentpadding
            if avail <= 0:
                break
            take = min(avail, len(self._pending))
            _render_exact(self.player, self._pending[:take])
            self._pending = self._pending[take:]
            wrote = True
        return wrote


def capture_thread(mic, out: queue.Queue, stop: threading.Event, label: str) -> None:
    try:
        with mic.recorder(samplerate=SR, channels=CH, blocksize=BLOCK) as rec:
            while not stop.is_set():
                data = rec.record(BLOCK)
                if data is None:
                    break
                while out.full():
                    try:
                        out.get_nowait()
                    except queue.Empty:
                        break
                out.put(data)
    except Exception as exc:
        print(f"[vmic] capture thread {label} failed: {exc!r}", flush=True)
        stop.set()


class ListenLoopGuard:
    """Mute an Audiosrv 'Listen to this device' session rendering into the target endpoint."""

    def __init__(self, target_name: str):
        self.target_name = target_name
        self.sessions = {}
        self._AudioUtilities = None
        self._AudioSession = None
        self._IASC2 = None
        self.audiosrv_pid = None
        try:
            from pycaw.utils import AudioUtilities, AudioSession
            from pycaw.api.audiopolicy import IAudioSessionControl2
            import psutil
            self._AudioUtilities = AudioUtilities
            self._AudioSession = AudioSession
            self._IASC2 = IAudioSessionControl2
            self.audiosrv_pid = psutil.win_service_get("Audiosrv").pid()
        except Exception as exc:
            print(f"[vmic] listen-loop guard unavailable ({exc})", flush=True)

    def ensure(self) -> None:
        if self._AudioUtilities is None:
            return
        try:
            dev = None
            for d in self._AudioUtilities.GetAllDevices():
                if str(d.state) == "AudioDeviceState.Active" and d.FriendlyName == self.target_name:
                    dev = d
                    break
            if dev is None:
                for d in self._AudioUtilities.GetAllDevices():
                    if str(d.state) == "AudioDeviceState.Active" and self.target_name.lower() in d.FriendlyName.lower():
                        dev = d
                        break
            if dev is None:
                return
            se = dev.AudioSessionManager.GetSessionEnumerator()
            for i in range(se.GetCount()):
                ctl = se.GetSession(i).QueryInterface(self._IASC2)
                s = self._AudioSession(ctl)
                if self.audiosrv_pid is not None and s.ProcessId != self.audiosrv_pid:
                    continue
                iid = s.InstanceIdentifier
                if iid in self.sessions:
                    continue
                vol = s.SimpleAudioVolume
                orig = int(vol.GetMute())
                vol.SetMute(1, None)
                self.sessions[iid] = (vol, orig)
                print(f"[vmic] muted pre-existing listen-loop session on {dev.FriendlyName} (Audiosrv pid {s.ProcessId})", flush=True)
        except Exception as exc:
            print(f"[vmic] listen-loop guard error: {exc!r}", flush=True)

    def restore(self) -> None:
        for vol, orig in self.sessions.values():
            try:
                vol.SetMute(orig, None)
            except Exception:
                pass
        self.sessions.clear()


def _match_mic(query: str):
    q = query.strip().lower()
    mics = sc.all_microphones(include_loopback=False)
    exact = [m for m in mics if m.name.lower() == q]
    if exact:
        return exact[0]
    sub = [m for m in mics if q in m.name.lower()]
    if not sub:
        raise SystemExit(f"no microphone matching {query!r}. See: vmic list")
    if len(sub) > 1:
        raise SystemExit("ambiguous microphone %r; matches: %s" % (query, ", ".join(m.name for m in sub)))
    return sub[0]


def _match_speaker(query: str):
    q = query.strip().lower()
    speakers = sc.all_speakers()
    exact = [s for s in speakers if s.name.lower() == q]
    if exact:
        return exact[0]
    sub = [s for s in speakers if q in s.name.lower()]
    if not sub:
        raise SystemExit(f"no speaker matching {query!r}. See: vmic list")
    if len(sub) > 1:
        default = sc.default_speaker()
        for s in sub:
            if s.id == default.id:
                return s
    return sub[0]


def resolve_source(spec: str | None):
    """Return (soundcard microphone-like object, label)."""
    spec = (spec or "").strip()
    if not spec or spec.lower() in ("loopback", "speaker", "speakers"):
        spk = sc.default_speaker()
        return sc.get_microphone(id=str(spk.id), include_loopback=True), f"{spk.name} [loopback]"
    low = spec.lower()
    if low in ("mic", "microphone"):
        m = sc.default_microphone()
        return m, m.name
    for pref, is_mic in (("mic:", True), ("microphone:", True), ("loopback:", False), ("speaker:", False), ("speakers:", False)):
        if low.startswith(pref):
            q = spec[len(pref):].strip()
            if is_mic:
                m = _match_mic(q)
                return m, m.name
            spk = _match_speaker(q) if q else sc.default_speaker()
            return sc.get_microphone(id=str(spk.id), include_loopback=True), f"{spk.name} [loopback]"
    mics = sc.all_microphones(include_loopback=False)
    spks = sc.all_speakers()
    exact_m = [m for m in mics if m.name.lower() == low]
    if exact_m:
        return exact_m[0], exact_m[0].name
    exact_s = [s for s in spks if s.name.lower() == low]
    if exact_s:
        return sc.get_microphone(id=str(exact_s[0].id), include_loopback=True), exact_s[0].name + " [loopback]"
    sub_m = [m for m in mics if low in m.name.lower()]
    sub_s = [s for s in spks if low in s.name.lower()]
    if len(sub_m) + len(sub_s) == 1:
        if sub_m:
            return sub_m[0], sub_m[0].name
        return sc.get_microphone(id=str(sub_s[0].id), include_loopback=True), sub_s[0].name + " [loopback]"
    if not sub_m and not sub_s:
        raise SystemExit(f"no audio source matching {spec!r}. Use: speaker:<name>, mic:<name>, or 'vmic list'.")
    raise SystemExit("ambiguous source %r; use speaker:<name> or mic:<name>. Matches: %s" % (
        spec, ", ".join([m.name for m in sub_m] + [s.name + " [loopback]" for s in sub_s])))


def resolve_target_speaker(query: str | None):
    if not query:
        spk = sc.default_speaker()
        return spk, spk.name
    # A virtual device name resolves to its render endpoint (the matching feed side).
    try:
        dev = resolve_device(query)
        if dev and dev.get("speaker") and dev["speaker"].get("state") == 1:
            spk = sc.get_speaker(id=dev["speaker"]["id"])
            return spk, f"{dev['speaker']['display']} (virtual device {dev['instance']})"
    except SystemExit:
        pass
    spk = _match_speaker(query)
    return spk, spk.name


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_check(args) -> int:
    print(f"vmic {VERSION}", flush=True)
    print(f"frozen exe: {getattr(sys, 'frozen', False)}", flush=True)
    print(f"state file: {STATE_PATH}", flush=True)
    inf = find_vbcable_inf()
    print(f"VB-Audio Virtual Cable driver INF: {inf or 'NOT FOUND - install VB-CABLE from https://vb-audio.com/Cable/'}", flush=True)
    uac = shutil.which("UACPass") or (r"C:\Users\Lunar\.local\bin\UACPass.exe" if os.path.exists(r"C:\Users\Lunar\.local\bin\UACPass.exe") else None)
    print(f"elevation: {'already admin' if _is_admin() else ('UACPass (no prompt)' if uac else 'UAC prompt')}", flush=True)
    try:
        print(f"default speaker: {sc.default_speaker().name}", flush=True)
        print(f"default mic:     {sc.default_microphone().name}", flush=True)
    except Exception as exc:
        print(f"audio endpoints error: {exc!r}", flush=True)
    devs = virtual_devices()
    print(f"virtual devices: {len(devs)}", flush=True)
    for d in devs:
        print(f"  {d['instance']}  {d['name']}", flush=True)
    return 0


def cmd_list(args) -> int:
    print("Virtual devices (VB-Audio Virtual Cable instances):", flush=True)
    devs = virtual_devices()
    if not devs:
        print("  (none)", flush=True)
    for d in devs:
        tag = "  [original CABLE]" if d["is_original"] else ""
        print(f"  {d['instance']}  {d['name']}{tag}", flush=True)
        for kind, ep in (("mic", d["mic"]), ("spk", d["speaker"])):
            if ep:
                state = {1: "active", 2: "disabled", 4: "not present", 8: "unplugged"}.get(ep["state"], str(ep["state"]))
                print(f"    {kind}: {ep['display']}  {ep['id']}  [{state}]", flush=True)
            else:
                print(f"    {kind}: (missing)", flush=True)
    print(f"Default speaker: {sc.default_speaker().name}", flush=True)
    print(f"Default mic:     {sc.default_microphone().name}", flush=True)
    return 0


def cmd_create(args) -> int:
    name = (args.name or "").strip()
    if not name:
        raise SystemExit("device name cannot be empty")
    mic_name = (args.mic_name or name).strip()
    speaker_name = (args.speaker_name or (name + " Feed")).strip()
    device_name = (args.device_name or (name if name.lower().endswith("audio") else name + " Audio")).strip()

    before_devs = {d["instance"].upper() for d in virtual_devices()}
    existing_names = []
    for d in virtual_devices():
        existing_names += [n for n in _dev_names(d)]
    if not args.force:
        for wanted in (device_name, mic_name, speaker_name):
            if any(wanted.lower() == n.lower() for n in existing_names):
                raise SystemExit(f"name {wanted!r} is already used by an existing device/endpoint; pick another name or pass --force")

    state = load_state()
    reapply = []
    for d in virtual_devices():
        if d["is_original"]:
            continue
        st = state.get(d["instance"]) or {}
        reapply.append({
            "instance": d["instance"],
            "device_name": st.get("device_name") or d["name"],
            "mic_name": st.get("mic_name") or (d["mic"]["desc"] if d["mic"] else d["name"]),
            "speaker_name": st.get("speaker_name") or (d["speaker"]["desc"] if d["speaker"] else d["name"] + " Feed"),
        })

    before_defaults = _get_defaults()
    payload = {"action": "create", "device_name": device_name, "mic_name": mic_name, "speaker_name": speaker_name, "reapply": reapply}
    rc = _run_elevated(payload)
    if rc != 0:
        return rc

    new_dev = None
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        devs = virtual_devices()
        new_dev = next((d for d in devs if d["instance"].upper() not in before_devs), None)
        if new_dev and new_dev["mic"] and new_dev["speaker"]:
            break
        time.sleep(0.5)
    if not new_dev:
        print("[vmic] device created but not found in registry yet; run 'vmic list' in a moment.", flush=True)
        return 1

    # Restore (or explicitly set) the default devices; creating a device makes it default.
    restore = {}
    if args.set_default_mic:
        restore["mic"] = new_dev["mic"]["id"]
    else:
        restore["mic"] = before_defaults["mic"]
    if args.set_default_speaker:
        restore["speaker"] = new_dev["speaker"]["id"]
    else:
        restore["speaker"] = before_defaults["speaker"]
    _set_defaults(restore)
    state[new_dev["instance"]] = {"device_name": device_name, "mic_name": mic_name, "speaker_name": speaker_name}
    save_state(state)

    print(f"[vmic] created {new_dev['instance']}  device name: {new_dev['name']}", flush=True)
    print(f"[vmic] microphone (capture): {new_dev['mic']['display']}  {new_dev['mic']['id']}", flush=True)
    print(f"[vmic] speaker (render):     {new_dev['speaker']['display']}  {new_dev['speaker']['id']}", flush=True)
    print(f"[vmic] default mic:     {sc.default_microphone().name}", flush=True)
    print(f"[vmic] default speaker: {sc.default_speaker().name}", flush=True)
    print(f"[vmic] feed system audio into it with: vmic loopback --device '{mic_name}'", flush=True)
    return 0


def cmd_rename(args) -> int:
    dev = resolve_device(args.target)
    payload = {"action": "rename", "instance": dev["instance"],
               "device_name": args.device_name, "mic_name": args.mic_name, "speaker_name": args.speaker_name}
    rc = _run_elevated(payload)
    if rc == 0:
        state = load_state()
        entry = state.get(dev["instance"]) or {}
        entry.update({"device_name": args.device_name or entry.get("device_name") or dev["name"],
                      "mic_name": args.mic_name or entry.get("mic_name") or (dev["mic"]["desc"] if dev["mic"] else None),
                      "speaker_name": args.speaker_name or entry.get("speaker_name") or (dev["speaker"]["desc"] if dev["speaker"] else None)})
        state[dev["instance"]] = entry
        save_state(state)
        dev = next((d for d in virtual_devices() if d["instance"].upper() == dev["instance"].upper()), None)
        if dev:
            print(f"[vmic] {dev['instance']} device={dev['name']!r} mic={dev['mic']['display'] if dev['mic'] else None!r} speaker={dev['speaker']['display'] if dev['speaker'] else None!r}", flush=True)
    return rc


def cmd_remove(args) -> int:
    dev = resolve_device(args.target)
    if dev["is_original"] and not args.force:
        raise SystemExit("refusing to remove the original CABLE device (ROOT\\MEDIA\\0000); pass --force if you really mean it")
    before_defaults = _get_defaults()
    rc = _run_elevated({"action": "remove", "instance": dev["instance"]})
    if rc == 0:
        time.sleep(1.0)
        _set_defaults(before_defaults)
        state = load_state()
        state.pop(dev["instance"], None)
        save_state(state)
        print(f"[vmic] removed {dev['instance']} ({dev['name']})", flush=True)
    return rc


def cmd_default(args) -> int:
    dev = resolve_device(args.target)
    ids = {}
    if args.mic or args.both:
        if not dev["mic"]:
            raise SystemExit(f"{dev['instance']} has no capture endpoint")
        ids["mic"] = dev["mic"]["id"]
    if args.speaker or args.both:
        if not dev["speaker"]:
            raise SystemExit(f"{dev['instance']} has no render endpoint")
        ids["speaker"] = dev["speaker"]["id"]
    if not ids:
        ids["mic"] = dev["mic"]["id"]
    _set_defaults(ids)
    print(f"[vmic] default speaker: {sc.default_speaker().name}", flush=True)
    print(f"[vmic] default mic:     {sc.default_microphone().name}", flush=True)
    return 0


def _run_local_feeder(src_mic, target_speaker, mic_mic=None, mic_gain=1.0, gain=1.0, seconds=0.0, quiet=False) -> int:
    guard = ListenLoopGuard(target_speaker.name)
    guard.ensure()
    stop = threading.Event()
    blocks: queue.Queue = queue.Queue(maxsize=MAX_BLOCKS)
    mic_blocks: queue.Queue = queue.Queue(maxsize=MAX_BLOCKS)
    if src_mic is not None:
        threading.Thread(target=capture_thread, args=(src_mic, blocks, stop, "source"), daemon=True).start()
    if mic_mic is not None:
        threading.Thread(target=capture_thread, args=(mic_mic, mic_blocks, stop, "mic"), daemon=True).start()

    started = time.monotonic()
    next_meter = started + 0.5
    peak = 0.0
    sq_sum = 0.0
    n_samples = 0

    try:
        with SpeakerSink(target_speaker) as sink:
            mic_pending = np.zeros((0, CH), dtype=np.float32)

            def pull_mic():
                nonlocal mic_pending
                if mic_mic is None:
                    return
                while True:
                    try:
                        mb = mic_blocks.get_nowait()
                    except queue.Empty:
                        break
                    mb = np.asarray(mb, dtype=np.float32)
                    if mb.shape[1] == 1:
                        mb = np.repeat(mb, CH, axis=1)
                    mic_pending = np.vstack([mic_pending, mb]) if len(mic_pending) else mb
                limit = MAX_BLOCKS * BLOCK
                if len(mic_pending) > limit:
                    mic_pending = mic_pending[-limit:]

            def make_block(block):
                nonlocal mic_pending
                if block is None:
                    out = np.zeros((BLOCK, CH), dtype=np.float32)
                else:
                    out = np.asarray(block, dtype=np.float32)
                    if out.shape[1] == 1:
                        out = np.repeat(out, CH, axis=1)
                if mic_mic is not None and len(mic_pending) > 0:
                    take = min(BLOCK, len(mic_pending))
                    m = mic_pending[:take]
                    mic_pending = mic_pending[take:]
                    if take < BLOCK:
                        m = np.vstack([m, np.zeros((BLOCK - take, CH), dtype=np.float32)])
                    out = out + m * mic_gain
                return np.clip(out * gain, -1.0, 1.0).astype(np.float32)

            def emit(block):
                nonlocal peak, sq_sum, n_samples
                out = make_block(block)
                sink.write(out)
                a = np.abs(out)
                peak = max(peak, float(a.max()))
                sq_sum += float((out.astype(np.float64) ** 2).sum())
                n_samples += out.size

            while not stop.is_set():
                now = time.monotonic()
                if seconds and now - started >= seconds:
                    break
                pull_mic()
                produced = False
                if src_mic is not None:
                    while True:
                        try:
                            block = blocks.get_nowait()
                        except queue.Empty:
                            break
                        emit(block)
                        produced = True
                else:
                    # mic-only mode: the microphone is the clock
                    while len(mic_pending) >= BLOCK:
                        emit(None)
                        produced = True

                wrote = sink.pump()
                if not wrote and not produced:
                    time.sleep(0.001)

                now = time.monotonic()
                if now >= next_meter:
                    rms = (sq_sum / n_samples) ** 0.5 if n_samples else 0.0
                    if not quiet:
                        print(f"[vmic] t={now - started:5.1f}s peak={peak:.3f} rms={rms:.4f}", flush=True)
                    peak = 0.0
                    sq_sum = 0.0
                    n_samples = 0
                    next_meter = now + 0.5
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        guard.restore()
    print("[vmic] stopped", flush=True)
    return 0


def cmd_loopback(args) -> int:
    dev = resolve_device(args.device)
    if not dev["speaker"] or dev["speaker"]["state"] != 1:
        raise SystemExit(f"virtual device {dev['instance']} has no active render endpoint")
    target = sc.get_speaker(id=dev["speaker"]["id"])
    if (args.source or "").strip().lower() == "none":
        src_mic, src_label = None, "(none)"
    else:
        src_mic, src_label = resolve_source(args.source)
    mic_mic = _match_mic(args.mic) if args.mic else None
    if src_mic is None and mic_mic is None:
        raise SystemExit("nothing to route: --source none needs --mic <microphone>")

    print(f"[vmic] source: {src_label}", flush=True)
    print(f"[vmic] target: {target.name}  (virtual mic: {dev['mic']['display'] if dev['mic'] else '?'})", flush=True)
    if mic_mic is not None:
        print(f"[vmic] extra mic mixed in: {mic_mic.name} (gain {args.mic_gain})", flush=True)
    return _run_local_feeder(src_mic, target, mic_mic, args.mic_gain, args.gain, args.seconds, args.quiet)


def _play_tone_into(speaker, freq: float = 440.0, amplitude: float = 0.25, seconds: float = 1.0) -> None:
    total = int(SR * seconds)
    sent = 0
    phase = 0
    with SpeakerSink(speaker) as sink:
        while sent < total:
            n = min(BLOCK, total - sent)
            t = np.arange(phase, phase + n) / SR
            wave = (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.float32)
            sink.write(np.stack([wave, wave], axis=1))
            phase += n
            sent += n
            while sink.backlog >= BLOCK:
                sink.pump()
                time.sleep(0.001)
        deadline = time.monotonic() + 2.0
        while sink.backlog > 0 and time.monotonic() < deadline:
            sink.pump()
            time.sleep(0.001)


def cmd_tone(args) -> int:
    target, label = resolve_target_speaker(args.device)
    print(f"[vmic] tone {args.freq} Hz amplitude {args.amplitude} for {args.seconds}s -> {label}", flush=True)
    _play_tone_into(target, args.freq, args.amplitude, args.seconds)
    print("[vmic] tone done", flush=True)
    return 0


def _analyze_capture(data, rate: int):
    """Measure dominant frequency, peak, rms and tail rms of a captured tone."""
    mono = np.asarray(data, dtype=np.float64).mean(axis=1)
    frame = max(1, int(rate * 0.01))
    nframes = len(mono) // frame
    if nframes == 0:
        return None
    env = np.sqrt((mono[: nframes * frame].reshape(nframes, frame) ** 2).mean(axis=1))
    active = np.where(env > 0.01)[0]
    if len(active) == 0:
        return None
    start = int(active[0]) * frame
    end = int(active[-1] + 1) * frame
    seg = mono[start:end]
    seg1 = seg[: min(len(seg), int(rate * 1.5))]
    if len(seg1) < 64:
        return None
    win = np.hanning(len(seg1))
    spec = np.abs(np.fft.rfft(seg1 * win))
    freqs = np.fft.rfftfreq(len(seg1), 1.0 / rate)
    spec[0] = 0.0
    k = int(np.argmax(spec))
    if 0 < k < len(spec) - 1:
        a, b, c = np.log(spec[k - 1] + 1e-12), np.log(spec[k] + 1e-12), np.log(spec[k + 1] + 1e-12)
        delta = 0.5 * (a - c) / (a - 2 * b + c)
    else:
        delta = 0.0
    freq = float((k + delta) * (freqs[1] - freqs[0]))
    tail_start = min(len(mono), end + int(rate * 0.25))
    tail = mono[tail_start:]
    return {
        "freq": freq,
        "peak": float(np.abs(seg1).max()),
        "rms": float(np.sqrt((seg1 ** 2).mean())),
        "tail_rms": float(np.sqrt((tail ** 2).mean())) if len(tail) else 0.0,
        "start": start / rate,
        "end": end / rate,
    }


def _judge_capture(res, expected_freq: float):
    if res is None:
        return False, "no audio captured"
    ok = (
        abs(res["freq"] - expected_freq) <= 5.0
        and 0.18 <= res["peak"] <= 0.32
        and 0.13 <= res["rms"] <= 0.21
        and res["tail_rms"] <= 0.01
    )
    text = (f"{res['freq']:.2f} Hz (expect {expected_freq:.0f}), peak {res['peak']:.3f}, "
            f"rms {res['rms']:.4f}, tail {res['tail_rms']:.5f}")
    return ok, text


def _record_while(capture_mic, rate: int, rec_seconds: float, play_fn):
    errors = []

    def runner():
        try:
            play_fn()
        except Exception as exc:
            errors.append(exc)

    chunks = []
    th = threading.Thread(target=runner, daemon=True)
    with capture_mic.recorder(samplerate=rate, channels=CH, blocksize=BLOCK) as rec:
        th.start()
        for _ in range(int(rate * rec_seconds / BLOCK)):
            chunks.append(rec.record(BLOCK))
    th.join(timeout=10)
    if errors:
        print(f"[vmic test] playback error: {errors[0]!r}", flush=True)
    return np.vstack(chunks)


def _wait_child_line(proc, needle: str, timeout: float = 10.0):
    """Read a child's stdout until a line containing needle appears (or it exits)."""
    q: queue.Queue = queue.Queue()

    def reader():
        try:
            for line in proc.stdout:
                q.put(line)
        finally:
            q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.monotonic() + timeout
    lines = []
    while time.monotonic() < deadline:
        try:
            line = q.get(timeout=max(0.05, deadline - time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            break
        lines.append(line.rstrip())
        if needle in line:
            return True, lines
    return False, lines


def _kill_proc(proc) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def _test_source(target_speaker):
    """A silent render endpoint we can play a test tone into for loopback/network tests."""
    for cand in ("Speakers (Steam Streaming Speakers)", "CABLE Input"):
        try:
            s = _match_speaker(cand)
        except SystemExit:
            continue
        if s.id != target_speaker.id:
            return s
    return None


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def cmd_test(args) -> int:
    print(f"[vmic test] vmic {VERSION}", flush=True)
    if not virtual_devices():
        print("[vmic test] FAIL: no virtual devices; create one first with: vmic create NAME", flush=True)
        return 1
    dev = resolve_device(args.device)
    print(f"[vmic test] device: {dev['instance']}  {dev['name']}", flush=True)
    results = []

    def report(status: str, name: str, detail: str):
        results.append((status, name, detail))
        print(f"  [{status}] {name}: {detail}", flush=True)

    if not (dev["mic"] and dev["speaker"] and dev["mic"]["state"] == 1 and dev["speaker"]["state"] == 1):
        report("FAIL", "endpoints", "capture/render endpoint missing or not active")
        return 1
    report("PASS", "endpoints", f"mic={dev['mic']['display']} | speaker={dev['speaker']['display']}")

    capture = sc.get_microphone(id=dev["mic"]["id"])
    speaker = sc.get_speaker(id=dev["speaker"]["id"])
    rate = int(dev["mic"].get("samplerate") or 44100)

    # 1) Direct render -> capture round trip
    data = _record_while(capture, rate, 2.0, lambda: _play_tone_into(speaker, 440.0, 0.25, 1.0))
    ok, text = _judge_capture(_analyze_capture(data, rate), 440.0)
    report("PASS" if ok else "FAIL", "tone round-trip (render -> mic)", text)

    source = _test_source(speaker)

    # 2) WASAPI loopback of a silent source -> virtual mic
    if source is None:
        report("SKIP", "loopback", "no unused virtual source speaker found (Steam Streaming Speakers / CABLE Input)")
    else:
        proc = subprocess.Popen(
            _self_command(["loopback", "--device", dev["instance"], "--source", source.name, "--seconds", "5", "--quiet"]),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        try:
            ready, lines = _wait_child_line(proc, "target:", timeout=10.0)
            if not ready:
                report("FAIL", f"loopback from {source.name}", "loopback feeder did not start: " + " | ".join(lines))
            else:
                data = _record_while(capture, rate, 2.5, lambda: _play_tone_into(source, 660.0, 0.25, 1.2))
                ok, text = _judge_capture(_analyze_capture(data, rate), 660.0)
                report("PASS" if ok else "FAIL", f"loopback from {source.name}", text)
        finally:
            _kill_proc(proc)

    # 3) TCP send/receive over localhost -> virtual mic
    if not args.network:
        report("SKIP", "network", "use --network to include a localhost TCP send/receive test")
    elif source is None:
        report("SKIP", "network", "no unused virtual source speaker found")
    else:
        port = _free_port()
        rx = tx = None
        try:
            rx = subprocess.Popen(
                _self_command(["receive", "--bind", "127.0.0.1", "--port", str(port), "--device", dev["instance"], "--quiet"]),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            )
            ready, lines = _wait_child_line(rx, "listening on", timeout=10.0)
            if not ready:
                report("FAIL", "network", "receiver did not start: " + " | ".join(lines))
            else:
                tx = subprocess.Popen(
                    _self_command(["send", "--to", f"127.0.0.1:{port}", "--source", source.name, "--seconds", "5", "--quiet"]),
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                )
                ready, lines = _wait_child_line(tx, "streaming to", timeout=10.0)
                if not ready:
                    report("FAIL", "network", "sender did not connect: " + " | ".join(lines))
                else:
                    data = _record_while(capture, rate, 2.5, lambda: _play_tone_into(source, 880.0, 0.25, 1.2))
                    ok, text = _judge_capture(_analyze_capture(data, rate), 880.0)
                    report("PASS" if ok else "FAIL", "network send/receive (127.0.0.1)", text)
        finally:
            _kill_proc(tx)
            _kill_proc(rx)

    passed = sum(1 for s, _, _ in results if s == "PASS")
    failed = sum(1 for s, _, _ in results if s == "FAIL")
    skipped = sum(1 for s, _, _ in results if s == "SKIP")
    print(f"[vmic test] {passed} passed, {failed} failed, {skipped} skipped", flush=True)
    return 0 if failed == 0 else 1


def _parse_hostport(text: str):
    if not text or ":" not in text:
        raise SystemExit("use HOST:PORT, e.g. 192.168.1.50:5055")
    host, port = text.rsplit(":", 1)
    return host.strip(), int(port)


def cmd_send(args) -> int:
    host, port = _parse_hostport(args.to)
    src_mic, src_label = resolve_source(args.source)
    print(f"[vmic] source: {src_label}", flush=True)
    print(f"[vmic] connecting to {host}:{port} ...", flush=True)
    sock = socket.create_connection((host, port), timeout=10)
    sock.settimeout(None)
    sock.sendall(STREAM_HEADER.pack(STREAM_MAGIC, 1, 1, CH, SR))
    print(f"[vmic] streaming to {host}:{port} (TCP, {SR} Hz, {CH} ch, int16)", flush=True)
    started = time.monotonic()
    next_meter = started + 0.5
    frames = 0
    try:
        with src_mic.recorder(samplerate=SR, channels=CH, blocksize=BLOCK) as rec:
            while True:
                now = time.monotonic()
                if args.seconds and now - started >= args.seconds:
                    break
                data = rec.record(BLOCK)
                if data is None:
                    break
                if data.shape[1] == 1:
                    data = np.repeat(data, CH, axis=1)
                pcm = (np.clip(data, -1.0, 1.0) * 32767.0).astype("<i2")
                try:
                    sock.sendall(pcm.tobytes())
                except OSError as exc:
                    print(f"[vmic] send failed: {exc!r}", flush=True)
                    break
                frames += len(pcm)
                now = time.monotonic()
                if now >= next_meter:
                    if not args.quiet:
                        print(f"[vmic] t={now - started:5.1f}s sent={frames} frames", flush=True)
                    next_meter = now + 0.5
    except KeyboardInterrupt:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        sock.close()
    print(f"[vmic] sent {frames} frames, stopped", flush=True)
    return 0


def cmd_receive(args) -> int:
    target, label = resolve_target_speaker(args.device)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.bind, args.port))
    srv.listen(1)
    srv.settimeout(None)
    print(f"[vmic] listening on {args.bind}:{args.port} -> {label}", flush=True)
    conn, addr = srv.accept()
    print(f"[vmic] connection from {addr[0]}:{addr[1]}", flush=True)
    try:
        header = b""
        while len(header) < STREAM_HEADER.size:
            chunk = conn.recv(STREAM_HEADER.size - len(header))
            if not chunk:
                raise SystemExit("connection closed before stream header")
            header += chunk
        magic, version, fmt, channels, rate = STREAM_HEADER.unpack(header)
        if magic != STREAM_MAGIC:
            raise SystemExit(f"bad stream header (magic {magic!r})")
        print(f"[vmic] stream: {rate} Hz, {channels} ch, int16 (v{version}, fmt {fmt})", flush=True)
        conn.settimeout(1.0)
        stop = threading.Event()
        blocks: queue.Queue = queue.Queue(maxsize=MAX_BLOCKS)

        def reader():
            leftover = np.zeros((0, channels), dtype=np.float32)
            frame_scale = 1.0 / 32768.0
            while not stop.is_set():
                try:
                    raw = conn.recv(4096 * 2)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not raw:
                    break
                pcm = np.frombuffer(raw, dtype="<i2")
                if len(pcm) % channels:
                    pcm = pcm[: len(pcm) - (len(pcm) % channels)]
                data = pcm.astype(np.float32).reshape(-1, channels) * frame_scale
                data = np.vstack([leftover, data])
                while len(data) >= BLOCK:
                    block = data[:BLOCK]
                    data = data[BLOCK:]
                    while blocks.full():
                        try:
                            blocks.get_nowait()
                        except queue.Empty:
                            break
                    blocks.put(block)
                leftover = data
            stop.set()

        threading.Thread(target=reader, daemon=True).start()
        started = time.monotonic()
        next_meter = started + 0.5
        frames = 0
        peak = 0.0
        try:
            with SpeakerSink(target) as sink:
                while not stop.is_set():
                    if args.seconds and time.monotonic() - started >= args.seconds:
                        break
                    while True:
                        try:
                            block = blocks.get_nowait()
                        except queue.Empty:
                            break
                        sink.write(block)
                        peak = max(peak, float(np.abs(block).max()))
                        frames += len(block)
                    wrote = sink.pump()
                    if not wrote:
                        time.sleep(0.001)
                    now = time.monotonic()
                    if now >= next_meter:
                        if not args.quiet:
                            print(f"[vmic] t={now - started:5.1f}s received={frames} frames peak={peak:.3f}", flush=True)
                        peak = 0.0
                        next_meter = now + 0.5
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
    finally:
        try:
            conn.close()
        except OSError:
            pass
        srv.close()
    print(f"[vmic] received {frames} frames, stopped", flush=True)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="vmic", description="Create and wire your own virtual audio devices (mic + speaker pairs) on Windows.")
    ap.add_argument("--version", action="version", version=f"vmic {VERSION}")
    sub = ap.add_subparsers(dest="command")

    p = sub.add_parser("check", help="show prerequisites (VB-Audio driver, elevation), state file, defaults and devices")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("list", help="list virtual devices, their mic/speaker endpoints and defaults")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("create", help="create a new virtual mic+speaker device (uses UACPass / admin)")
    p.add_argument("name", help="base name (default mic name)")
    p.add_argument("--mic-name", help="capture endpoint name (default: NAME)")
    p.add_argument("--speaker-name", help="render endpoint name (default: 'NAME Feed')")
    p.add_argument("--device-name", help="device/interface name shown in parentheses (default: 'NAME Audio')")
    p.add_argument("--set-default-mic", action="store_true", help="make the new mic the default recording device")
    p.add_argument("--set-default-speaker", action="store_true", help="make the new speaker the default playback device")
    p.add_argument("--force", action="store_true", help="allow duplicate names")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("rename", help="rename a virtual device and/or its mic/speaker endpoints")
    p.add_argument("target", help="virtual device name, mic name, speaker name or ROOT\\MEDIA\\000N")
    p.add_argument("--device-name", help="new device/interface name")
    p.add_argument("--mic-name", help="new capture endpoint name")
    p.add_argument("--speaker-name", help="new render endpoint name")
    p.set_defaults(func=cmd_rename)

    p = sub.add_parser("remove", help="delete a virtual device")
    p.add_argument("target", help="virtual device name, endpoint name or ROOT\\MEDIA\\000N")
    p.add_argument("--force", action="store_true", help="allow removing the original CABLE device")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("default", help="set Windows default mic/speaker to a virtual device's endpoints")
    p.add_argument("target", help="virtual device name, endpoint name or ROOT\\MEDIA\\000N")
    p.add_argument("--mic", action="store_true", help="set default recording device")
    p.add_argument("--speaker", action="store_true", help="set default playback device")
    p.add_argument("--both", action="store_true", help="set both")
    p.set_defaults(func=cmd_default)

    p = sub.add_parser("loopback", help="feed system audio (WASAPI loopback) into a virtual mic")
    p.add_argument("--device", help="virtual device to feed (default: Loopback device if present, else the only non-original one)")
    p.add_argument("--source", help="audio source: default = default speaker loopback; speaker:<name>, mic:<name>, mic")
    p.add_argument("--mic", help="also mix this real microphone in")
    p.add_argument("--mic-gain", type=float, default=1.0)
    p.add_argument("--gain", type=float, default=1.0)
    p.add_argument("--seconds", type=float, default=0)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_loopback)

    p = sub.add_parser("tone", help="play a test tone into a virtual device or speaker")
    p.add_argument("--device", help="virtual device name or speaker substring (default: default speaker)")
    p.add_argument("--freq", type=float, default=440.0)
    p.add_argument("--amplitude", type=float, default=0.25)
    p.add_argument("--seconds", type=float, default=1.0)
    p.set_defaults(func=cmd_tone)

    p = sub.add_parser("test", help="end-to-end self-test: device endpoints, 440 Hz tone round-trip, loopback, optional network")
    p.add_argument("--device", help="virtual device to test (default: Loopback device if present, else the only non-original one)")
    p.add_argument("--network", action="store_true", help="also test TCP send/receive over 127.0.0.1")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("send", help="stream audio over TCP to 'vmic receive' on another machine")
    p.add_argument("--to", required=True, help="HOST:PORT")
    p.add_argument("--source", help="audio source (default: default speaker loopback)")
    p.add_argument("--seconds", type=float, default=0)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("receive", help="receive a 'vmic send' stream and play it into a device")
    p.add_argument("--device", required=True, help="virtual device name or speaker substring to play into")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--bind", default="0.0.0.0", help="local address to listen on (default 0.0.0.0)")
    p.add_argument("--seconds", type=float, default=0)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_receive)

    return ap


def main() -> int:
    argv = sys.argv[1:]
    if len(argv) >= 2 and argv[0] == "__admin":
        payload = json.loads(base64.b64decode(argv[1]).decode("utf-8"))
        return _admin_dispatch(payload)
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

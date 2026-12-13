#!/usr/bin/env python3
# Needed for the `X | None` annotations below on Python 3.9, which is still the stock
# interpreter on current macOS and is what tinytouch builds its venv from.
from __future__ import annotations

import argparse
import ctypes
from collections import deque
from contextlib import contextmanager
from enum import Enum
from functools import lru_cache
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, NamedTuple

import serial
try:
    from tinytouch_keychain import (
        KeychainError, get_password_bytes, has_password, set_background_mode, set_password,
    )
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tinytouch_keychain import (
        KeychainError, get_password_bytes, has_password, set_background_mode, set_password,
    )
from tinytouch_runtime import (
    BackoffPolicy,
    ChangeWaiter,
    LeaseObserver,
    SerialFrameDecoder,
    atomic_write_json,
    claim_serial_port,
    diagnostic,
    read_available,
)
from tinytouch_ports import comports, watch_serial_ports


SERVICE = "tinyTouch"
ACCOUNT = "tinyTouch"
PAIRING_SERVICE = "tinyTouch-pairing"
STATE_DIR = Path.home() / "Library" / "Application Support" / "tinyTouch"
SUSPEND_PATH = STATE_DIR / "helper-suspend"
SUSPEND_ACK_PATH = STATE_DIR / "helper-suspend-ack"
MAX_SEEN_NONCES = 256
HEARTBEAT_INTERVAL_SECONDS = 5.0
HEARTBEAT_TIMEOUT_SECONDS = 2.0
# STATUS includes three sensor probes and two UART recovery attempts, each with
# bounded mutex and transport waits. Let that command finish before reopening.
STARTUP_STATUS_TIMEOUT_SECONDS = 30.0
KEYCHAIN_RETRY_SECONDS = 0.5
MAX_WORKER_RETRY_SECONDS = 2.0
MAX_SERIAL_LINE_BYTES = 2048
# The firmware types two HID reports per key and waits typing_delay_ms (1-100,
# reported by STATUS) after each one, at least one 1 ms USB polling interval.
MAX_TYPING_DELAY_MS = 100
HID_POLL_INTERVAL_MS = 1
INPUT_SOURCE_SETTLE_SECONDS = 0.1
# Covers the device decrypting the reply and macOS draining its key event queue.
INPUT_SOURCE_RESTORE_MARGIN_SECONDS = 1.0
PARTIAL_FRAME_TIMEOUT_SECONDS = 1.0
SERIAL_READ_TIMEOUT_SECONDS = 1.0
LEASE_RECHECK_SECONDS = 0.5
# Plug and lease changes wake the manager directly; this only bounds a missed event.
IDLE_RECHECK_SECONDS = 5.0
POLLING_RECHECK_SECONDS = 1.0
MAX_PASSWORD_BYTES = 160
# The firmware waits 1.5 s for an EV2 reply when several computers are registered.
APP_LOOKUP_TIMEOUT_SECONDS = 0.5
BUNDLE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}")
MAX_EVENT_AUTHENTICATORS = 8
MAX_COUNTER = (1 << 64) - 1
MAX_SCORE = (1 << 31) - 1
REATTACHED_DEVICES: deque[str] = deque(maxlen=256)

# macOS virtual key codes for the physical keys used by TinyUSB's US ASCII map.
_MAC_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6,
    "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, " ": 49, "`": 50,
}
_US_SHIFTED = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ!@#$%^&*()_+{}|:\"<>?~",
                       "abcdefghijklmnopqrstuvwxyz1234567890-=[]\\;',./`"))

_COMMON_CRYPTO = None

_CC_ENCRYPT = 0
_CC_MODE_CTR = 4
_CC_ALGORITHM_AES = 0
_CC_NO_PADDING = 0
_CC_MODE_OPTION_CTR_BE = 0x0002


def _common_crypto():
    global _COMMON_CRYPTO
    if _COMMON_CRYPTO is not None:
        return _COMMON_CRYPTO
    library = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
    library.CCCryptorCreateWithMode.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_int, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    ]
    library.CCCryptorCreateWithMode.restype = ctypes.c_int32
    library.CCCryptorUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    library.CCCryptorUpdate.restype = ctypes.c_int32
    library.CCCryptorRelease.argtypes = [ctypes.c_void_p]
    library.CCCryptorRelease.restype = ctypes.c_int32
    _COMMON_CRYPTO = library
    return library


def normalize_serial(value: str) -> str:
    return "".join(char for char in value.upper() if char.isalnum() or char in "_.-")


def port_identity(port_name: str) -> str:
    for port in comports():
        if port.device == port_name and port.serial_number:
            identity = normalize_serial(port.serial_number)
            if identity:
                return identity
    identity = normalize_serial(Path(port_name).name)
    if not identity:
        raise RuntimeError(f'The tinyTouch port {port_name} has no stable device identity.')
    return identity


def keychain_set(password: str, device_id: str = ACCOUNT) -> None:
    set_password(SERVICE, device_id, password)


def keychain_get(device_id: str = ACCOUNT) -> bytearray:
    value = get_password_bytes(SERVICE, device_id)
    if value is None:
        raise KeyError(f"No Keychain password is stored for {device_id}.")
    return value


def fingerprint_account(device_id: str, slot: int) -> str:
    return f"{device_id}:fingerprint:{slot}"


def finger_password_account(device_id: str, finger: int) -> str:
    """Name one password shared by all four views of an enrolled finger."""
    return f"{device_id}:fingerprint:group:{finger}"


def app_password_account(device_id: str, bundle_id: str, finger: int = 0) -> str:
    """Name a password typed only while this app is frontmost (finger 0: any finger)."""
    suffix = f":finger:{finger}" if finger else ""
    return f"{device_id}:app:{bundle_id}{suffix}"


def password_accounts(device_id: str) -> list[str]:
    """List override accounts that may need Keychain access repair."""
    return [fingerprint_account(device_id, slot) for slot in range(1, 41)] + [
        finger_password_account(device_id, finger) for finger in range(1, 11)
    ] + [
        app_password_account(device_id, bundle_id, finger)
        for bundle_id, fingers in load_app_password_settings(device_id).items()
        for finger in fingers
    ]


def load_passwords(device_id: str) -> dict[int, bytearray]:
    passwords = {0: keychain_get(device_id)}
    try:
        for finger in range(1, 11):
            account = finger_password_account(device_id, finger)
            if has_password(SERVICE, account):
                # Store one item so a failed update cannot leave a finger's
                # four views using different passwords.
                value = keychain_get(account)
                first_slot = (finger - 1) * 4 + 1
                for slot in range(first_slot, first_slot + 4):
                    passwords[slot] = value
        for slot in range(1, 41):
            if slot in passwords:
                continue
            account = fingerprint_account(device_id, slot)
            if has_password(SERVICE, account):
                try:
                    passwords[slot] = keychain_get(account)
                except KeyError:
                    pass
        return passwords
    except BaseException:
        for value in passwords.values():
            value[:] = b"\x00" * len(value)
        raise


def load_app_passwords(
    device_id: str, app_passwords: dict[str, list[int]]
) -> dict[tuple[str, int], bytearray]:
    """Load app passwords keyed by (bundle ID, finger), finger 0 meaning any finger."""
    loaded: dict[tuple[str, int], bytearray] = {}
    try:
        for bundle_id, fingers in app_passwords.items():
            for finger in fingers:
                account = app_password_account(device_id, bundle_id, finger)
                if has_password(SERVICE, account):
                    try:
                        loaded[(bundle_id, finger)] = keychain_get(account)
                    except KeyError:
                        pass
        return loaded
    except BaseException:
        for value in loaded.values():
            value[:] = b"\x00" * len(value)
        raise


def settings_path(device_id: str) -> Path:
    return STATE_DIR / f"settings-{normalize_serial(device_id)}.json"


def load_settings(device_id: str) -> dict[str, str]:
    try:
        value = json.loads(settings_path(device_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return {"keyboard_layout": "auto"}
    if not isinstance(value, dict):
        return {"keyboard_layout": "auto"}
    layout = value.get("keyboard_layout", "auto")
    return {"keyboard_layout": layout if layout in ("auto", "us") else "auto"}


def load_app_password_settings(device_id: str) -> dict[str, list[int]]:
    """Read which (app, finger) passwords exist; finger 0 means any finger."""
    try:
        value = json.loads(settings_path(device_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict) or not isinstance(value.get("app_passwords"), dict):
        return {}
    value = value["app_passwords"]
    app_passwords: dict[str, list[int]] = {}
    for bundle_id, fingers in value.items():
        if not isinstance(bundle_id, str) or not BUNDLE_ID_PATTERN.fullmatch(bundle_id):
            continue
        if not isinstance(fingers, list):
            continue
        valid = sorted({finger for finger in fingers
                        if type(finger) is int and 0 <= finger <= 10})
        if valid:
            app_passwords[bundle_id] = valid
    return app_passwords


def finger_for_slot(slot: int) -> int:
    """Map a sensor template slot to its fingerprint block (four views per finger)."""
    return (slot - 1) // 4 + 1


def select_password(
    passwords: dict[int, bytes],
    app_passwords: dict[tuple[str, int], bytes],
    slot: int,
    frontmost_app: str | None,
) -> tuple[bytes | None, str]:
    """Prefer an app password for the frontmost app, then the slot override, then the default.

    Returns the password and its source: "app", "finger", or "default".
    """
    if frontmost_app is not None:
        finger = finger_for_slot(slot)
        for key in ((frontmost_app, finger), (frontmost_app, 0)):
            if app_passwords.get(key):
                return app_passwords[key], "app"
    if passwords.get(slot):
        return passwords[slot], "finger"
    return passwords.get(0), "default"


@lru_cache(maxsize=1)
def _session_libraries():
    core_graphics = ctypes.CDLL(
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    )
    core_foundation = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    core_graphics.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
    core_foundation.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    core_foundation.CFDictionaryGetValue.restype = ctypes.c_void_p
    core_foundation.CFStringCreateWithCString.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32,
    ]
    core_foundation.CFStringCreateWithCString.restype = ctypes.c_void_p
    core_foundation.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    core_foundation.CFBooleanGetValue.restype = ctypes.c_bool
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    return core_graphics, core_foundation


def _session_flag(core_foundation, session, name: bytes) -> bool | None:
    key = core_foundation.CFStringCreateWithCString(None, name, 0x08000100)
    try:
        value = core_foundation.CFDictionaryGetValue(session, key)
        return None if not value else bool(core_foundation.CFBooleanGetValue(value))
    finally:
        core_foundation.CFRelease(key)


def screen_locked() -> bool:
    """Report whether this user's session cannot be the one receiving typed keys.

    A locked screen and a fast-user-switched (off-console) session both count as
    locked, so app passwords are never chosen for another user's login window.
    """
    core_graphics, core_foundation = _session_libraries()
    session = core_graphics.CGSessionCopyCurrentDictionary()
    if not session:
        # No GUI session dictionary: treat as locked so app passwords stay unused.
        return True
    try:
        if _session_flag(core_foundation, session, b"CGSSessionScreenIsLocked"):
            return True
        return _session_flag(core_foundation, session, b"kCGSSessionOnConsoleKey") is False
    finally:
        core_foundation.CFRelease(session)


def frontmost_bundle_id() -> str | None:
    deadline = time.monotonic() + APP_LOOKUP_TIMEOUT_SECONDS
    try:
        front = subprocess.run(
            ["/usr/bin/lsappinfo", "front"],
            check=False, capture_output=True, text=True, timeout=APP_LOOKUP_TIMEOUT_SECONDS,
        ).stdout.strip()
        if not re.fullmatch(r"ASN:0x[0-9a-fA-F]+-0x[0-9a-fA-F]+:", front):
            return None
        info = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "bundleid", front],
            check=False, capture_output=True, text=True,
            timeout=max(deadline - time.monotonic(), 0.05),
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r'"?(?:CFBundleIdentifier|bundleID)"?="([^"]+)"', info)
    return match.group(1) if match else None


def frontmost_app() -> str | None:
    """Return the frontmost app's bundle ID, or None while the screen is locked."""
    try:
        if screen_locked():
            return None
    except OSError:
        return None
    return frontmost_bundle_id()


@lru_cache(maxsize=1)
def _keyboard_layout_libraries():
    hitoolbox = ctypes.CDLL(
        "/System/Library/Frameworks/Carbon.framework/Frameworks/"
        "HIToolbox.framework/HIToolbox"
    )
    core_foundation = ctypes.CDLL(
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    hitoolbox.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.restype = ctypes.c_void_p
    hitoolbox.TISCopyCurrentKeyboardInputSource.restype = ctypes.c_void_p
    hitoolbox.TISSelectInputSource.argtypes = [ctypes.c_void_p]
    hitoolbox.TISSelectInputSource.restype = ctypes.c_int32
    core_foundation.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
    core_foundation.CFBooleanGetValue.restype = ctypes.c_bool
    core_foundation.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    core_foundation.CFEqual.restype = ctypes.c_bool
    hitoolbox.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    hitoolbox.TISGetInputSourceProperty.restype = ctypes.c_void_p
    core_foundation.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
    core_foundation.CFDataGetBytePtr.restype = ctypes.c_void_p
    core_foundation.CFDataGetLength.argtypes = [ctypes.c_void_p]
    core_foundation.CFDataGetLength.restype = ctypes.c_ssize_t
    core_foundation.CFRelease.argtypes = [ctypes.c_void_p]
    translate = hitoolbox.UCKeyTranslate
    translate.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16,
                          ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint16)]
    translate.restype = ctypes.c_int32
    property_key = ctypes.c_void_p.in_dll(hitoolbox, "kTISPropertyUnicodeKeyLayoutData")
    return hitoolbox, core_foundation, property_key


def current_keyboard_output_map() -> dict[str, str]:
    hitoolbox, core_foundation, property_key = _keyboard_layout_libraries()
    source = hitoolbox.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
    if not source:
        raise RuntimeError("macOS did not provide a keyboard layout.")
    try:
        data = hitoolbox.TISGetInputSourceProperty(source, property_key)
        layout = core_foundation.CFDataGetBytePtr(data) if data else None
        if not layout:
            raise RuntimeError("The macOS keyboard layout has no Unicode key map")
        length = core_foundation.CFDataGetLength(data)
        if length <= 0:
            raise RuntimeError("The macOS keyboard layout has an empty Unicode key map")
        layout_bytes = ctypes.string_at(layout, length)
    finally:
        core_foundation.CFRelease(source)
    # Recheck the active source on every touch. Cache by its contents so layout
    # changes (including edits with the same source ID) never use a stale map.
    return _keyboard_output_map(layout_bytes).copy()


def _tis_property(hitoolbox, name: str) -> ctypes.c_void_p:
    return ctypes.c_void_p.in_dll(hitoolbox, name)


def _selected_input_source() -> int | None:
    """Return a retained reference to the input source macOS has selected now.

    TISCopyCurrentKeyboardInputSource caches the source per process and refreshes
    it only from main run loop notifications, which this helper never runs.
    """
    hitoolbox, core_foundation, _ = _keyboard_layout_libraries()
    cf = core_foundation
    cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ctypes.c_void_p
    cf.CFPreferencesAppSynchronize.argtypes = [ctypes.c_void_p]
    cf.CFPreferencesCopyAppValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    cf.CFPreferencesCopyAppValue.restype = ctypes.c_void_p
    cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
    cf.CFDictionaryCreate.restype = ctypes.c_void_p
    cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFRetain.argtypes = [ctypes.c_void_p]
    cf.CFRetain.restype = ctypes.c_void_p
    hitoolbox.TISCreateInputSourceList.argtypes = [ctypes.c_void_p, ctypes.c_bool]
    hitoolbox.TISCreateInputSourceList.restype = ctypes.c_void_p
    utf8 = 0x08000100
    owned = []
    try:
        domain = cf.CFStringCreateWithCString(None, b"com.apple.HIToolbox", utf8)
        key = cf.CFStringCreateWithCString(None, b"AppleCurrentKeyboardLayoutInputSourceID", utf8)
        owned += [domain, key]
        cf.CFPreferencesAppSynchronize(domain)
        identifier = cf.CFPreferencesCopyAppValue(key, domain)
        if not identifier:
            return hitoolbox.TISCopyCurrentKeyboardInputSource()
        owned.append(identifier)
        keys = (ctypes.c_void_p * 1)(_tis_property(hitoolbox, "kTISPropertyInputSourceID").value)
        values = (ctypes.c_void_p * 1)(identifier)
        query = cf.CFDictionaryCreate(
            None, keys, values, 1,
            ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
            ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryValueCallBacks")),
        )
        owned.append(query)
        sources = hitoolbox.TISCreateInputSourceList(query, False)
        if not sources:
            return hitoolbox.TISCopyCurrentKeyboardInputSource()
        owned.append(sources)
        if cf.CFArrayGetCount(sources) == 0:
            return hitoolbox.TISCopyCurrentKeyboardInputSource()
        return cf.CFRetain(cf.CFArrayGetValueAtIndex(sources, 0))
    finally:
        for value in owned:
            if value:
                cf.CFRelease(value)


def status_typing_delay_ms(status: dict[str, str]) -> int:
    """Return the device's typing delay, or the slowest one firmware allows."""
    try:
        delay = int(status.get("typing_delay_ms", ""))
    except ValueError:
        return MAX_TYPING_DELAY_MS
    return delay if 1 <= delay <= MAX_TYPING_DELAY_MS else MAX_TYPING_DELAY_MS


def typing_seconds(reply: str, typing_delay_ms: int) -> float:
    """Estimate how long the device takes to type the password in a PW or PW2 reply."""
    # "PW nonce iv ct mac" or "PW2 key_id nonce iv ct mac". AES-CTR keeps the
    # length, so the ciphertext shows how many keys are typed.
    fields = reply.split()
    ciphertext = fields[3] if fields[0] == "PW" else fields[4]
    keys = len(ciphertext) // 2 + 1  # plus Enter
    return keys * 2 * max(typing_delay_ms, HID_POLL_INTERVAL_MS) / 1000


class InputSourceGuard:
    """Hold a Latin input source while tinyTouch types, then restore the original.

    Key codes from the device are read through the focused app's input source, so a
    source that cannot type Latin letters would turn a Latin password into another
    script. One guard serves every device worker: a touch while a restore is pending
    extends the hold, so the original source never returns halfway through a password.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._original: int | None = None
        self._latin: int | None = None
        self._timer: threading.Timer | None = None
        self._deadline = 0.0
        self._generation = 0

    def hold(self, seconds: float) -> None:
        """Make sure a Latin source stays selected for at least `seconds` from now."""
        hitoolbox, core_foundation, _ = _keyboard_layout_libraries()
        with self._lock:
            current = _selected_input_source()
            if not current:
                return
            if self._latin is not None and core_foundation.CFEqual(current, self._latin):
                core_foundation.CFRelease(current)
                self._schedule(seconds)
                return
            # The person picked another source since tinyTouch switched: keep it.
            self._release()
            ascii_capable = _tis_property(hitoolbox, "kTISPropertyInputSourceIsASCIICapable")
            flag = hitoolbox.TISGetInputSourceProperty(current, ascii_capable)
            if flag and core_foundation.CFBooleanGetValue(flag):
                core_foundation.CFRelease(current)
                return
            latin = hitoolbox.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
            if not latin or hitoolbox.TISSelectInputSource(latin) != 0:
                core_foundation.CFRelease(current)
                if latin:
                    core_foundation.CFRelease(latin)
                raise OSError("Could not select an ASCII-capable input source.")
            self._original, self._latin = current, latin
            self._schedule(INPUT_SOURCE_SETTLE_SECONDS + seconds)
        time.sleep(INPUT_SOURCE_SETTLE_SECONDS)

    def wait(self) -> None:
        """Block until a pending restore has run, before a one-shot helper exits."""
        while True:
            with self._lock:
                timer = self._timer
            if timer is None:
                return
            timer.join()
            with self._lock:
                if self._timer is timer:
                    return

    def _schedule(self, seconds: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._generation += 1
        now = time.monotonic()
        self._deadline = max(self._deadline, now + seconds)
        self._timer = threading.Timer(self._deadline - now, self._restore, (self._generation,))
        self._timer.daemon = True
        self._timer.start()

    def _restore(self, generation: int) -> None:
        try:
            hitoolbox, core_foundation, _ = _keyboard_layout_libraries()
            with self._lock:
                if generation != self._generation or self._latin is None:
                    return
                current = _selected_input_source()
                try:
                    # Leave a source the person picked while tinyTouch was typing.
                    if current and core_foundation.CFEqual(current, self._latin):
                        hitoolbox.TISSelectInputSource(self._original)
                finally:
                    if current:
                        core_foundation.CFRelease(current)
                    self._release()
        except Exception as exc:
            diagnostic("keyboard.input_source_restore_failed", level="warning",
                       error=type(exc).__name__)

    def _release(self) -> None:
        if self._latin is None:
            return
        _, core_foundation, _ = _keyboard_layout_libraries()
        if self._timer is not None and self._timer is not threading.current_thread():
            self._timer.cancel()
        self._timer = None
        self._deadline = 0.0
        for source in (self._original, self._latin):
            if source:
                core_foundation.CFRelease(source)
        self._original = self._latin = None


INPUT_SOURCE_GUARD = InputSourceGuard()


@lru_cache(maxsize=8)
def _keyboard_output_map(layout_bytes: bytes) -> dict[str, str]:
    hitoolbox, _, _ = _keyboard_layout_libraries()
    layout = ctypes.create_string_buffer(layout_bytes)
    output_map: dict[str, str] = {}
    keys: dict[str, tuple[int, int]] = {}
    for wire in (chr(value) for value in range(32, 127)):
        base = _US_SHIFTED.get(wire, wire)
        keycode = _MAC_KEYCODES.get(base.lower())
        if keycode is None:
            continue
        modifiers = 2 if wire in _US_SHIFTED else 0  # Carbon shiftKey >> 8
        keys[wire] = (keycode, modifiers)

    def translate(wire: str, state: int = 0) -> tuple[str, int]:
        keycode, modifiers = keys[wire]
        dead_key = ctypes.c_uint32(state)
        actual = ctypes.c_uint32(0)
        chars = (ctypes.c_uint16 * 4)()
        # Keep dead-key state: suppressing it predicts characters the physical
        # key does not type until a second key completes the sequence.
        status = hitoolbox.UCKeyTranslate(layout, keycode, 0, modifiers, 0, 0,
                                        ctypes.byref(dead_key), len(chars),
                                        ctypes.byref(actual), chars)
        if status != 0 or actual.value > len(chars):
            return "", 0
        raw = b"".join(chars[index].to_bytes(2, "little")
                       for index in range(actual.value))
        try:
            return raw.decode("utf-16-le"), dead_key.value
        except UnicodeError:
            return "", 0

    neutral = {wire: translate(wire) for wire in keys}
    idle_states = {0: True}

    def is_idle(state: int) -> bool:
        if state not in idle_states:
            # The state is opaque and can retain metadata after composition.
            # A completed sequence makes subsequent keys behave as they do
            # with no pending accent. Do not infer this from state bits.
            idle_states[state] = all(
                translate(wire, state)[0] == output[0]
                for wire, output in neutral.items()
            )
        return idle_states[state]

    dead_keys: dict[str, int] = {}
    for wire, (text, state) in neutral.items():
        if len(text) == 1 and is_idle(state):
            output_map.setdefault(text, wire)
        elif not text and state:
            dead_keys[wire] = state
    for first, state in dead_keys.items():
        for second in keys:
            text, remaining = translate(second, state)
            if len(text) == 1 and is_idle(remaining):
                output_map.setdefault(text, first + second)
    return output_map


def translate_password(password: bytes, output_map: dict[str, str] | None) -> bytes:
    text = password.decode("utf-8")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("Passwords cannot contain control characters.")
    if output_map is None:
        result = text.encode("ascii")
    else:
        try:
            result = "".join(output_map[char] for char in text).encode("ascii")
        except KeyError as exc:
            raise ValueError(
                f'Character {exc.args[0]!r} is not available in this keyboard layout.'
            ) from exc
    if len(result) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Password exceeds {MAX_PASSWORD_BYTES} typed characters.")
    return result


def parse_pairing_key(key_hex: str) -> bytes:
    try:
        key = bytes.fromhex(key_hex.strip())
    except ValueError as exc:
        raise SystemExit("Use a pairing key of 64 hex characters.") from exc
    if len(key) != 32:
        raise SystemExit("Use a pairing key of exactly 32 bytes, represented by 64 hex characters.")
    return key


def pairing_keychain_set(key_hex: str, device_id: str) -> None:
    key = parse_pairing_key(key_hex)
    set_password(PAIRING_SERVICE, device_id, key.hex())


def pairing_keychain_get(device_id: str) -> bytearray:
    value = get_password_bytes(PAIRING_SERVICE, device_id)
    if value is None:
        raise KeyError(f'No Keychain pairing key is stored for {device_id}.')
    try:
        return bytearray(parse_pairing_key(value.decode("ascii")))
    finally:
        value[:] = b"\x00" * len(value)


def mac_hex(pairing_key: bytes, message: str) -> str:
    return hmac.new(pairing_key, message.encode("ascii"), hashlib.sha256).hexdigest()


def session_key(pairing_key: bytes, nonce_hex: str) -> bytes:
    return hmac.new(pairing_key, f"SESSION|{nonce_hex}".encode("ascii"), hashlib.sha256).digest()


def aes_ctr_crypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if len(key) not in {16, 24, 32} or len(iv) != 16:
        raise ValueError("AES-CTR requires a 16, 24, or 32-byte key and a 16-byte IV.")
    try:
        common_crypto = _common_crypto()
    except OSError:
        # Test/development portability. Production macOS uses CommonCrypto and
        # does not need an additional crypto dependency.
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError as exc:
            raise RuntimeError("The AES-CTR backend is unavailable.") from exc
        cipher = Cipher(algorithms.AES(key), modes.CTR(iv))
        encryptor = cipher.encryptor()
        return encryptor.update(data) + encryptor.finalize()

    cryptor = ctypes.c_void_p()
    key_buffer = ctypes.create_string_buffer(key, len(key))
    iv_buffer = ctypes.create_string_buffer(iv, len(iv))
    status = common_crypto.CCCryptorCreateWithMode(
        _CC_ENCRYPT,
        _CC_MODE_CTR,
        _CC_ALGORITHM_AES,
        _CC_NO_PADDING,
        iv_buffer,
        key_buffer,
        len(key),
        None,
        0,
        0,
        _CC_MODE_OPTION_CTR_BE,
        ctypes.byref(cryptor),
    )
    if status != 0:
        raise RuntimeError(f'CommonCrypto could not create an AES-CTR context. Status: {status}.')
    try:
        if not data:
            return b""
        if isinstance(data, bytearray):
            input_buffer = (ctypes.c_ubyte * len(data)).from_buffer(data)
        else:
            input_buffer = ctypes.create_string_buffer(data, len(data))
        output_buffer = ctypes.create_string_buffer(len(data))
        moved = ctypes.c_size_t()
        status = common_crypto.CCCryptorUpdate(
            cryptor,
            input_buffer,
            len(data),
            output_buffer,
            len(data),
            ctypes.byref(moved),
        )
        if status != 0 or moved.value != len(data):
            raise RuntimeError(f"CommonCrypto AES-CTR failed. Status: {status}.")
        return output_buffer.raw[:moved.value]
    finally:
        common_crypto.CCCryptorRelease(cryptor)


def encrypt_password(pairing_key: bytes, nonce_hex: str, password: bytes) -> tuple[str, str]:
    iv = os.urandom(16)
    ciphertext = aes_ctr_crypt(session_key(pairing_key, nonce_hex), iv, password)
    return iv.hex(), ciphertext.hex()


def state_path(device_id: str) -> Path:
    suffix = normalize_serial(device_id)
    if not suffix:
        raise ValueError("A stable device identity is required for tinyTouch.")
    return STATE_DIR / f"state-{suffix}.json"


def load_state(device_id: str) -> dict:
    path = state_path(device_id)
    try:
        with path.open("r", encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return {"seen_nonces": []}
    except (OSError, json.JSONDecodeError):
        return {"seen_nonces": []}
    seen = state.get("seen_nonces", [])
    if not isinstance(seen, list):
        seen = []
    return {"seen_nonces": [str(item).lower() for item in seen[-MAX_SEEN_NONCES:]]}


def save_state(state: dict, device_id: str) -> None:
    atomic_write_json(state_path(device_id), state)


def remember_nonce(state: dict, nonce: str, device_id: str) -> None:
    seen_nonces = state.setdefault("seen_nonces", [])
    seen_nonces.append(nonce.lower())
    state["seen_nonces"] = seen_nonces[-MAX_SEEN_NONCES:]
    save_state(state, device_id)


def valid_hex(value: str, byte_len: int) -> bool:
    if len(value) != byte_len * 2:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


class AuthenticatedEvent(NamedTuple):
    version: int
    nonce: str
    counter: int
    slot: int
    score: int
    authenticator: str
    key_id: str | None


def parse_event(line: str, pairing_key: bytes) -> AuthenticatedEvent | None:
    """Parse and authenticate one HID event frame."""
    if not isinstance(line, str) or len(line.encode("utf-8", "replace")) > MAX_SERIAL_LINE_BYTES:
        return None
    parts = line.strip().split()
    if not parts or parts[0] not in {"EV", "EV2"}:
        return None
    version = 1 if parts[0] == "EV" else 2
    if version == 1 and len(parts) != 6:
        return None
    if version == 2 and not 6 <= len(parts) <= 5 + MAX_EVENT_AUTHENTICATORS:
        return None
    nonce, counter_text, slot_text, score_text = parts[1:5]
    if not valid_hex(nonce, 16):
        diagnostic("protocol.event_rejected", level="warning", reason="invalid_nonce")
        return None
    if not all(re.fullmatch(r"[0-9]+", item) for item in (counter_text, slot_text, score_text)):
        return None
    counter, slot, score = map(int, (counter_text, slot_text, score_text))
    if not 0 <= counter <= MAX_COUNTER or slot not in range(1, 41) or not 0 <= score <= MAX_SCORE:
        return None

    key_id: str | None = None
    if version == 1:
        authenticator = parts[5].lower()
        material = f"EV|{nonce}|{counter_text}|{slot_text}|{score_text}"
    else:
        key_id = hashlib.sha256(pairing_key).hexdigest()[:16]
        authenticators: dict[str, str] = {}
        for value in parts[5:]:
            match = re.fullmatch(r"([0-9A-Fa-f]{16}):([0-9A-Fa-f]{64})", value)
            if match is None or match.group(1).lower() in authenticators:
                return None
            authenticators[match.group(1).lower()] = match.group(2).lower()
        authenticator = authenticators.get(key_id, "")
        material = f"EV2|{key_id}|{nonce}|{counter_text}|{slot_text}|{score_text}"
    if not valid_hex(authenticator, 32):
        return None
    expected = mac_hex(pairing_key, material)
    if not hmac.compare_digest(expected, authenticator):
        diagnostic("protocol.event_rejected", level="warning", reason="invalid_mac")
        return None
    return AuthenticatedEvent(version, nonce, counter, slot, score, authenticator, key_id)


def handle_event(
    line: str,
    password: bytes | dict[int, bytes],
    pairing_key: bytes,
    state: dict | None = None,
    persist_state: bool = True,
    record_nonce: bool = True,
    device_id: str | None = None,
    keyboard_map: dict[str, str] | None = None,
    app_passwords: dict[tuple[str, int], bytes] | None = None,
    frontmost_app_lookup=None,
) -> str | None:
    event = parse_event(line, pairing_key)
    if event is None:
        return None
    nonce = event.nonce
    key_id = event.key_id
    fingerprint_slot = event.slot
    if state is not None:
        seen_nonces = state.setdefault("seen_nonces", [])
        if nonce.lower() in seen_nonces:
            diagnostic("protocol.event_rejected", level="warning", reason="replayed_nonce")
            return None
    if isinstance(password, dict):
        current_app = (frontmost_app_lookup()
                       if app_passwords and frontmost_app_lookup is not None else None)
        selected_password, source = select_password(
            password, app_passwords or {}, fingerprint_slot, current_app
        )
        if app_passwords:
            diagnostic(
                "protocol.password_selected",
                fingerprint_slot=fingerprint_slot,
                frontmost_app=current_app,
                source=source,
            )
    else:
        selected_password = password
    if not selected_password:
        diagnostic(
            "protocol.event_rejected",
            level="warning",
            reason="password_missing",
            fingerprint_slot=fingerprint_slot,
        )
        return None
    try:
        wire_password = translate_password(selected_password, keyboard_map)
    except (UnicodeError, ValueError):
        diagnostic(
            "protocol.event_rejected",
            level="warning",
            reason="keyboard_layout_unrepresentable",
        )
        return None
    iv_hex, ct_hex = encrypt_password(pairing_key, nonce, wire_password)
    if key_id is None:
        reply_material = f"PW|{nonce}|{iv_hex}|{ct_hex}"
        reply = f"PW {nonce} {iv_hex} {ct_hex}"
    else:
        reply_material = f"PW2|{key_id}|{nonce}|{iv_hex}|{ct_hex}"
        reply = f"PW2 {key_id} {nonce} {iv_hex} {ct_hex}"
    reply_mac = mac_hex(pairing_key, reply_material)
    if state is not None and record_nonce:
        seen_nonces.append(nonce.lower())
        state["seen_nonces"] = seen_nonces[-MAX_SEEN_NONCES:]
        if persist_state:
            save_state(state, device_id)
    return f"{reply} {reply_mac}\n"


def resynchronize_event(line: str, device_id: str = "") -> str:
    """Recover the trailing event when a truncated one is glued to its front.

    A USB suspend can cut the device's write off mid-event. Those bytes carry no
    newline, so when the bus resumes they flush together with the next event and
    arrive as one line: ``EV <partial>EV <nonce> <counter> ...``. That parses as too
    many fields and is discarded, losing a second real touch on top of the one already
    lost. Everything before the last event marker is unrecoverable, so drop it and keep
    the intact event behind it.
    """
    markers = [line.rfind("EV "), line.rfind("EV2 ")]
    marker = max(markers)
    if marker <= 0:
        return line
    diagnostic(
        "protocol.truncated_prefix_discarded",
        level="warning",
        device_id=device_id,
        offset=marker,
    )
    return line[marker:]


def open_serial(port: str) -> serial.Serial:
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = 115200
    ser.timeout = SERIAL_READ_TIMEOUT_SECONDS
    ser.write_timeout = 2
    try:
        ser.dtr = True
        ser.rts = False
    except (OSError, serial.SerialException):
        pass
    try:
        ser.open()
        claim_serial_port(ser)
        try:
            ser.dtr = True
            ser.rts = False
        except (OSError, serial.SerialException):
            pass
        # Discard boot diagnostics and partial commands from the previous session.
        ser.reset_input_buffer()
        ser.reset_output_buffer()
    except BaseException:
        ser.close()
        raise
    return ser


def split_serial_lines(buffer: bytes, chunk: bytes) -> tuple[list[bytes], bytes]:
    parts = (buffer + chunk).split(b"\n")
    lines, remainder = parts[:-1], parts[-1]
    if len(remainder) > MAX_SERIAL_LINE_BYTES:
        remainder = b""
    return lines, remainder


def require_startup_status(
    ser: serial.Serial,
    device_id: str,
    port: str,
    *,
    decoder: SerialFrameDecoder | None = None,
    stop_event: threading.Event | None = None,
    status: dict[str, str] | None = None,
) -> list[bytes] | None:
    """Probe HID readiness and retain events; return None when draining.

    When `status` is given, it receives the key=value fields of the STATUS reply.
    """
    decoder = decoder if decoder is not None else SerialFrameDecoder(MAX_SERIAL_LINE_BYTES)
    pending: deque[bytes] = deque(maxlen=MAX_SEEN_NONCES)
    if stop_event is not None and stop_event.is_set():
        return None
    # Serial.write uses write_timeout. flush waits in tcdrain without a deadline
    # and can prevent a disconnected worker from releasing its port.
    ser.write(b"STATUS\n")
    deadline = time.monotonic() + STARTUP_STATUS_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        chunk = read_available(ser)
        if not chunk:
            continue
        status_received = False
        for raw in decoder.feed(chunk):
            try:
                line = raw.decode("ascii").strip()
            except UnicodeDecodeError:
                continue
            if line.startswith("OK STATUS "):
                status_received = True
                if status is not None:
                    status.update(
                        field.split("=", 1) for field in line.split()[2:] if "=" in field
                    )
            else:
                line = resynchronize_event(line, device_id)
                if re.match(r"EV[0-9]* ", line):
                    pending.append(line.encode("ascii"))
        if status_received:
            return list(pending)
    diagnostic("worker.startup_status_failed", level="warning", device_id=device_id, port=port)
    raise serial.SerialException(f'tinyTouch did not respond to STATUS on {port}.')


def serve_port(
    port: str,
    once: bool = False,
    stop_event: threading.Event | None = None,
    device_id: str | None = None,
) -> None:
    device_id = normalize_serial(device_id or "") or port_identity(port)
    password: dict[int, bytearray] = {}
    app_passwords: dict[tuple[str, int], bytearray] = {}
    pairing_key = bytearray()
    last_port_check = 0.0
    heartbeat_sent_at: float | None = None
    decoder = SerialFrameDecoder(MAX_SERIAL_LINE_BYTES)
    try:
        password = load_passwords(device_id)
        pairing_key = pairing_keychain_get(device_id)
        state = load_state(device_id)
        settings = load_settings(device_id)
        app_passwords = load_app_passwords(device_id, load_app_password_settings(device_id))
        with open_serial(port) as ser, interruptible(ser, stop_event):
            status: dict[str, str] = {}
            pending_frames = require_startup_status(
                ser, device_id, port, decoder=decoder, stop_event=stop_event, status=status
            )
            # The CLI changes device settings only while this worker is disconnected,
            # so the delay stays current until the next STATUS.
            typing_delay_ms = status_typing_delay_ms(status)
            if pending_frames is None or (stop_event is not None and stop_event.is_set()):
                return
            last_heartbeat = time.monotonic()
            partial_started_at = last_heartbeat if decoder.buffer else None
            if device_id not in REATTACHED_DEVICES:
                # A new login creates a new helper process. Ask the firmware to
                # re-enumerate once so macOS rebuilds stale CDC and HID endpoints.
                REATTACHED_DEVICES.append(device_id)
                ser.write(b"USB RECONNECT\n")
                diagnostic("worker.usb_reattach_requested", device_id=device_id, port=port)
                raise serial.SerialException("USB reattach requested")
            diagnostic("worker.connected", device_id=device_id, port=port)
            while True:
                if stop_event is not None and stop_event.is_set():
                    diagnostic("worker.drained", device_id=device_id, port=port)
                    return
                chunk = b"" if pending_frames else read_available(ser)
                now = time.monotonic()
                # Check discovery even when stale descriptors keep yielding bytes.
                # A manager-owned worker is stopped by the manager's discovery instead.
                if stop_event is None and now - last_port_check >= 1.0:
                    last_port_check = now
                    if port not in device_ports():
                        raise serial.SerialException(f"serial device disappeared: {port}")
                if partial_started_at is not None and now - partial_started_at >= PARTIAL_FRAME_TIMEOUT_SECONDS:
                    if decoder.discard_partial():
                        diagnostic(
                            "protocol.partial_frame_expired",
                            level="warning",
                            device_id=device_id,
                        )
                    partial_started_at = None
                frames = pending_frames or decoder.feed(chunk)
                pending_frames = []
                if not decoder.buffer:
                    partial_started_at = None
                elif frames or partial_started_at is None:
                    partial_started_at = now
                for raw in frames:
                    try:
                        line = raw.decode("ascii").strip()
                    except UnicodeDecodeError:
                        diagnostic(
                            "protocol.frame_rejected",
                            level="warning",
                            device_id=device_id,
                            reason="non_ascii",
                        )
                        continue
                    if re.fullmatch(r"PONG(?: [0-9]+)?", line):
                        if heartbeat_sent_at is not None:
                            heartbeat_sent_at = None
                            last_heartbeat = now
                        continue
                    line = resynchronize_event(line, device_id)
                    version = re.match(r"(EV[0-9]+) ", line)
                    if version is not None and version[1] != "EV2":
                        diagnostic(
                            "protocol.frame_rejected",
                            level="warning",
                            device_id=device_id,
                            reason="unsupported_event_version",
                            version=version[1],
                        )
                        continue
                    if not (line.startswith("EV ") or line.startswith("EV2 ")):
                        continue
                    keyboard_map = (current_keyboard_output_map()
                                    if settings["keyboard_layout"] == "auto" else None)
                    reply = handle_event(line, password, pairing_key, state,
                                         device_id=device_id, keyboard_map=keyboard_map,
                                         record_nonce=False, app_passwords=app_passwords,
                                         frontmost_app_lookup=frontmost_app)
                    if reply:
                        try:
                            INPUT_SOURCE_GUARD.hold(
                                typing_seconds(reply, typing_delay_ms)
                                + INPUT_SOURCE_RESTORE_MARGIN_SECONDS
                            )
                        except Exception as exc:
                            # Typing in the current source beats not typing at all.
                            diagnostic("keyboard.input_source_switch_failed", level="warning",
                                       error=type(exc).__name__)
                        ser.write(reply.encode("ascii"))
                        remember_nonce(state, line.split()[1], device_id)
                        diagnostic(
                            "protocol.password_delivered",
                            device_id=device_id,
                            fingerprint_slot=int(line.split()[3]),
                        )
                        if once:
                            INPUT_SOURCE_GUARD.wait()
                            return
                # Only a complete PONG acknowledges PING. Diagnostics, malformed
                # frames, and fingerprint events cannot hide a stuck console.
                if heartbeat_sent_at is not None:
                    if now - heartbeat_sent_at >= HEARTBEAT_TIMEOUT_SECONDS:
                        raise serial.SerialException(
                            f'The serial device stopped responding to PING. Port: {port}.'
                        )
                elif now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    ser.write(b"PING\n")
                    heartbeat_sent_at = time.monotonic()
    finally:
        for value in password.values():
            value[:] = b"\x00" * len(value)
        for value in app_passwords.values():
            value[:] = b"\x00" * len(value)
        pairing_key[:] = b"\x00" * len(pairing_key)


class StopSignal(threading.Event):
    """A stop request that also interrupts a blocking serial read."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._serial: serial.Serial | None = None

    def attach(self, ser: serial.Serial | None) -> None:
        with self._lock:
            self._serial = ser
            if ser is not None and self.is_set():
                self._cancel(ser)

    def set(self) -> None:
        super().set()
        # Cancel under the lock so attach(None), and the close that follows it,
        # cannot run between reading the port and writing its abort pipe. A
        # closed pipe's descriptor number can be reused by another file.
        with self._lock:
            if self._serial is not None:
                self._cancel(self._serial)

    @staticmethod
    def _cancel(ser: serial.Serial) -> None:
        try:
            ser.cancel_read()
        except (AttributeError, OSError, serial.SerialException):
            pass


@contextmanager
def interruptible(ser: serial.Serial, stop_event: threading.Event | None):
    attach = getattr(stop_event, "attach", None)
    if attach is None:
        yield
        return
    attach(ser)
    try:
        yield
    finally:
        attach(None)


class DeviceEndpoint(NamedTuple):
    device_id: str
    port: str
    location: str


def device_endpoints() -> list[DeviceEndpoint]:
    endpoints: list[DeviceEndpoint] = []
    for item in comports():
        if not (
            item.vid == 0x303A
            and item.pid == 0x4001
            and isinstance(item.serial_number, str)
            and re.fullmatch(r"TT-[0-9A-Fa-f]{12}", item.serial_number)
        ):
            continue
        endpoints.append(
            DeviceEndpoint(
                normalize_serial(item.serial_number),
                item.device,
                item.location if isinstance(item.location, str) else "",
            )
        )
    return sorted(endpoints, key=lambda endpoint: (endpoint.device_id, endpoint.port))


def device_ports() -> list[str]:
    return [endpoint.port for endpoint in device_endpoints()]


def credentials_exist(device_id: str) -> bool:
    return all(
        has_password(service, device_id) for service in (PAIRING_SERVICE, SERVICE)
    )


def connected_device_ids() -> set[str]:
    """List attached devices without opening their serial ports."""
    return {endpoint.device_id for endpoint in device_endpoints()}


def known_device_ids() -> set[str]:
    """List attached devices and identities saved by the helper."""
    device_ids = connected_device_ids()
    for prefix in ("state-", "settings-"):
        for path in STATE_DIR.glob(f"{prefix}TT-*.json"):
            device_id = path.stem[len(prefix) :]
            if re.fullmatch(r"TT-[0-9A-Fa-f]{12}", device_id):
                device_ids.add(normalize_serial(device_id))
    return device_ids


def check_credentials(*, include_saved: bool = False) -> None:
    """Check unattended access without opening a device or typing a password."""
    device_ids = known_device_ids() if include_saved else connected_device_ids()
    for device_id in sorted(device_ids):
        if not credentials_exist(device_id):
            continue
        passwords: dict[int, bytearray] = {}
        pairing_key = bytearray()
        try:
            passwords = load_passwords(device_id)
            pairing_key = pairing_keychain_get(device_id)
            if len(pairing_key) != 32:
                raise ValueError("The saved pairing key has an invalid length")
        finally:
            for password in passwords.values():
                password[:] = b"\x00" * len(password)
            pairing_key[:] = b"\x00" * len(pairing_key)


class Worker:
    def __init__(self, endpoint: DeviceEndpoint, on_exit: Callable[[], None] | None = None):
        self.endpoint = endpoint
        self.on_exit = on_exit
        self.stop_event = StopSignal()
        # Set before on_exit runs, while the thread is still technically alive.
        self.exited = threading.Event()
        self.error: BaseException | None = None
        self.planned_stop = False
        self.phase = WorkerPhase.CREATED
        self.started_at: float | None = None
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"tinyTouch-{endpoint.device_id}",
        )

    def _run(self) -> None:
        try:
            serve_port(
                self.endpoint.port,
                stop_event=self.stop_event,
                device_id=self.endpoint.device_id,
            )
        except Exception as exc:
            # Tracebacks retain worker frames, serial objects, and password maps.
            exc.__traceback__ = None
            exc.__context__ = None
            exc.__cause__ = None
            self.error = exc
            self.phase = WorkerPhase.FAILED
        else:
            self.phase = WorkerPhase.STOPPED
        finally:
            self.exited.set()
            if self.on_exit is not None:
                self.on_exit()

    def start(self) -> None:
        self.phase = WorkerPhase.RUNNING
        self.started_at = time.monotonic()
        self.thread.start()

    def stop(self) -> None:
        self.planned_stop = True
        self.phase = WorkerPhase.DRAINING
        self.stop_event.set()


def worker_finished(worker: Worker) -> bool:
    """Return whether a worker has left serve_port, even if its thread is still unwinding.

    on_exit wakes the manager from inside the worker thread, so is_alive() can
    still be true when the manager looks. Treating that as running would leave
    the exit unnoticed until the next recheck, up to IDLE_RECHECK_SECONDS later.
    """
    return worker.exited.is_set() or not worker.thread.is_alive()


class WorkerPhase(Enum):
    CREATED = "created"
    RUNNING = "running"
    DRAINING = "draining"
    STOPPED = "stopped"
    FAILED = "failed"


class ManagerPhase(Enum):
    STARTING = "starting"
    RUNNING = "running"
    DRAINING = "draining"
    SUSPENDED = "suspended"


def run_manager() -> None:
    workers: dict[str, Worker] = {}
    try:
        _manage_workers(workers)
    finally:
        # Drain old workers before the caller restarts discovery after an error.
        for worker in workers.values():
            worker.stop()
        for worker in workers.values():
            if worker.thread.ident is not None:
                worker.thread.join()


@lru_cache(maxsize=1)
def manager_wakeups() -> tuple[ChangeWaiter, object | None]:
    """Create the process-wide waiter and the port watcher that keeps waking it."""
    waiter = ChangeWaiter(STATE_DIR)
    port_watcher = watch_serial_ports(waiter.wake)
    if port_watcher is None:
        diagnostic("manager.port_watch_unavailable", level="warning")
    return waiter, port_watcher


def _manage_workers(workers: dict[str, Worker]) -> None:
    waiter, port_watcher = manager_wakeups()
    idle_recheck = IDLE_RECHECK_SECONDS if port_watcher is not None else POLLING_RECHECK_SECONDS
    failures: dict[str, int] = {}
    retry_after: dict[str, float] = {}
    previous_endpoints: dict[str, DeviceEndpoint] = {}
    backoff = BackoffPolicy(initial=0.25, maximum=MAX_WORKER_RETRY_SECONDS)
    lease_observer = LeaseObserver(SUSPEND_PATH, SUSPEND_ACK_PATH)
    active_lease_nonce: str | None = None
    phase = ManagerPhase.STARTING

    def transition(target: ManagerPhase, reason: str) -> None:
        nonlocal phase
        if phase == target:
            return
        diagnostic(
            "manager.transition",
            previous=phase.value,
            current=target.value,
            reason=reason,
        )
        phase = target

    diagnostic("manager.started", pid=os.getpid(), phase=phase.value)
    transition(ManagerPhase.RUNNING, "startup_complete")
    while True:
        now = time.monotonic()
        lease = lease_observer.active()
        if lease is not None:
            if workers:
                transition(ManagerPhase.DRAINING, "foreground_lease")
            for worker in workers.values():
                worker.stop()
            for device_id, worker in list(workers.items()):
                if worker_finished(worker):
                    worker.thread.join()
                    del workers[device_id]
            if not workers:
                if active_lease_nonce != lease.nonce:
                    lease_observer.acknowledge(lease)
                    diagnostic("manager.suspended", owner_pid=lease.pid)
                    active_lease_nonce = lease.nonce
                transition(ManagerPhase.SUSPENDED, "workers_drained")
            # Worker exits and lease file changes wake this early; the timeout
            # notices a lease owner that exited without releasing it.
            waiter.wait(LEASE_RECHECK_SECONDS)
            continue
        if active_lease_nonce is not None:
            diagnostic("manager.resumed")
            active_lease_nonce = None
            # Foreground commands may have repaired credentials or changed mode.
            failures.clear()
            retry_after.clear()
        transition(ManagerPhase.RUNNING, "lease_released")

        endpoints = {endpoint.device_id: endpoint for endpoint in device_endpoints()}
        for device_id, endpoint in endpoints.items():
            if endpoint != previous_endpoints.get(device_id):
                # A new USB endpoint can recover before the old retry is due.
                failures.pop(device_id, None)
                retry_after.pop(device_id, None)
        previous_endpoints = endpoints
        for device_id in failures.keys() | retry_after.keys():
            if device_id not in endpoints and device_id not in workers:
                failures.pop(device_id, None)
                retry_after.pop(device_id, None)
        for device_id, worker in list(workers.items()):
            current = endpoints.get(device_id)
            if current != worker.endpoint:
                worker.stop()
            if not worker_finished(worker):
                continue
            worker.thread.join()
            del workers[device_id]
            if worker.planned_stop:
                failures.pop(device_id, None)
                retry_after[device_id] = now
                continue
            if worker.started_at is not None and now - worker.started_at >= 30:
                failures[device_id] = 0
            failures[device_id] = failures.get(device_id, 0) + 1
            delay = backoff.delay(failures[device_id])
            retry_after[device_id] = now + delay
            diagnostic(
                "worker.failed",
                level="warning",
                device_id=device_id,
                error_type=type(worker.error).__name__ if worker.error else "unexpected_exit",
                keychain_operation=(
                    worker.error.args[0].split()[1]
                    if isinstance(worker.error, KeychainError) and worker.error.args
                    else None
                ),
                keychain_status=(
                    worker.error.status if isinstance(worker.error, KeychainError) else None
                ),
                keychain_status_name=(
                    worker.error.status_name if isinstance(worker.error, KeychainError) else None
                ),
                retry_seconds=round(delay, 3),
            )

        for device_id, endpoint in endpoints.items():
            if device_id in workers or now < retry_after.get(device_id, 0.0):
                continue
            try:
                configured = credentials_exist(device_id)
            except KeychainError as exc:
                failures[device_id] = failures.get(device_id, 0) + 1
                delay = backoff.delay(failures[device_id])
                retry_after[device_id] = now + delay
                diagnostic(
                    "keychain.unavailable",
                    level="warning",
                    device_id=device_id,
                    status=getattr(exc, "status", None),
                    retry_seconds=round(delay, 3),
                )
                continue
            if not configured:
                diagnostic("worker.credentials_missing", level="warning", device_id=device_id)
                # The login Keychain can briefly report no items while macOS
                # finishes opening the user's session. Check again promptly.
                retry_after[device_id] = now + KEYCHAIN_RETRY_SECONDS
                continue
            worker = Worker(endpoint, on_exit=waiter.wake)
            workers[device_id] = worker
            worker.start()
            retry_after.pop(device_id, None)
            diagnostic("worker.started", device_id=device_id, port=endpoint.port)
        timeout = idle_recheck
        for device_id, due in retry_after.items():
            if device_id in endpoints and device_id not in workers:
                timeout = min(timeout, max(0.0, due - now))
        waiter.wait(timeout)


def run(port: str | None, once: bool) -> None:
    if port:
        while True:
            try:
                serve_port(port, once)
                return
            except (OSError, serial.SerialException, subprocess.CalledProcessError) as exc:
                diagnostic(
                    "worker.reconnect",
                    level="warning",
                    error_type=type(exc).__name__,
                )
                time.sleep(1)
    if once:
        raise SystemExit("When multiple-device mode is active, --once requires --port.")
    run_manager()


def wait_for_cli_suspension() -> None:
    """Compatibility entry point; manager now observes leases continuously."""
    observer = LeaseObserver(SUSPEND_PATH, SUSPEND_ACK_PATH)
    while True:
        record = observer.active()
        if record is None:
            return
        observer.acknowledge(record)
        time.sleep(0.2)


def self_test(device_id: str) -> None:
    password = keychain_get(device_id)
    pairing_key = pairing_keychain_get(device_id)
    nonce = "00" * 16
    event_mac = mac_hex(pairing_key, f"EV|{nonce}|1|1|123")
    reply = handle_event(
        f"EV {nonce} 1 1 123 {event_mac}",
        password,
        pairing_key,
        {"seen_nonces": []},
        persist_state=False,
        device_id=device_id,
    )
    assert reply is not None
    parts = reply.split()
    assert parts[0] == "PW"
    assert hmac.compare_digest(parts[4], mac_hex(pairing_key, f"PW|{parts[1]}|{parts[2]}|{parts[3]}"))
    key_id = hashlib.sha256(pairing_key).hexdigest()[:16]
    event_mac = mac_hex(pairing_key, f"EV2|{key_id}|{nonce}|2|1|123")
    reply = handle_event(
        f"EV2 {nonce} 2 1 123 deadbeefdeadbeef:{'00' * 32} {key_id}:{event_mac}",
        password,
        pairing_key,
        {"seen_nonces": []},
        persist_state=False,
        device_id=device_id,
    )
    assert reply is not None
    parts = reply.split()
    assert parts[0] == "PW2" and parts[1] == key_id
    assert hmac.compare_digest(
        parts[5], mac_hex(pairing_key, f"PW2|{parts[1]}|{parts[2]}|{parts[3]}|{parts[4]}")
    )
    print("self-test ok")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port")
    parser.add_argument("--device-id", required=False)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--check-credentials", action="store_true")
    parser.add_argument("--include-saved", action="store_true")
    args = parser.parse_args()

    set_background_mode()
    if args.check_credentials:
        try:
            check_credentials(include_saved=args.include_saved)
        except Exception as exc:
            # Never include credential values or arbitrary exception messages.
            diagnostic(
                "credentials.failed", level="error", error_type=type(exc).__name__
            )
            access_denied = isinstance(exc, KeychainError) and exc.status in {
                -25293,
                -25308,
                -25315,
                -25320,
            }
            raise SystemExit(1 if access_denied else 2) from None
        return
    if args.self_test:
        if not args.device_id:
            raise SystemExit("--device-id is required for --self-test")
        self_test(args.device_id)
        return
    failures = 0
    backoff = BackoffPolicy(initial=0.25, maximum=30.0)
    while True:
        try:
            wait_for_cli_suspension()
            run(args.port, args.once)
            return
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            failures += 1
            delay = backoff.delay(failures)
            diagnostic(
                "manager.restart",
                level="error",
                error_type=type(exc).__name__,
                retry_seconds=round(delay, 3),
            )
            time.sleep(delay)


if __name__ == "__main__":
    main()

"""
motion_switcher.py
==================
Motion-triggered window switcher for Windows.
Only alerts when motion appears inside the ALERT_ZONE.
No automatic gaming tab switching - you switch manually, then it detects.
"""

from __future__ import annotations

import sys
import time
import ctypes
import traceback
from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np
import win32gui
import win32con
import win32api
import win32process

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
CAMERA_INDEX: int = 0
CAMERA_W: int = 640
CAMERA_H: int = 480
FPS_SMOOTHING: float = 0.9

ALERT_ZONE: tuple[float, float, float, float] = (0.0, 0.7, 1.0, 1.0)

MIN_CONTOUR_AREA: int = 300
MORPH_KERNEL: tuple[int, int] = (3, 3)
MOTION_PIXELS_TRIGGER: int = 200
MOTION_PIXELS_CLEAR: int = 50

SWITCH_COOLDOWN: float = 0.3
RETURN_DELAY: float = 2.0

GAMING_WINDOW_TITLE: str = "Windows PowerShell"
STUDY_WINDOW_TITLE: str = "Informal Invitations Class 9 - Google Docs - Google Chrome"

STATE_SAFE: str = "SAFE"
STATE_ALERT: str = "ALERT"
STATE_RETURNING: str = "RETURNING"

C_RESET = "\033[0m"
C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"
C_RED = "\033[91m"
C_BLUE = "\033[94m"
C_BOLD = "\033[1m"

USER32 = ctypes.windll.user32
ASFW_ANY = -1


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("ki", KEYBDINPUT),
    ]


@dataclass
class WindowRef:
    title: str
    hwnd: Optional[int] = None
    pid: Optional[int] = None
    proc: str = ""


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
def log(msg: str, color: str = "") -> None:
    print(f"{color}{msg}{C_RESET}")


def log_info(msg: str) -> None:
    log(f"[*] {msg}", C_BLUE)


def log_warn(msg: str) -> None:
    log(f"[!] {msg}", C_YELLOW)


def log_err(msg: str) -> None:
    log(f"[X] {msg}", C_RED)


def log_ok(msg: str) -> None:
    log(f"[+] {msg}", C_GREEN)


def last_win32_error() -> str:
    code = ctypes.GetLastError()
    if code == 0:
        return "No error (0)"
    try:
        msg = ctypes.FormatMessageW(
            win32con.FORMAT_MESSAGE_FROM_SYSTEM |
            win32con.FORMAT_MESSAGE_IGNORE_INSERTS,
            None, code, 0, None, 0, None)
        return f"{code}: {(msg or '').strip()}"
    except Exception as e:
        return f"{code}: <format failed: {e}>"


# ---------------------------------------------------------------------------
# Process / window helpers
# ---------------------------------------------------------------------------
def get_process_name(pid: int) -> str:
    try:
        hproc = win32api.OpenProcess(
            win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ,
            False, pid)
        try:
            name = win32process.GetModuleFileNameEx(hproc, 0)
            import os
            return os.path.basename(name)
        finally:
            win32api.CloseHandle(hproc)
    except Exception as e:
        return f"<unknown:{e}>"


def list_visible_windows() -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []

    def cb(hwnd: int, _: int) -> bool:
        if win32gui.IsWindowVisible(hwnd):
            try:
                title = win32gui.GetWindowText(hwnd)
            except Exception:
                title = ""
            if title.strip():
                result.append((hwnd, title))
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception as e:
        log_err(f"EnumWindows failed: {e}")
    return result


def find_window_hwnd(partial_title: str) -> Optional[int]:
    partial = partial_title.lower()
    candidates = list_visible_windows()
    for hwnd, title in candidates:
        if partial in title.lower():
            return hwnd
    return None


def switch_to_desktop_of(hwnd: int) -> bool:
    try:
        from pyvda import AppView, VirtualDesktop
        view = AppView(hwnd=hwnd)
        cur = VirtualDesktop.current()
        if view.desktop.number != cur.number:
            log_info(f"Window on desktop {view.desktop.number}, switching to it")
            VirtualDesktop(view.desktop.number).go()
            time.sleep(0.2)
            return True
    except ImportError:
        pass
    except Exception as e:
        log_warn(f"Desktop switch failed: {e}")
    return False


def hwnd_is_valid(hwnd: Optional[int]) -> bool:
    if hwnd is None:
        return False
    try:
        return bool(win32gui.IsWindow(hwnd))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Focus / window-switching pipeline (robust, ordered fallbacks)
# ---------------------------------------------------------------------------
def _method_setforeground(hwnd: int) -> bool:
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        log_warn(f"SetForegroundWindow raised: {e}")
        return False


def _method_attachthread(hwnd: int) -> bool:
    try:
        fg = win32gui.GetForegroundWindow()
        attached = False
        if fg and fg != hwnd:
            fg_tid = win32process.GetWindowThreadProcessId(fg)[0]
            my_tid = win32api.GetCurrentThreadId()
            try:
                win32gui.AttachThreadInput(fg_tid, my_tid, True)
                attached = True
            except Exception as e:
                log_warn(f"AttachThreadInput(up) failed: {e}")
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                try:
                    fg_tid = win32process.GetWindowThreadProcessId(fg)[0]
                    my_tid = win32api.GetCurrentThreadId()
                    win32gui.AttachThreadInput(fg_tid, my_tid, False)
                except Exception as e:
                    log_warn(f"AttachThreadInput(down) failed: {e}")
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        log_warn(f"AttachThreadInput method raised: {e}")
        return False


def _method_allowsetfg(hwnd: int) -> bool:
    try:
        try:
            win32gui.AllowSetForegroundWindow(ASFW_ANY)
        except AttributeError:
            USER32.AllowSetForegroundWindow(ASFW_ANY)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        log_warn(f"AllowSetForegroundWindow method raised: {e}")
        return False


def _method_altdown_setfg(hwnd: int) -> bool:
    try:
        win32api.keybd_event(0x12, 0, 0, 0)
        time.sleep(0.05)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        win32api.keybd_event(0x12, 0, 0x0002, 0)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        log_warn(f"Alt+SetForegroundWindow method raised: {e}")
        return False


def _sendinput_alt_tab(hwnd: int) -> bool:
    try:
        _VK_MENU = 0x12
        _VK_TAB = 0x09
        _KEYEVENTF_KEYUP = 0x0002

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_ushort),
                ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_ulong),
                ("ki", _KEYBDINPUT),
            ]

        def _make(vk, flags):
            ki = _KEYBDINPUT(vk, 0, flags, 0, None)
            return _INPUT(1, ki)

        inputs = [
            _make(_VK_MENU, 0),
            _make(_VK_TAB, 0),
            _make(_VK_TAB, _KEYEVENTF_KEYUP),
            _make(_VK_MENU, _KEYEVENTF_KEYUP),
        ]
        arr = (_INPUT * len(inputs))(*inputs)
        USER32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
        time.sleep(0.25)
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False

FOCUS_METHODS = [
    ("SetForegroundWindow", _method_setforeground),
    ("AttachThreadInput", _method_attachthread),
    ("AllowSetForegroundWindow", _method_allowsetfg),
    ("AltDown+SetForeground", _method_altdown_setfg),
    ("SendInput Alt+Tab", _sendinput_alt_tab),
]


def focus_window(hwnd: int) -> tuple[bool, str]:
    for name, fn in FOCUS_METHODS:
        try:
            if fn(hwnd):
                return True, name
        except Exception as e:
            log_warn(f"{name} unexpected: {e}")
    return False, "NONE"


# ---------------------------------------------------------------------------
# Window switching with logging + HWND caching + staleness refresh
# ---------------------------------------------------------------------------
def switch_to(ref: WindowRef, label: str) -> bool:
    if not hwnd_is_valid(ref.hwnd):
        log_warn(f"{label} HWND stale/missing ({ref.hwnd}); re-searching '{ref.title}'")
        new_hwnd = find_window_hwnd(ref.title)
        if new_hwnd is None:
            log_err(f"Cannot find window for '{ref.title}'. Open it first.")
            return False
        ref.hwnd = new_hwnd
        try:
            ref.pid = win32process.GetWindowThreadProcessId(new_hwnd)[1]
            ref.proc = get_process_name(ref.pid)
        except Exception:
            ref.pid, ref.proc = None, ""

    hwnd = ref.hwnd
    try:
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        proc = get_process_name(pid)
    except Exception:
        pid, proc = None, ""

    fg_before = win32gui.GetForegroundWindow()
    fg_before_title = ""
    try:
        fg_before_title = win32gui.GetWindowText(fg_before)
    except Exception:
        pass

    log("-" * 40)
    log(f"Switch Request : {label}")
    log(f"Wanted Window  : {ref.title!r}")
    log(f"Current Window : {fg_before_title!r}")
    log(f"HWND           : {hwnd}")
    log(f"PID            : {pid}")
    log(f"Process        : {proc}")
    log(f"Foreground B4  : {fg_before} ({fg_before_title!r})")

    success, method = focus_window(hwnd)
    time.sleep(0.1)
    fg_after = win32gui.GetForegroundWindow()
    fg_after_title = ""
    try:
        fg_after_title = win32gui.GetWindowText(fg_after)
    except Exception:
        pass

    log(f"Foreground Af  : {fg_after} ({fg_after_title!r})")
    log(f"Method Used    : {method}")
    log(f"Success        : {success}")
    log("-" * 40)

    if not success:
        log_err(f"All focus methods failed for '{ref.title}'. {last_win32_error()}")
        return False

    if fg_after != hwnd:
        log_warn(f"Foreground is '{fg_after_title}' not '{ref.title}'. Retrying once.")
        success2, method2 = focus_window(hwnd)
        time.sleep(0.1)
        if win32gui.GetForegroundWindow() == hwnd:
            log(f"Method Used    : {method2} (retry)")
            log(f"Success        : True")
            return True
        log_err("Retry also failed.")
        return False

    log_ok(f"Switched to: {ref.title}")
    return True


# ---------------------------------------------------------------------------
# Interactive window picker (grouped by virtual desktop)
# ---------------------------------------------------------------------------
def get_windows_by_desktop() -> dict[int, list[tuple[int, str]]]:
    try:
        from pyvda import AppView, VirtualDesktop
        cur_desktop = VirtualDesktop.current().number
        windows = list_visible_windows()
        groups: dict[int, list[tuple[int, str]]] = {}
        for hwnd, title in windows:
            try:
                view = AppView(hwnd=hwnd)
                dnum = view.desktop.number
            except Exception:
                dnum = cur_desktop
            groups.setdefault(dnum, []).append((hwnd, title))
        return dict(sorted(groups.items()))
    except ImportError:
        windows = list_visible_windows()
        return {1: windows}


def _build_windows_list(groups: dict[int, list[tuple[int, str]]]) -> list[tuple[int, str]]:
    flat: list[tuple[int, str]] = []
    for dnum in sorted(groups):
        for item in groups[dnum]:
            flat.append(item)
    return flat


def select_windows(gaming_ref: WindowRef, study_ref: WindowRef) -> None:
    groups = get_windows_by_desktop()
    windows = _build_windows_list(groups)
    if not windows:
        log_err("No visible windows found.")
        sys.exit(1)

    print("\n=== Open windows (by virtual desktop) ===")
    idx = 0
    for dnum in sorted(groups):
        print(f"  --- Desktop {dnum} ---")
        for hwnd, title in groups[dnum]:
            print(f"  [{idx}] {title}")
            idx += 1
    print(f"\n[*] Default gaming = {GAMING_WINDOW_TITLE}")
    print(f"[*] Default study  = {STUDY_WINDOW_TITLE}")

    def pick(prompt: str, default: str) -> int:
        s = input(prompt).strip()
        if s == "":
            for i, (_, title) in enumerate(windows):
                if default.lower() in title.lower():
                    return i
            return -1
        if s.isdigit() and 0 <= int(s) < len(windows):
            return int(s)
        return -1

    gi = pick("Select GAMING window number (Enter=default): ", GAMING_WINDOW_TITLE)
    si = pick("Select STUDY window number (Enter=default): ", STUDY_WINDOW_TITLE)

    if gi >= 0:
        gaming_ref.title = windows[gi][1]
        gaming_ref.hwnd = windows[gi][0]
    else:
        gaming_ref.hwnd = find_window_hwnd(GAMING_WINDOW_TITLE)

    if si >= 0:
        study_ref.title = windows[si][1]
        study_ref.hwnd = windows[si][0]
    else:
        study_ref.hwnd = find_window_hwnd(STUDY_WINDOW_TITLE)

    for ref in (gaming_ref, study_ref):
        if ref.hwnd:
            try:
                ref.pid = win32process.GetWindowThreadProcessId(ref.hwnd)[1]
                ref.proc = get_process_name(ref.pid)
            except Exception:
                ref.pid, ref.proc = None, ""

    log_info(f"gaming = {gaming_ref.title}")
    log_info(f"study  = {study_ref.title}")






# ---------------------------------------------------------------------------
# Motion detection (MOG2 based, offline)
# ---------------------------------------------------------------------------
class MotionDetector:
    def __init__(self) -> None:
        self.fg = cv2.createBackgroundSubtractorMOG2(
            history=500, varThreshold=16, detectShadows=True)

    def _mask(self, frame: np.ndarray) -> np.ndarray:
        fgmask = self.fg.apply(frame)
        _, th = cv2.threshold(fgmask, 128, 255, cv2.THRESH_BINARY)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, MORPH_KERNEL)
        th = cv2.morphologyEx(th, cv2.MORPH_OPEN, kernel)
        th = cv2.morphologyEx(th, cv2.MORPH_CLOSE, kernel)
        return th

    def motion_area_in_zone(self, frame: np.ndarray,
                            zone: tuple[int, int, int, int]) -> tuple[int, list]:
        th = self._mask(frame)
        h, w = th.shape[:2]
        x0, y0, x1, y1 = zone
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(w, x1), min(h, y1)
        if x1 <= x0 or y1 <= y0:
            return 0, []
        roi = th[y0:y1, x0:x1]

        cnts, _ = cv2.findContours(roi, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[tuple[int, int, int, int]] = []
        total = 0
        for c in cnts:
            area = cv2.contourArea(c)
            if area < MIN_CONTOUR_AREA:
                continue
            total += int(area)
            bx, by, bw, bh = cv2.boundingRect(c)
            boxes.append((x0 + bx, y0 + by, x0 + bx + bw, y0 + by + bh))
        return total, boxes


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main() -> None:
    gaming_ref = WindowRef(title=GAMING_WINDOW_TITLE)
    study_ref = WindowRef(title=STUDY_WINDOW_TITLE)

    select_windows(gaming_ref, study_ref)

    if not hwnd_is_valid(gaming_ref.hwnd):
        log_err(f"Gaming window '{gaming_ref.title}' not found. Open it first.")
        sys.exit(1)
    if not hwnd_is_valid(study_ref.hwnd):
        log_err(f"Study window '{study_ref.title}' not found. Open it first.")
        sys.exit(1)

    cap = cv2.VideoCapture(CAMERA_INDEX)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_W)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_H)
    if not cap.isOpened():
        log_err("Cannot open camera.")
        sys.exit(1)

    detector = MotionDetector()

    h0, w0 = CAMERA_H, CAMERA_W
    zx0, zy0, zx1, zy1 = [int(v * (w0 if i % 2 == 0 else h0))
                          for i, v in enumerate(ALERT_ZONE)]

    WARMUP = 40
    log_info("Warming up camera (keep doorway clear)...")
    for _ in range(WARMUP):
        ok, f = cap.read()
        if ok:
            detector._mask(f)
    log_info("Warmup done.")

    state = STATE_SAFE
    last_switch = 0.0
    clear_since: Optional[float] = None
    fps = 0.0
    prev_t = time.time()

    last_window_scan = 0.0
    last_known_windows: set[int] = set(hwnd for hwnd, _ in list_visible_windows())

    log_info("Running. Press 'q' to quit, 'r' to re-select windows.")
    log_info(f"States: {STATE_SAFE} -> {STATE_ALERT}")
    log_info(f"Manual gaming switch detected (no AUTO return).")

    while True:
        ok, frame = cap.read()
        if not ok:
            log_warn("Camera frame dropped.")
            continue

        now = time.time()
        dt = now - prev_t
        prev_t = now
        if dt > 0:
            fps = fps * FPS_SMOOTHING + (1.0 / dt) * (1.0 - FPS_SMOOTHING)

        motion_px, boxes = detector.motion_area_in_zone(
            frame, (zx0, zy0, zx1, zy1))

        cv2.rectangle(frame, (zx0, zy0), (zx1, zy1), (0, 0, 255), 2)
        cv2.putText(frame, "ALERT ZONE (doorway)", (zx0 + 5, zy0 + 15),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
        for (bx0, by0, bx1, by1) in boxes:
            cv2.rectangle(frame, (bx0, by0), (bx1, by1), (255, 255, 0), 2)

        fg_title = ""
        try:
            fg_title = win32gui.GetWindowText(win32gui.GetForegroundWindow())
        except Exception:
            fg_title = "<err>"

        on_gaming = bool(fg_title) and (gaming_ref.title.lower() in fg_title.lower())

        cv2.putText(frame, f"Mode: {state}", (10, 25),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 0), 2)
        cv2.putText(frame, f"FG: {fg_title}", (10, 55),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
        cv2.putText(frame, f"motion px: {motion_px}", (10, 85),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        cv2.putText(frame, f"FPS: {fps:.1f}", (10, 110),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        cv2.putText(frame, f"on gaming: {on_gaming}", (10, 135),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                    (0, 255, 0) if on_gaming else (255, 255, 255), 1)

        can_switch = (now - last_switch) >= SWITCH_COOLDOWN

        if state == STATE_SAFE:
            if motion_px >= MOTION_PIXELS_TRIGGER:
                log_info(f"→ Motion detected ({motion_px} px). Entering ALERT state.")
                state = STATE_ALERT
                if can_switch:
                    log_info("Attempting to switch to STUDY...")
                    switch_to_desktop_of(study_ref.hwnd)
                    if switch_to(study_ref, "STUDY"):
                        last_switch = now
                clear_since = None

        elif state == STATE_ALERT:
            if on_gaming and can_switch:
                log_info(f"User is on gaming window: {fg_title!r}")
                log_info("Switching back to GAMING...")
                if switch_to(gaming_ref, "GAMING"):
                    last_switch = now
                state = STATE_SAFE
            elif motion_px < MOTION_PIXELS_TRIGGER:
                if clear_since is None:
                    clear_since = now
                elif (now - clear_since) >= RETURN_DELAY:
                    log_info(f"Motion cleared for {RETURN_DELAY}s. Entering RETURNING state.")
                    state = STATE_RETURNING

        elif state == STATE_RETURNING:
            if on_gaming and can_switch:
                log_info(f"User is on gaming window: {fg_title!r}")
                log_info("Switching back to GAMING...")
                if switch_to(gaming_ref, "GAMING"):
                    last_switch = now
                state = STATE_SAFE
            elif motion_px < MOTION_PIXELS_TRIGGER:
                state = STATE_SAFE

        can_switch = (now - last_switch) >= SWITCH_COOLDOWN

        if now - last_window_scan > 3.0:
            last_window_scan = now
            current_windows = list_visible_windows()
            current_hwnds = set(hwnd for hwnd, _ in current_windows)
            new_hwnds = current_hwnds - last_known_windows
            if new_hwnds:
                for hwnd in new_hwnds:
                    try:
                        title = win32gui.GetWindowText(hwnd)
                        if title.strip():
                            log_info(f"New window detected: {title}")
                    except Exception:
                        pass
            last_known_windows = current_hwnds

        try:
            cv2.imshow("Motion Switcher", frame)
        except Exception as e:
            log_warn(f"imshow failed: {e}")

        key = cv2.waitKey(1) & 0xFF
        if key == ord("q"):
            break
        if key == ord("r"):
            log_info("Re-selecting windows (press Ctrl+C in picker to cancel)...")
            select_windows(gaming_ref, study_ref)
            if hwnd_is_valid(gaming_ref.hwnd) and hwnd_is_valid(study_ref.hwnd):
                log_ok("Windows re-selected successfully.")
            else:
                log_err("Re-selection incomplete — some windows not found.")
            last_known_windows = set(hwnd for hwnd, _ in list_visible_windows())

    cap.release()
    try:
        cv2.destroyAllWindows()
    except Exception:
        pass
    log_info("Stopped.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log_info("Interrupted by user.")
    except Exception:
        log_err("Unexpected fatal error:")
        traceback.print_exc()
        sys.exit(1)

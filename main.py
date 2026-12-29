import csv
import ctypes
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np
import pyautogui
import pygetwindow as gw
import pyperclip
import pytesseract
from pytesseract import Output


BASE_DIR = Path(__file__).resolve().parent
SAP_TITLE = re.compile(r"\bL1P\(\d+\)/200\b", re.IGNORECASE)
CSV_FILE = BASE_DIR / "materialdata.csv"
LOG_DIR = BASE_DIR / "logs"
TESSERACT_EXE = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
TESSERACT_USER_EXE = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Programs"
    / "Tesseract-OCR"
    / "tesseract.exe"
)
SCREEN_TIMEOUT = 30
OCR_SCALE = 2

INDUSTRY_SECTOR = "Mechanical engineering"
MATERIAL_TYPE = "Unvalued Material"
PLANT = "1400"

FIRST_DATA_ROW = 3
MATERIAL_COLUMN = 0      # A
DESCRIPTION_COLUMN = 1   # B
GROSS_WEIGHT_COLUMN = 2  # C
NET_WEIGHT_COLUMN = 3    # D
WEIGHT_UNIT_COLUMN = 4   # E
REFERENCE_COLUMN = 7     # H
LEVEL4_COLUMN = 8        # I  -> Classification "Grupperiung Level 4"
LEVEL3_COLUMN = 9        # J  -> Classification "Grupperiung Level 3"
MRP_CONTROLLER_COLUMN = 10  # K -> MRP 1 "MRP Controller"
STATUS_COLUMN = 11       # L
ERROR_STATUS = "Error 200"
MM01_DONE_STATUS = "MM01 created"
CA01_DONE_STATUS = "Routing created and saved"
MM02_DONE_STATUS = "Production version E001 saved"
CA01_REFERENCE = "3G8821141"
CS01_DONE_STATUS = "BOM created and saved"
CS01_INITIAL_TITLE = "create material bom: initial screen"
MMSC_DONE_STATUS = "Location entered and saved"
MRP_STATUS = "50"
DEFAULT_LOCATIONS = ["D0M1", "F282", "F283", "F301", "F302", "S2M1", "S3M1", "W2M1", "XDM1", "XN87",
                     "XN85", "XNM1", "XZM1", "F221"]
MMSC_INITIAL_TITLE = "storage locations collectively: initial screen"
MMSC_LIST_TITLE = "storage locations collectively: list"

# OCR label patterns (normalized, lower-case) for the Classification tab.
LEVEL3_PATTERN = re.compile(r"grupp\w*\s+level\s*3\b")
LEVEL4_PATTERN = re.compile(r"grupp\w*\s+level\s*4\b")
# MRP 1 material status label, e.g. "Plant-sp.matl status" / "Material status".
MRP_STATUS_PATTERN = re.compile(r"(matl|material|mat)\.?\s*status")

SCREEN_TITLE = "create material (initial screen)"
COPY_FROM_SECTION = "copy from"

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

user32 = ctypes.windll.user32
SAP_WINDOW = None

logger = logging.getLogger("sap_mm01")


# ---------------------------------------------------------------------------
# Settings, run control, events and logging
# ---------------------------------------------------------------------------
@dataclass
class Settings:
    csv_file: Path = CSV_FILE
    industry: str = INDUSTRY_SECTOR
    material_type: str = MATERIAL_TYPE
    first_row: int = FIRST_DATA_ROW
    last_row: int | None = None          # None = until the last row
    stop_after_success: bool = False     # stop after the first material is created
    skip_done: bool = False              # skip rows that already have a status in column L
    screen_timeout: float = SCREEN_TIMEOUT
    save_screens: bool = False           # save every screen capture under logs/screens
    screens_dir: Path = field(default_factory=lambda: LOG_DIR / "screens")
    sap_window: str | None = None        # title (or "L1P(n)/200") of the session to use
    plant: str = PLANT                   # expected Plant on the Organizational Levels popup
    mrp_status: str = MRP_STATUS         # MRP 1 material status
    run_mm01: bool = True                # step 1: create the material (MM01)
    run_cs01: bool = True
    run_ca01: bool = False
    run_mm02: bool = False
    ca01_reference: str = CA01_REFERENCE
    ca01_status: str = "4"
    run_mmsc: bool = True                # step 2: storage locations (MMSC)
    locations: list = field(default_factory=lambda: list(DEFAULT_LOCATIONS))
    mmsc_rows_per_page: int = 10         # visible Stor rows per table page
    # What to click after the Classification fields are filled: empty = the
    # 2nd icon of the toolbar under the "Classification" title (next screen);
    # otherwise the OCR text of a button/tab to click.
    classification_next: str = ""
    continue_on_error: bool = False
    selected_rows: dict[int,str] | None = None  # Explicit GUI selection by CSV row and ID


SETTINGS = Settings()


class AutomationStopped(Exception):
    """Raised at the next checkpoint after a stop was requested."""


class AutomationControl:
    """Thread-safe pause/stop flags polled before every screen read and input."""

    def __init__(self):
        self._lock=threading.RLock()
        self._paused_at=None
        self._delay=0.0
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()

    def now(self):
        with self._lock:
            return (self._paused_at if self._paused_at is not None else time.monotonic())-self._delay

    def reset(self):
        with self._lock:
            self._stop.clear()
            self._resume.set()
            self._paused_at=None
            self._delay=0.0

    def request_stop(self):
        with self._lock:
            self._stop.set()
            self.resume()

    def pause(self):
        with self._lock:
            if not self.stop_requested and self._paused_at is None:
                self._paused_at=time.monotonic()
                self._resume.clear()

    def resume(self):
        with self._lock:
            if self._paused_at is not None:
                self._delay+=time.monotonic()-self._paused_at
                self._paused_at=None
            self._resume.set()

    @property
    def stop_requested(self):
        return self._stop.is_set()

    @property
    def paused(self):
        return not self._resume.is_set()

    def checkpoint(self):
        while self.paused and not self.stop_requested:
            logger.warning("Paused. Waiting for resume...")
            EVENTS.emit("state", state="paused")
            self._resume.wait()
            if not self.stop_requested:
                logger.info("Resumed.")
                EVENTS.emit("state", state="running")
        if self.stop_requested:
            raise AutomationStopped("Stop requested by user.")


CONTROL = AutomationControl()


class EventBus:
    """Fan-out of progress events (row status, step, screen, progress, state)."""

    def __init__(self):
        self._listeners = []
        self._lock = threading.Lock()

    def subscribe(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def unsubscribe(self, callback):
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def emit(self, kind, **data):
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(kind, data)
            except Exception:
                logger.exception("Event listener failed for %s", kind)


EVENTS = EventBus()


def step(text):
    logger.info(text)
    EVENTS.emit("step", text=text)


def setup_logging(log_dir=LOG_DIR, level=logging.DEBUG, console=True):
    """Log everything to a timestamped file (and optionally the console)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"sap_mm01_{datetime.now():%Y%m%d_%H%M%S}.log"
    logger.setLevel(logging.DEBUG)
    for handler in list(logger.handlers):
        if getattr(handler, "_sap_owned", False):
            logger.removeHandler(handler)
            handler.close()
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.setLevel(level)
    file_handler._sap_owned = True
    logger.addHandler(file_handler)
    if console:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        stream_handler.setLevel(logging.INFO)
        stream_handler._sap_owned = True
        logger.addHandler(stream_handler)
    return log_file


# Logged input wrappers: every keystroke and click goes through a checkpoint.
def check_input_window():
    CONTROL.checkpoint()
    if SAP_WINDOW is not None and not sap_in_front(SAP_WINDOW):
        raise RuntimeError("SAP session lost focus. No input sent.")


def press(key, presses=1, interval=0.0):
    check_input_window()
    logger.debug("press %s x%d", key, presses)
    pyautogui.press(key, presses=presses, interval=interval)


def hotkey(*keys):
    check_input_window()
    logger.debug("hotkey %s", "+".join(keys))
    pyautogui.hotkey(*keys)


def type_text(text, interval=0.04):
    check_input_window()
    logger.debug("type %r", text)
    pyautogui.write(text, interval=interval)


def click(x, y):
    check_input_window()
    logger.debug("click (%d, %d)", x, y)
    pyautogui.click(x, y)


# ---------------------------------------------------------------------------
# SAP window handling
# ---------------------------------------------------------------------------
def session_key(title):
    """'L1P(1)/200' part of a SAP window title, or None."""
    match = SAP_TITLE.search(title or "")
    return match.group(0).upper() if match else None


def sap_sessions():
    """Map session id -> its windows. SAP modal popups (Select View(s),
    Organizational Levels, Error) are separate top-level windows that share the
    session id with the main window."""
    sessions = {}
    for window in gw.getAllWindows():
        key = session_key(window.title.strip())
        if key:
            sessions.setdefault(key, []).append(window)
    return sessions


def list_sap_windows():
    """One entry per open SAP session, e.g. 'L1P(1)/200 - Create Material (Initial Screen)'."""
    entries = []
    for key, windows in sorted(sap_sessions().items()):
        main = max(windows, key=lambda w: w.width * w.height)
        title = main.title.strip()
        entries.append(f"{key} - {title[len(key):].strip()}" if title.upper().startswith(key) else key)
    return entries


def find_sap_window():
    sessions = sap_sessions()
    if not sessions:
        raise RuntimeError("No existing L1P/200 SAP GUI window was found; SAP was not launched.")

    wanted = session_key(SETTINGS.sap_window or "")
    if wanted:
        if wanted not in sessions:
            raise RuntimeError(f"The selected SAP session {wanted} is no longer open.")
        windows = sessions[wanted]
    elif len(sessions) == 1:
        windows = next(iter(sessions.values()))
    else:
        active = gw.getActiveWindow()
        active_key = session_key(active.title) if active else None
        if active_key not in sessions:
            raise RuntimeError(
                f"Several SAP sessions are open ({', '.join(sorted(sessions))}) and none is active; "
                "select the session to use (control panel: 'SAP session') or close the extra sessions."
            )
        windows = sessions[active_key]
    # The main window is the largest one; popups are small owned windows.
    return max(windows, key=lambda w: w.width * w.height)


_worker = threading.local()
_REMINDER_TITLE = re.compile(
    r"[0-9]+\s+Reminder(?:s|\(s\))?(?:\s*[-–]\s*(?:Microsoft )?Outlook)?", re.I
)


def _window_title(hwnd):
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def _outlook_pid(hwnd):
    """Confirm the executable before sending any message to an external window."""
    pid = ctypes.c_ulong()
    if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    process = ctypes.c_void_p(handle)
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(path))
        if kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            if Path(path.value).name.casefold() == "outlook.exe":
                return pid.value
    finally:
        kernel.CloseHandle(process)
    return None


def _raw_foreground():
    hwnd = user32.GetForegroundWindow()
    return hwnd, _window_title(hwnd)


class _ReminderGuard:
    """Worker-only recovery for classic Outlook's English reminder list."""

    def __init__(self, sap):
        self.sap = sap
        self.session = session_key(sap.title)
        self.last = sap._hWnd
        self.next_scan = 0
        self.busy = False

    def selected(self, hwnd, title):
        return hwnd == self.sap._hWnd or (self.session and session_key(title) == self.session)

    def check(self, current, force=False):
        if self.busy or CONTROL.paused or CONTROL.stop_requested:
            return current
        hwnd, title = current
        if self.selected(hwnd, title):
            self.last = hwnd
        if not force and time.monotonic() < self.next_scan and not _REMINDER_TITLE.fullmatch(title.strip()):
            return current
        self.busy = True
        try:
            handles = {w._hWnd for w in gw.getWindowsWithTitle("Reminder")}
            # A slow enumeration must not trigger another scan on every focus check.
            self.next_scan = time.monotonic() + .4
            if _REMINDER_TITLE.fullmatch(title.strip()):
                handles.add(hwnd)
            closed = False
            for handle in handles:
                if not user32.IsWindowVisible(handle) or user32.IsIconic(handle):
                    continue
                if not _REMINDER_TITLE.fullmatch(_window_title(handle).strip()):
                    continue
                pid = _outlook_pid(handle)
                if not pid or not _REMINDER_TITLE.fullmatch(_window_title(handle).strip()):
                    continue
                CONTROL.checkpoint()
                if _outlook_pid(handle) != pid or not _REMINDER_TITLE.fullmatch(_window_title(handle).strip()):
                    continue
                # WM_CLOSE targets the reminder's X without a global key or Dismiss All.
                if not user32.PostMessageW(handle, 0x0010, 0, 0) and user32.IsWindowVisible(handle):
                    raise OSError("Could not close Outlook reminder. SAP input held.")
                deadline = time.monotonic() + 2
                while user32.IsWindowVisible(handle) and not user32.IsIconic(handle):
                    CONTROL.checkpoint()
                    if time.monotonic() >= deadline:
                        raise OSError("Outlook reminder still visible. SAP input held.")
                    time.sleep(.05)
                closed = True
            if closed:
                time.sleep(.12)
                if not self.selected(*_raw_foreground()):
                    target = self.last
                    if not user32.IsWindowVisible(target) or not self.selected(target, _window_title(target)):
                        target = self.sap._hWnd
                    user32.SetForegroundWindow(target)
                    time.sleep(.15)
                    if not self.selected(*_raw_foreground()):
                        bring_to_front(self.sap)
                CONTROL.checkpoint()
                logger.info("Outlook reminder closed. Resuming selected SAP session.")
            return _raw_foreground()
        finally:
            self.busy = False


def foreground_title():
    current = _raw_foreground()
    guard = getattr(_worker, "reminders", None)
    return guard.check(current) if guard else current


def _capture_screen():
    guard = getattr(_worker, "reminders", None)
    if guard:
        guard.check(_raw_foreground(), force=True)
    return pyautogui.screenshot()


def sap_in_front(sap):
    """True when the SAP main window or one of its popups is in the foreground."""
    hwnd, title = foreground_title()
    if hwnd == sap._hWnd:
        return True
    return session_key(title) is not None and session_key(title) == session_key(sap.title)


def bring_to_front(window):
    """Activate the SAP window without relying on pygetwindow.activate(),
    which raises on Windows when the caller is not the foreground process."""
    hwnd = window._hWnd
    _, before = foreground_title()
    logger.debug("bring_to_front: foreground was %r", before)
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.3)
    kernel32 = ctypes.windll.kernel32
    for attempt in range(3):
        # Attach to the foreground thread's input queue so SetForegroundWindow
        # is permitted (no synthetic Alt tap, which would put SAP's menu bar
        # into keyboard mode and swallow the next Enter).
        fg_hwnd = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None)
        this_thread = kernel32.GetCurrentThreadId()
        attached = fg_thread and fg_thread != this_thread and user32.AttachThreadInput(this_thread, fg_thread, True)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(this_thread, fg_thread, False)
        time.sleep(0.2)
        if sap_in_front(window):
            return
        if attempt == 1:
            try:
                window.activate()
                time.sleep(0.3)
            except Exception:
                pass
    if not sap_in_front(window):
        _, now = foreground_title()
        raise RuntimeError(f"Could not bring the SAP window to the foreground (foreground is {now!r}).")


def maximize_sap(sap):
    """Maximize only the selected main window and wait for the layout to settle."""
    CONTROL.checkpoint()
    hwnd=sap._hWnd
    if user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd):
        logger.info("Selected SAP window is already maximized.")
        return
    step("Maximizing the selected SAP window")
    user32.ShowWindowAsync(hwnd,3)  # SW_MAXIMIZE
    deadline=CONTROL.now()+5
    last=None
    stable=0
    while CONTROL.now()<deadline:
        CONTROL.checkpoint()
        time.sleep(.15)
        if user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd):
            bounds=(sap.left,sap.top,sap.width,sap.height)
            stable=stable+1 if bounds==last else 0
            last=bounds
            if stable>=2 and min(bounds[2:])>0:
                logger.info("SAP maximized at %s",bounds)
                return
    raise RuntimeError("SAP could not be maximized. Maximize the selected SAP session and start again.")


def validate_sap_settings(settings):
    if not re.fullmatch(r"[A-Za-z0-9]{4}",settings.plant.strip()):
        raise ValueError("Plant must be a four-character code, for example 1400.")
    if settings.run_ca01 and not re.fullmatch(r"[A-Za-z0-9]{1,3}",settings.ca01_status.strip()):
        raise ValueError("Enter a CA01 Overall Status of 1 to 3 letters or digits.")


def ensure_sap_active(sap):
    if not sap_in_front(sap):
        bring_to_front(sap)


# ---------------------------------------------------------------------------
# Input data
# ---------------------------------------------------------------------------
def load_csv_rows():
    if not SETTINGS.csv_file.is_file():
        raise FileNotFoundError(f"CSV file not found: {SETTINGS.csv_file}")
    with SETTINGS.csv_file.open("rb") as raw:
        has_bom = raw.read(3) == b"\xef\xbb\xbf"
    with SETTINGS.csv_file.open("r", encoding="utf-8-sig", newline="") as csv_file:
        rows = list(csv.reader(csv_file))
    return rows, has_bom


def format_sap_weight(raw):
    """A single dot or comma is a decimal separator, never a thousands separator."""
    from decimal import Decimal, ROUND_HALF_UP, localcontext
    value=raw.strip()
    if not value:
        return ""
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)",value):
        raise ValueError("Expected a number such as 155.4 or 155,400 without grouping separators.")
    # Preserve integer inputs. Only explicit decimals need three fractional digits.
    if "." not in value and "," not in value:
        return value
    with localcontext() as ctx:
        ctx.prec=max(28,len(value)+5)
        number=Decimal(value.replace(",",".")).quantize(Decimal("0.001"),rounding=ROUND_HALF_UP)
    return format(number,".3f").replace(".",",")


def normalize_csv_weights(rows,has_bom):
    """Normalize C/D once before planning. Preserve headers, blanks and status cells."""
    changed=0
    for number,row in enumerate(rows,1):
        if number<FIRST_DATA_ROW or not cell(row,MATERIAL_COLUMN):
            continue
        for column,letter in ((GROSS_WEIGHT_COLUMN,"C"),(NET_WEIGHT_COLUMN,"D")):
            if not cell(row,column):
                continue
            try:
                formatted=format_sap_weight(row[column])
            except ValueError as exc:
                logger.warning("Weight %s%d left unchanged: %s",letter,number,exc)
                continue
            if row[column]!=formatted:
                row[column]=formatted
                changed+=1
    if changed:
        CONTROL.checkpoint()
        save_csv_rows(rows,has_bom)
    logger.info("CSV weight formatting: %d cells updated in C and D.",changed)
    return changed


def validate_row_weights(number,row):
    for column,letter in ((GROSS_WEIGHT_COLUMN,"C"),(NET_WEIGHT_COLUMN,"D")):
        try:
            format_sap_weight(cell(row,column))
        except ValueError as exc:
            raise ValueError(f"Invalid weight in {letter}{number}. {exc}") from exc


STEP_NAMES = ("MM01","MMSC","CS01","CA01","MM02")
SAVE_CHECKPOINT = None
CSV_SIGNATURE = None


def csv_signature(path):
    st = path.stat()
    return st.st_size,st.st_mtime_ns,st.st_ino


CSV_LOCK_TIMEOUT = 120.0


class SapScreenTimeout(RuntimeError):
    """A SAP view timed out. This is not a CSV or operating system failure."""


class SaveUnconfirmed(RuntimeError):
    """SAP Save was sent. Retain the review checkpoint and never repeat it."""


class CsvAccessError(OSError):
    """A batch-wide file problem. Never advance to the next material."""


def _csv_unchanged(path):
    if CSV_SIGNATURE is not None and csv_signature(path)!=CSV_SIGNATURE:
        raise CsvAccessError(f"{path.name} changed outside this run. Reload the CSV and check the last SAP save before resuming.")


def _csv_retry(path,action,operation):
    """Retry only access and sharing failures. Never retry an SAP action."""
    start=CONTROL.now()
    next_notice=0
    waiting=False
    while True:
        try:
            result=operation()
        except OSError as exc:
            if not isinstance(exc,PermissionError) and getattr(exc,"winerror",None) not in (5,32,33):
                raise
            elapsed=CONTROL.now()-start
            if CONTROL.stop_requested:
                raise AutomationStopped("Stopped while CSV was locked. Check the last SAP save.") from exc
            if elapsed>=CSV_LOCK_TIMEOUT:
                raise CsvAccessError(
                    f"Cannot {action} {path} after {CSV_LOCK_TIMEOUT:g}s. Close Excel, check read-only permissions "
                    f"and OneDrive sync, then reload the CSV. Check the last SAP save before retrying. ({exc})"
                ) from exc
            if elapsed>=next_notice:
                notice=f"{path.name} locked. Close Excel without editing. Retrying {action} ({int(CSV_LOCK_TIMEOUT-elapsed)}s left)."
                logger.warning("%s %s",notice,exc)
                EVENTS.emit("step",text=notice)
                next_notice=elapsed+10
            waiting=True
            until=min(start+CSV_LOCK_TIMEOUT,CONTROL.now()+1)
            while CONTROL.now()<until:
                CONTROL.checkpoint()
                time.sleep(.10)
            CONTROL.checkpoint()
            continue
        if waiting:
            logger.info("CSV access restored for %s. No SAP action repeated.",path.name)
            EVENTS.emit("step",text="CSV access restored · "+path.name)
        return result


def _csv_probe(path):
    """Check access without replacing, truncating or changing the CSV."""
    import tempfile
    _csv_unchanged(path)
    if os.name=="nt":
        from ctypes import wintypes
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        create=kernel.CreateFileW
        create.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,
                         ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        create.restype=wintypes.HANDLE
        close=kernel.CloseHandle
        close.argtypes=[wintypes.HANDLE]
        close.restype=wintypes.BOOL
        # Request write and delete access for an atomic replacement. OPEN_EXISTING
        # never creates or truncates. No delete-on-close flag is used.
        handle=create(str(path),0x40000000|0x10000,7,None,3,0,None)
        if handle==ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        close(handle)
    else:
        with path.open("r+b"):
            pass
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix=".fillfast-check-"):
        pass
    _csv_unchanged(path)


def save_csv_rows(rows, has_bom):
    """Keep the original CSV intact until the full update is ready."""
    import tempfile
    global CSV_SIGNATURE
    path=Path(SETTINGS.csv_file)
    def commit():
        tmp=None
        try:
            _csv_unchanged(path)
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8-sig" if has_bom else "utf-8",
                    newline="",dir=path.parent,prefix=".fillfast-",delete=False) as stream:
                tmp=stream.name
                csv.writer(stream).writerows(rows)
                stream.flush()
                os.fsync(stream.fileno())
            _csv_unchanged(path)
            os.replace(tmp,path)
            tmp=None
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("Could not remove CSV temporary file %s",tmp)
    _csv_retry(path,"update",commit)
    # Once replacement succeeds, only retry the stat, never the write.
    CSV_SIGNATURE=_csv_retry(path,"read saved file information",lambda:csv_signature(path))


def cell(row, column):
    return row[column].strip() if len(row)>column else ""


def _sap_result(i,text,material):
    """Apply the same transaction and material checks on CSV reload as at Save."""
    if not material or not text or text.casefold().startswith(STEP_NAMES[i].casefold()+" "):
        return False  # Code-prefixed cells are failure diagnostics.
    if i==2 and text=="Creating BOM for material":
        return True
    if i==4 and text in ("Material changed","Material saved"):
        return True
    if i==0 and text in ("Material created","Material saved"):
        return True
    if i==1:
        return mmsc_status_result(text,material)=="success"
    if i==3:
        return ca_saved(text,material)
    if i==4:
        return pv_confirmed(text,material)
    return save_confirmed(text,STEP_NAMES[i],material)


CONDITION_COLUMN=17  # R
_AUDIT_PREFIX="[Check "


TIME_HEADER = "Time taken"
TIME_COLUMN = 18


def duration_text(seconds):
    total = max(0, int(seconds + .5))
    return f"{total//3600:02}:{total//60%60:02}:{total%60:02}"


def _set_duration(updated, elapsed):
    if elapsed is not None:
        updated.extend([""] * max(0, TIME_COLUMN + 1 - len(updated)))
        updated[TIME_COLUMN] = duration_text(elapsed)


def _condition_header(rows,has_bom):
    """Use the existing transaction header row, protecting unrelated data in R and S."""
    headers=rows[:FIRST_DATA_ROW-1]
    if not headers:
        return
    def score(row):
        return sum(cell(row,i).upper()==code for i,code in enumerate(STEP_NAMES,12))*10+sum(
            bool(cell(row,i)) for i in range(17))
    header=next((r for r in headers if cell(r,17).casefold()=="actual condition"),None)
    if header is None:
        header=max(reversed(headers),key=score)
    if cell(header,17).casefold() not in ("","actual condition"):
        raise ValueError("Column R has another header. Move its data before using Actual Condition.")
    for n,row in enumerate(rows[FIRST_DATA_ROW-1:],FIRST_DATA_ROW):
        if cell(row,0) and cell(row,17).casefold() not in ("","done","suspected"):
            raise ValueError(f"R{n} contains unrelated data. Nothing overwritten.")
    for h in headers:
        if cell(h,TIME_COLUMN) and (h is not header or cell(h,TIME_COLUMN).casefold()!=TIME_HEADER.casefold()):
            raise ValueError("Column S is already in use. Move its contents before recording material times.")
    for n,row in enumerate(rows[FIRST_DATA_ROW-1:],FIRST_DATA_ROW):
        value=cell(row,TIME_COLUMN)
        if value and (not cell(header,TIME_COLUMN) or not re.fullmatch(r"[0-9]{2,}:[0-5][0-9]:[0-5][0-9]",value)):
            raise ValueError(f"S{n} contains unrelated data. Nothing overwritten.")
    if cell(header,17)!="Actual Condition" or cell(header,TIME_COLUMN)!=TIME_HEADER:
        header.extend([""]*max(0,19-len(header)))
        header[TIME_COLUMN]=TIME_HEADER
        header[17]="Actual Condition"
        save_csv_rows(rows,has_bom)


def _audit_note(code,detail):
    clean=" ".join(str(detail).split()).replace("|","/")[:400]
    return f"[Check {datetime.now():%Y-%m-%d %H:%M:%S} {code}] {clean}"


def _flag(code,detail):
    if ACTIVE_STATUS is None:
        return
    notes=getattr(ACTIVE_STATUS,"notes",None)
    if notes is None:
        notes=ACTIVE_STATUS.notes=[]
    if not any(note.endswith("] "+detail) for note in notes):
        notes.append(_audit_note(code,detail))
        (logger.info if _id_ocr_note(notes[-1]) else logger.warning)("%s",notes[-1])


def _id_ocr_note(note):
    # Only the two specific post-save ID diagnostics are informational.
    return bool(re.fullmatch(
        r"\[Check \d{4}-\d\d-\d\d \d\d:\d\d:\d\d (?:MM01|MMSC|CS01|CA01|MM02)\] "
        r"(?:Retry )?Material mismatch: CSV .+?, OCR .+",note))


def _selected_complete(flags,settings):
    required=[i for i,code in enumerate(STEP_NAMES) if getattr(settings,"run_"+code.lower())]
    return bool(required) and all(flags[i] for i in required)


def _repair_conditions(rows,has_bom):
    """Reconcile legacy flags without changing any SAP transaction or audit note."""
    first=max(FIRST_DATA_ROW,SETTINGS.first_row)
    last=min(len(rows),SETTINGS.last_row or len(rows))
    changed=[]
    for n in range(first,last+1):
        if SETTINGS.selected_rows is not None and n not in SETTINGS.selected_rows:
            continue
        row=rows[n-1]
        if not cell(row,0) or cell(row,17).casefold()!="suspected":
            continue
        try:
            flags=completed_flags(row)
            if review_notes(cell(row,11)) or not _selected_complete(flags,SETTINGS):
                continue
        except ValueError:
            continue
        # A disabled, failed transaction is still outstanding if nothing ran.
        if not all(flags) and (any(cell(row,12+i) and not flag for i,flag in enumerate(flags))
                or cell(row,11).lower().startswith(("error ","stopped "))):
            continue
        row[17]="Done"
        changed.append(n)
    if changed:
        save_csv_rows(rows,has_bom)
        logger.info("R updated to Done for %d previously confirmed rows: %s. L preserved.",len(changed),changed)
    return len(changed)


def _apply_condition(row,updated,*,done=False,extra=None):
    """L is a permanent audit trail. R describes the selected work only."""
    history=[x for x in cell(row,11).split(" | ") if x.startswith(_AUDIT_PREFIX)]
    history.extend(getattr(ACTIVE_STATUS,"notes",[]) or [])
    if extra:
        history.append(extra)
    updated.extend([""]*max(0,18-len(updated)))
    if history:
        updated[11]=" | ".join(dict.fromkeys([updated[11]]+history))
    if extra:
        updated[17]="Suspected"
    elif done:
        updated[17]="Done"
    else:
        # Do not declare success on a transient status or a pre-save checkpoint.
        updated[17]="Suspected" if cell(row,17).casefold()=="suspected" else ""


def _read_group(text):
    found=re.search(r"\bgroup\s+([^\s.,;]+)",text,re.I)
    return found[1] if found else ""


def _group_issue(*readings):
    values=list(dict.fromkeys(g for g in map(_read_group,readings) if g))
    if len(values)>1:
        return "Routing group OCR mismatch: "+" vs ".join(values)
    if values and not values[0].isdigit():
        return "Routing group OCR unclear: "+values[0]
    if not values and any(re.search(r"\bwith group\b",x,re.I) for x in readings):
        return "Routing group unreadable"
    return ""


def _material_issue(code,material,text):
    for line in text.splitlines():
        found=re.search(r"\bmaterial\s*[:#(]*\s+(.+)",line,re.I)
        if not found:
            continue
        seen=re.split(r"\s+(?:(?:has been|was|successfully)\s+)*(?:created|changed|saved|updated|maintained)\b",
                      found[1],maxsplit=1,flags=re.I)[0].strip(" .!)")
        if seen.lower() in ("created","saved","changed","was saved","was created","has been created","has been saved"):
            continue
        # OCR sometimes inserts spaces between characters or drops the STL space.
        def compact(value):
            return re.sub(r"\s+","",value.upper()).lstrip("0")
        if seen and compact(seen)!=compact(material):
            return f"Material mismatch: CSV {material}, OCR {seen[:75]}"
    return ""


def material_completed(row):
    """An explicit final status takes precedence even in an older, short CSV."""
    return cell(row,STATUS_COLUMN).split(" | [Check ",1)[0].casefold()=="completed"


def completed_flags(row):
    marks=[cell(row,i) for i in (12,13,14,15,16)]
    flags=[]
    for i,(code,value) in enumerate(zip(STEP_NAMES,marks)):
        done=value.casefold() in ("done",code.lower()+" done")
        done=done or _sap_result(i,value,cell(row,MATERIAL_COLUMN))
        if value and not done and not value.startswith(code+" "):
            if i!=4:
                raise ValueError(f"Column {'MNOPQ'[i]} already contains unrelated data. Nothing overwritten.")
        flags.append(done)
    if any(marks[:4]) or flags[4] or marks[4].startswith("MM02 "):
        return flags
    # Preserve the old sequential workflow when opening a legacy file.
    old = cell(row,11).casefold()
    count = {MM01_DONE_STATUS.casefold():1,"mm01 done":1,MMSC_DONE_STATUS.casefold():2,
             "mmsc done":2,CS01_DONE_STATUS.casefold():3,"cs01 done":3}.get(old,0)
    return [i<count for i in range(5)]


def planned_steps(row,settings=None):
    if material_completed(row):
        return (False,)*len(STEP_NAMES)
    settings=settings or SETTINGS
    enabled=(settings.run_mm01,settings.run_mmsc,settings.run_cs01,settings.run_ca01,settings.run_mm02)
    return tuple(on and not done for on,done in zip(enabled,completed_flags(row)))


def waiting_for_yes(comment):
    return comment in ("Review save MM01 - Expected one popup button 'Yes'.",
                       "Stopped MM01 - Save question detected but Yes/No/Cancel layout not confirmed. No click sent.")


def review_notes(comment):
    """Keep outstanding checks per transaction while L shows the latest result."""
    notes={}
    for item in comment.split(" | "):
        if waiting_for_yes(item):
            notes["MM01"]=item
        elif item.startswith("Review save "):
            match=re.match(r"Review save (MM01|MMSC|CS01|CA01|MM02)\b",item)
            if not match:
                raise ValueError(f"Unrecognized save review: {item}")
            notes[match.group(1)]=item
    return notes


def progress_comment(previous, message, flags):
    message=" ".join(str(message).split()).replace(" | "," / ")[:500]
    records=review_notes(previous)
    latest=review_notes(message)
    return " | ".join([message]+[records[name] for i,name in enumerate(STEP_NAMES)
                        if name in records and name not in latest and not flags[i]])


def mmsc_timed_out(note):
    return note=="Review save MMSC - MMSC save unconfirmed. Verify SAP before retrying."


CA01_PENDING="Review save CA01 - awaiting SAP confirmation"


def _prior_routing(number,material):
    """Require an exact pre-save target and a matching success from the same failed run."""
    csv_name=Path(SETTINGS.csv_file).name
    for path in sorted(LOG_DIR.glob("sap_mm01_*.log"),reverse=True):
        CONTROL.checkpoint()
        try:
            log=path.read_text(encoding="utf-8-sig",errors="replace")
        except OSError:
            continue
        for runlog in reversed(log.split("=== Run started from control panel ===")):
            if not re.search(r"Settings: csv="+re.escape(csv_name)+r"\s",runlog):
                continue
            sections=re.split(r"(?m)(?=^[^\n]*?INFO\s+Row \d+ material )",runlog)
            for part in reversed(sections[1:]):
                if not re.search(r"INFO\s+Row "+str(number)+r" material "+re.escape(material)+r", L-Q=",part):
                    continue
                if "CA01 clicking Save" not in part:
                    continue
                if ("plant="+repr(SETTINGS.plant) not in sections[0] or
                        "routing_ref="+SETTINGS.ca01_reference.strip()+" " not in sections[0] or
                        "overall_status="+SETTINGS.ca01_status.strip()+" " not in sections[0]):
                    return None
                if part.count("CA01 clicking Save")!=1:
                    return None
                before,after=part.split("CA01 clicking Save")
                if (f"CA01 verified operations Material {material} against initial field" not in before
                        or f"CA01 verified operations Plant = {SETTINGS.plant}" not in before
                        or CA01_PENDING not in before or not before.endswith(material+": ")):
                    return None
                if "CA01 Save clicked once. Verify routing in SAP before retrying." not in after:
                    return None
                clicks=re.findall(r"DEBUG\s+(?:click|hotkey|press|type)\s",after)
                if len(clicks)!=1 or "click" not in clicks[0] or "SAP status (red)" in after:
                    return None
                narrow=re.search(r"INFO\s+SAP status \((?:blue|green)\) ([^\n]+)",after)
                if not narrow or not re.fullmatch(r"[\w ]{1,30} was saved with group \d+ and material "+
                       re.escape(material)+r"\.?",narrow[1].strip(),re.I):
                    return None
                group=_read_group(narrow[1])
                readings=[x.split("\\n")[0] for x in re.findall(r"CA01 SAP status: '([^'\n]*)'",after)]
                positives=[x for x in readings if _save_wording("CA01",x)=="Routing saved"]
                if (len(positives)<2 or any(_read_group(x)!=group for x in positives)
                        or any(re.search(r"\b(?:not|failed|error|cannot|cancelled|rejected)\b",x,re.I) for x in readings)):
                    return None
                return group,positives[0],path.name
    return None


def _recover_prior_routing(number,row):
    material=cell(row,0)
    evidence=_prior_routing(number,material)
    if not evidence:
        raise RuntimeError(f"CA01 unconfirmed. Verify routing for {material} before setting P{number} to Done. No Save sent.")
    group,text,source=evidence
    issue=_material_issue("CA01",material,text)
    _flag("CA01",f"Recovered routing group {group} from {source}. {issue}".strip())
    _confirmed_message(f"Routing was saved with group {group}")
    logger.info("Row %d: recovered CA01 from %s without re-entry.",number,source)
    return "ok"


def pending_materials(rows,settings=None):
    settings=settings or SETTINGS
    first=max(FIRST_DATA_ROW,settings.first_row)
    last=min(len(rows),settings.last_row or len(rows))
    items=[]
    for number in range(first,last+1):
        row=rows[number-1]
        if not cell(row,MATERIAL_COLUMN):
            continue
        try:
            plan=planned_steps(row,settings)
        except ValueError as exc:
            raise ValueError(f"Row {number}: {exc}") from exc
        comment=cell(row,STATUS_COLUMN)
        if (settings.skip_done and comment) or not any(plan):
            continue
        for name,note in review_notes(comment).items():
            i=STEP_NAMES.index(name)
            if not plan[i]:
                logger.info("Row %d: %s is disabled or complete. Continuing selected steps.",number,name)
                continue
            if i==3 and note==CA01_PENDING and not any(plan[:3]) and not cell(row,15):
                logger.info("Row %s: read-only CA01 save review.",number)
                continue
            if i==2 and note in (CS_TIMEOUT,CS_WARNING) and not any(plan[:2]):
                logger.info("Row %s: read-only CS01 save review.",number)
                continue
            if i==1 and mmsc_timed_out(note) and not plan[0]:
                logger.info("Row %s: checking prior MMSC save without re-entry.",number)
                continue
            if i==0 and waiting_for_yes(note):
                if items:
                    raise RuntimeError(f"Resume row {number} first with its save dialog open.")
                continue
            raise RuntimeError(f"Row {number}: {note} Verify {name} in SAP before retrying it.")
        if any(c in cell(row,MATERIAL_COLUMN) for c in "\t\r\n"):
            raise RuntimeError(f"Invalid material in row {number}.")
        if plan[4] and cell(row,16) and not cell(row,16).startswith("MM02 "):
            raise ValueError(f"Row {number} column Q already has unrelated data. No changes made.")
        if plan[3]:
            ref=settings.ca01_reference.strip().upper()
            if not re.fullmatch(r"[A-Z0-9_./-]+",ref) or ref==cell(row,0).upper():
                raise ValueError(f"Check CA01 reference for row {number}. It must differ from Material.")
        if plan[0]:
            validate_row_weights(number,row)
        if plan[0] and not cell(row,REFERENCE_COLUMN):
            raise RuntimeError(f"CSV row {number} needs Copy From Material in H for MM01.")
        items.append((number,row))

    return items


def write_progress(rows,has_bom,number,comment,completed=None,*,elapsed=None):
    row=rows[number-1]
    updated=row.copy()
    flags=completed_flags(row)
    if completed is not None:
        comment=" ".join(comment.split()).replace(" | "," / ")
        if comment.startswith(("=","+","-","@")):
            comment="'"+comment
        if not _sap_result(completed,comment,cell(row,MATERIAL_COLUMN)):
            raise RuntimeError("Missing or ambiguous SAP save message. Verify in SAP before resuming.")
        flags[completed]=True
    updated.extend([""]*max(0,(17 if flags[4] else 16)-len(updated)))
    updated[11]=progress_comment(cell(row,11),comment,flags)
    for i,flag in enumerate(flags):
        if i==completed:
            updated[12+i]=comment
        elif flag and not cell(row,12+i):
            updated[12+i]="Done"  # Legacy L-only file with no recorded SAP message
    if completed is not None:
        if all(flags):
            # Commit the last transaction and final material state together.
            updated[STATUS_COLUMN]="Completed"
        else:
            # A partial run might leave an earlier failure in a disabled step.
            outstanding=[cell(updated,12+j) for j,code in enumerate(STEP_NAMES)
                         if not flags[j] and cell(updated,12+j).startswith(code+" ")]
            if outstanding:
                updated[STATUS_COLUMN]=progress_comment(cell(row,11),outstanding[0],flags)
    if (completed is None or not all(flags)) and material_completed(updated):
        # A transient SAP message must never become a final row marker.
        updated[STATUS_COLUMN]="SAP status - Completed"
    _apply_condition(row,updated,done=completed is not None and _selected_complete(flags,SETTINGS))
    _set_duration(updated,elapsed)
    pending=rows.copy()
    pending[number-1]=updated
    save_csv_rows(pending,has_bom)
    row[:]=updated
    logger.info("CSV row %d L-Q: %s",number,row[11:17])
    logger.info("Row %d Actual Condition: %s",number,cell(row,17) or "pending")
    EVENTS.emit("row",row=number,status=row[11],condition=cell(row,17),duration=cell(row,TIME_COLUMN),marks=[cell(row,j) for j in range(12,17)])


def before_sap_save():
    check_input_window()
    EVENTS.emit("step",text="Saving and waiting for SAP confirmation")
    if SAVE_CHECKPOINT is None:
        raise RuntimeError("No active CSV row. Save cancelled.")
    if ACTIVE_STATUS is not None and ACTIVE_STATUS.kind=="red":
        raise RuntimeError("SAP error: "+ACTIVE_STATUS.text)
    SAVE_CHECKPOINT()


# Status text is diagnostic. Only the transaction's own save checks can record completion.
ACTIVE_STATUS = None


def _status_patch(frame,sap):
    """Locate the colored SAP message icon and isolate its single line of text."""
    left=max(0,sap.left)
    bottom=min(frame.height,sap.top+sap.height)
    right=min(frame.width,sap.left+sap.width,left+1200)
    if right-left<240 or bottom<65:
        return None
    band=frame.crop((left,bottom-64,left+85,bottom)).convert("RGB")
    r,g,b=np.asarray(band,dtype=np.int16).transpose(2,0,1)
    colors=(("red",(r>145)&(r-g>70)&(r-b>60)),
            ("green",(g>100)&(g-r>18)&(g-b>35)),
            ("yellow",(r>165)&(((g>115)&(b<100)&(r>=g))|((g>145)&(np.abs(r-g)<50)&(np.minimum(r,g)-b>65)))),
            ("blue",(b>140)&(b-r>65)&(b-g>25)))
    for kind,mask in colors:
        ys=np.flatnonzero(mask.sum(axis=1)>=3)
        for group in reversed(np.split(ys,np.where(np.diff(ys)>2)[0]+1)):
            if not 7<=len(group)<=35:
                continue
            xs=np.flatnonzero(mask[group].sum(axis=0)>=2)
            if not 7<=len(xs)<=36 or xs[-1]-xs[0]>38 or xs[0]<5:
                continue
            size=max(len(group),len(xs))
            cy=bottom-64+int(round((group[0]+group[-1])/2))
            if not 10<=bottom-cy<=48:
                continue
            x=left+int(xs[-1])+max(3,round(size*.28))
            h=max(10,round(size*.70))
            strip=frame.crop((x,cy-h,right,cy+h+1)).convert("L")
            ink=np.asarray(strip)<145
            # End at the first long blank gap, before SAP branding and session data.
            columns=np.flatnonzero(ink.any(axis=0))
            if not len(columns) or columns[0]>size*2:
                continue
            letters=np.split(columns,np.where(np.diff(columns)>max(36,size*3))[0]+1)[0]
            if len(letters)<8:
                continue
            return kind,strip.crop((0,0,min(strip.width,int(letters[-1])+8),strip.height))
    return None


class TransactionStatus:
    def __init__(self,sap,update):
        self.sap=sap
        self.update=update
        self.previous=None
        self.kind=self.text=self.confirmation=""
        self.notes=[]
        try:
            self.observe(_capture_screen(),baseline=True)
        except Exception:
            logger.debug("No initial SAP status image",exc_info=True)

    def observe(self,frame,baseline=False):
        if foreground_title()[0]!=self.sap._hWnd:
            return
        patch=_status_patch(frame,self.sap)
        if not patch:
            self.previous=None
            return
        kind,strip=patch
        key=(kind,strip.size,strip.tobytes())
        if key==self.previous:
            return
        if baseline:
            self.previous=key
            return
        try:
            text=pytesseract.image_to_string(strip.resize((strip.width*3,strip.height*3)),
                                             lang="eng",config="--psm 7",timeout=3)
        except Exception:
            logger.warning("Could not read SAP message",exc_info=True)
            return
        text=" ".join(text.split()).replace(" | "," / ")[:420]
        if not re.search("[A-Za-z]{2}",text):
            return
        self.previous=key
        if text.startswith(("=","+","-","@")):
            text="'"+text
        if (kind,text)==(self.kind,self.text):
            return
        self.kind,self.text=kind,text
        logger.info("SAP status (%s) %s",kind,text)
        self.update(text)

    def success(self,i,material):
        # Prefer the same narrow status strip used in L. Wider OCR may include
        # unrelated footer lines. Never copy an intermediate green message.
        if i==0 and self.confirmation in ("Material created","Material saved"):
            return self.confirmation
        if i==2 and self.confirmation and "\n" not in self.confirmation:
            return self.confirmation
        if self.kind=="green" and _sap_result(i,self.text,material):
            return self.text
        for line in reversed(self.confirmation.splitlines()):
            if _sap_result(i,line,material):
                return line
        return " ".join(self.confirmation.split())


def _confirmed_message(bar):
    if ACTIVE_STATUS is not None:
        ACTIVE_STATUS.confirmation=str(bar).strip()


MAINTAINED_STATUS="Material already maintained for this transaction/event"


class AlreadyMaintained(RuntimeError):
    def __init__(self,dialog):
        super().__init__(MAINTAINED_STATUS)
        self.dialog=dialog


def _maintained_dialog(sap,image):
    """Only recognize the selected session's active Error window."""
    handle,title=foreground_title()
    key=session_key(sap.title)
    if not key or handle==sap._hWnd or normalize(title)!=normalize(key+" Error"):
        return None
    window=gw.getActiveWindow()
    if not window or window._hWnd!=handle:
        return None
    x,y,w,h=window.left,window.top,window.width,window.height
    if w<250 or h<95 or x<0 or y<0 or x+w>image.width or y+h>image.height:
        return None
    # Exclude the red focus brackets and right-hand decoration on the SAP error.
    for left,top,right,bottom in ((.087,.205,.84,.63),(.075,.175,.97,.72)):
        strip=image.crop((x+round(w*left),y+round(h*top),x+round(w*right),y+round(h*bottom))).convert("L")
        text=pytesseract.image_to_string(strip.resize((strip.width*2,strip.height*2)),
                                         lang="eng",config="--psm 6",timeout=4)
        words=" ".join(re.findall(r"[a-z]+",text.casefold()))
        if words=="material already maintained for this transaction event":
            return (handle,title) if foreground_title()==(handle,title) else None
    return None


def _org_cancel_point(image,anchor):
    """Check for the red X in the bottom right of the recognized SAP org dialog."""
    x,y,scale=anchor
    cx,cy=x+round(718*scale),y+round(291*scale)
    radius=round(12*scale)
    rgb=np.asarray(image.crop((cx-radius,cy-radius,cx+radius,cy+radius)).convert("RGB"),dtype=int)
    r,g,b=rgb.transpose(2,0,1)
    red=(r>145)&(r-g>70)&(r-b>65)
    if not .08<red.mean()<.42:
        return None
    yy,xx=np.nonzero(red)
    if abs(xx.mean()-radius)>3*scale or abs(yy.mean()-radius)>3*scale:
        return None
    return cx,cy


def _cancel_setup_popup(sap,current):
    """Only cancel a verified setup popup, never confirm a save or exit question."""
    if foreground_title()!=current or not sap_in_front(sap):
        return
    if normalize(current[1]).endswith("organizational levels"):
        image=_capture_screen()
        anchor=mm02_find(image,sap,"org")
        point=_org_cancel_point(image,anchor) if anchor else None
        if point and foreground_title()==current:
            CONTROL.checkpoint()
            if foreground_title()==current:
                logger.info("Closing Organizational Levels via verified Cancel at %s",point)
                click(*point)
            return
    if foreground_title()==current:
        press("esc")


def _leave_maintained(sap,dialog):
    """Acknowledge one exact duplicate error and wait through the MM01 dialog stack."""
    CONTROL.checkpoint()
    if _maintained_dialog(sap,_capture_screen())!=dialog or foreground_title()!=dialog:
        raise FieldVerificationError("MM01 error window changed. Check SAP before resuming.")
    key=session_key(sap.title)
    allowed={normalize(key+" "+t) for t in ("Organizational Levels","Select View(s)","Select Views")}
    press("enter")
    seen={dialog}
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    while CONTROL.now()<deadline:
        CONTROL.checkpoint()
        time.sleep(.25)
        current=foreground_title()
        handle,title=current
        if current in seen or not handle:
            continue
        if handle==sap._hWnd:
            if SCREEN_TITLE.rstrip(")") in normalize(title):
                time.sleep(.45)
                if foreground_title()==current:
                    logger.info("MM01 initial screen ready after duplicate material.")
                    return
            continue
        if session_key(title)!=key or normalize(title) not in allowed:
            break
        time.sleep(.35)
        if foreground_title()!=current:
            continue
        seen.add(current)
        _cancel_setup_popup(sap,current)
    raise FieldVerificationError("MM01 did not return to its initial screen. No further keys sent.")


def _next_setup_row(rows,number,settings):
    from dataclasses import replace
    for n in range(number+1,min(len(rows),settings.last_row or len(rows))+1):
        row=rows[n-1]
        if not cell(row,0) or material_completed(row) or cell(row,11).startswith("Material already maintained for this"):
            continue
        if settings.skip_done and cell(row,11):
            continue
        if review_notes(cell(row,11)) or any(completed_flags(row)):
            continue
        setup_candidate(rows,replace(settings,first_row=n,last_row=n))
        return n,row
    return None


def screenshot():
    """Fast full-screen grab (no OCR) with pause/stop checkpoint and preview event."""
    CONTROL.checkpoint()
    if SAP_WINDOW is not None:
        ensure_sap_active(SAP_WINDOW)
    image = _capture_screen()
    if ACTIVE_STATUS is not None:
        if getattr(ACTIVE_STATUS,"mm01_pending",False):
            dialog=_maintained_dialog(SAP_WINDOW,image)
            if dialog:
                raise AlreadyMaintained(dialog)
        ACTIVE_STATUS.observe(image)
        if ACTIVE_STATUS.kind=="red":
            raise RuntimeError("SAP error: "+ACTIVE_STATUS.text)
    EVENTS.emit("screen", image=image)
    if SETTINGS.save_screens:
        SETTINGS.screens_dir.mkdir(parents=True, exist_ok=True)
        image.save(SETTINGS.screens_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}.png")
    return image


def capture_ocr():
    image = screenshot()
    # Always take a live screenshot (including status and focus checks).
    # Only reuse full-screen OCR for an exact repeat within the current step.
    screen_key = (image.mode, image.size, OCR_SCALE, image.tobytes())
    cached = getattr(_worker, "ocr_cache", None)
    if cached and time.monotonic() < cached[0] and screen_key == cached[1]:
        logger.debug("Unchanged screen. Reusing full-screen OCR.")
        return image, [w.copy() for w in cached[2]], [line.copy() for line in cached[3]]
    started = time.perf_counter()
    ocr_image = cv2.resize(
        np.array(image), None, fx=OCR_SCALE, fy=OCR_SCALE, interpolation=cv2.INTER_CUBIC
    )
    data = pytesseract.image_to_data(
        ocr_image,
        lang="eng",
        config="--psm 11",
        output_type=Output.DICT,
    )
    words = []
    grouped = {}
    for index, text in enumerate(data["text"]):
        text = text.strip()
        if not text:
            continue
        word = {
            "text": text,
            "left": int(data["left"][index] / OCR_SCALE),
            "top": int(data["top"][index] / OCR_SCALE),
            "width": int(data["width"][index] / OCR_SCALE),
            "height": int(data["height"][index] / OCR_SCALE),
        }
        words.append(word)
        key = (
            data["block_num"][index],
            data["par_num"][index],
            data["line_num"][index],
        )
        grouped.setdefault(key, []).append(word)

    lines = []
    for line_words in grouped.values():
        line_words.sort(key=lambda word: word["left"])
        left = min(word["left"] for word in line_words)
        top = min(word["top"] for word in line_words)
        right = max(word["left"] + word["width"] for word in line_words)
        bottom = max(word["top"] + word["height"] for word in line_words)
        lines.append(
            {
                "text": " ".join(word["text"] for word in line_words),
                "left": left,
                "top": top,
                "width": right - left,
                "height": bottom - top,
            }
        )
    if lines and ACTIVE_STATUS is not None:
        _worker.ocr_cache = (time.monotonic()+3, screen_key, [w.copy() for w in words], [line.copy() for line in lines])
    else:
        _worker.ocr_cache = None
    logger.debug("screen OCR: %d lines in %.2fs", len(lines), time.perf_counter() - started)
    return image, words, lines


def normalize(text):
    text = " ".join(text.casefold().split())
    return re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", text)


def similarity(actual, expected):
    actual_text = re.sub(r"[^a-z0-9]", "", actual.casefold())
    expected_text = re.sub(r"[^a-z0-9]", "", expected.casefold())
    return SequenceMatcher(None, actual_text, expected_text).ratio()


def find_line_containing(lines, fragment):
    fragment = normalize(fragment)
    found = [line for line in lines if fragment in normalize(line["text"])]
    if not found:
        return None
    return min(found, key=lambda line: (line["top"], line["left"]))


def screen_regions(lines):
    """Return the y boundaries used to tell the main fields from the menu bar
    and from the 'Copy from...' group box."""
    title = find_line_containing(lines, SCREEN_TITLE)
    section = find_line_containing(lines, COPY_FROM_SECTION)
    title_bottom = title["top"] + title["height"] if title else 90
    section_bottom = section["top"] + section["height"] if section else None
    return title_bottom, section_bottom


def find_label(lines, labels, copy_from=False, anywhere=False):
    accepted = {normalize(label) for label in labels}
    title_bottom, section_bottom = screen_regions(lines)
    found = [
        line
        for line in lines
        if normalize(line["text"]) in accepted and (anywhere or line["top"] > title_bottom)
    ]
    found.sort(key=lambda line: (line["top"], line["left"]))
    if anywhere:
        pass
    elif copy_from:
        if section_bottom is not None:
            found = [line for line in found if line["top"] > section_bottom]
        else:
            # Header not read by OCR: the Copy from field is the lower duplicate label.
            found = [line for line in found[1:] if line["top"] > found[0]["top"] + 60] if found else []
    elif section_bottom is not None:
        found = [line for line in found if line["top"] < section_bottom]
    if not found:
        visible = " | ".join(line["text"] for line in lines)
        raise RuntimeError(
            f"Could not locate label {labels[0]!r}. Visible OCR: {visible[:700]}"
        )
    return found[0]


def find_label_pattern(lines, pattern, description):
    """Label whose normalized OCR text matches a regex (for labels that OCR
    renders with small variations, e.g. 'Gruppierung Level 3')."""
    found = [line for line in lines if pattern.search(normalize(line["text"]))]
    if not found:
        raise RuntimeError(f"Could not locate label {description!r}.")
    found.sort(key=lambda line: (line["top"], line["left"]))
    return found[0]


# ---------------------------------------------------------------------------
# Field geometry
# ---------------------------------------------------------------------------
def border_mask(array):
    """SAP GUI (Blue Crystal) draws input borders in neutral grey (~150-180)."""
    pixels = array.astype(np.int16)
    low = pixels.min(axis=2)
    high = pixels.max(axis=2)
    return (low >= 135) & (high <= 195) & ((high - low) <= 12)


def vertical_run(mask, x, y):
    height = mask.shape[0]
    if not mask[y, x]:
        return None
    top = y
    while top - 1 >= 0 and mask[top - 1, x]:
        top -= 1
    bottom = y
    while bottom + 1 < height and mask[bottom + 1, x]:
        bottom += 1
    return top, bottom


def find_field_rect_by_border(image, label, min_width=20):
    array = np.array(image)
    mask = border_mask(array)
    center_y = int(label["top"] + label["height"] / 2)
    start_x = label["left"] + label["width"] + 4
    max_x = min(mask.shape[1] - 1, start_x + 500)

    left_edge = None
    for x in range(start_x, max_x):
        for y in (center_y, center_y - 2, center_y + 2):
            run = vertical_run(mask, x, y)
            if run and 14 <= run[1] - run[0] + 1 <= 48:
                left_edge = (x, run[0], run[1])
                break
        if left_edge:
            break
    if not left_edge:
        return None

    x0, y0, y1 = left_edge
    height = y1 - y0 + 1
    for x in range(x0 + min_width, min(mask.shape[1] - 1, x0 + 900)):
        if min_width < 20 and mask[y0:y1+1, x].mean() >= .78:
            return (x0, y0, x - x0 + 1, height)
        run = vertical_run(mask, x, center_y)
        if run and abs((run[1] - run[0] + 1) - height) <= 4 and abs(run[0] - y0) <= 3:
            return (x0, y0, x - x0 + 1, height)
    return None


def find_field_rect_by_contour(image, label):
    gray = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 45, 130)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    label_center_y = label["top"] + label["height"] / 2
    candidates = []
    for contour in contours:
        perimeter = cv2.arcLength(contour, True)
        polygon = cv2.approxPolyDP(contour, 0.02 * perimeter, True)
        if len(polygon) != 4 or not cv2.isContourConvex(polygon):
            continue
        x, y, width, height = cv2.boundingRect(polygon)
        if width < 70 or height < 14 or height > 48 or width / height < 2.5:
            continue
        if x <= label["left"] + label["width"] + 4:
            continue
        if abs(y + height / 2 - label_center_y) > max(12, label["height"]):
            continue
        candidates.append((x, y, width, height))
    if not candidates:
        return None
    return min(candidates, key=lambda rect: (rect[0], abs(rect[1] + rect[3] / 2 - label_center_y)))


def grid_mask(array):
    """Table grid lines in SAP ALV/table controls: light blue-grey (~191,201,213)."""
    pixels = array.astype(np.int16)
    r, g, b = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    bluish = (abs(r - 191) <= 18) & (abs(g - 201) <= 18) & (abs(b - 213) <= 18)
    return bluish | border_mask(array)


def find_table_cell(image, label):
    """Cell of the next table column on the label's row (e.g. the 'Value' cell
    beside a characteristic name). Grid lines span the whole table, so the
    bordered-box detector cannot be used here."""
    mask = grid_mask(np.array(image))
    height, width = mask.shape
    center_y = int(label["top"] + label["height"] / 2)

    def is_vertical_line(x):
        return all(0 <= y < height and mask[y, x] for y in (center_y - 5, center_y, center_y + 5))

    start_x = label["left"] + label["width"] + 2
    x0 = next((x for x in range(start_x, min(width - 1, start_x + 400)) if is_vertical_line(x)), None)
    if x0 is None:
        return None
    x1 = next((x for x in range(x0 + 30, min(width - 1, x0 + 900)) if is_vertical_line(x)), None)
    if x1 is None:
        return None
    mid_x = (x0 + x1) // 2
    top = center_y
    while top - 1 > 0 and not mask[top - 1, mid_x] and center_y - top < 30:
        top -= 1
    bottom = center_y
    while bottom + 1 < height and not mask[bottom + 1, mid_x] and bottom - center_y < 30:
        bottom += 1
    return (x0 + 1, top, x1 - x0 - 1, bottom - top + 1)


def find_toolbar_icons(image, title_line):
    """Centers of the icons in the application toolbar directly under a
    screen title (e.g. the two icons under 'Classification')."""
    array = np.array(image).astype(np.int16)
    y0 = title_line["top"] + title_line["height"] + 12
    y1 = y0 + 40
    x_max = min(array.shape[1], 320)
    band = array[y0:y1, 10:x_max]
    background = np.median(band.reshape(-1, 3), axis=0)
    ink = (np.abs(band - background).sum(axis=2) > 90).any(axis=0)
    icons, start = [], None
    for index, has_ink in enumerate(list(ink) + [False]):
        if has_ink and start is None:
            start = index
        elif not has_ink and start is not None:
            if index - start >= 8:
                icons.append((10 + (start + index) // 2, (y0 + y1) // 2))
            start = None
    return icons


def find_field_rect(image, label, reference_rect=None):
    rect = find_field_rect_by_border(image, label) or find_field_rect_by_contour(image, label)
    if rect:
        return rect
    if reference_rect:
        center_y = label["top"] + label["height"] / 2
        return (
            reference_rect[0],
            round(center_y - reference_rect[3] / 2),
            reference_rect[2],
            reference_rect[3],
        )
    raise RuntimeError(f"Could not detect the input box beside {label['text']!r}.")


def locate_field(image, lines, labels, copy_from=False, anywhere=False):
    label = find_label(lines, labels, copy_from=copy_from, anywhere=anywhere)
    reference_rect = None
    # On the initial screen all boxes share the Material box's x/width, so it
    # can serve as a fallback; other screens have no such alignment.
    on_initial_screen = not anywhere and find_line_containing(lines, SCREEN_TITLE) is not None
    if on_initial_screen and (copy_from or normalize(labels[0]) != "material"):
        try:
            reference_label = find_label(lines, ["Material"])
            reference_rect = find_field_rect_by_border(image, reference_label)
        except RuntimeError:
            reference_rect = None
    return label, find_field_rect(image, label, reference_rect)


def field_crop(image, rect):
    x, y, width, height = rect
    # Wide boxes end with a search-help button area; narrow ones do not.
    right_margin = 25 if width > 120 else 3
    return np.array(image.crop((x + 2, y + 1, x + width - right_margin, y + height - 1)))




def click_rect(rect, x_offset=None):
    x, y, width, height = rect
    click_x = x + (width // 2 if x_offset is None else x_offset)
    click(click_x, y + height // 2)
    time.sleep(0.2)


# ---------------------------------------------------------------------------
# Field actions
# ---------------------------------------------------------------------------
# OCR look-alikes in SAP's monospace field font (G/6, B/8, S/5, O/0, ...).
CONFUSABLE = str.maketrans({
    "O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "S": "5",
    "G": "6", "B": "8", "Z": "2", "T": "7", "A": "4",
})


def identifier_score(actual, expected):
    actual_text = re.sub(r"[^A-Z0-9]", "", actual.upper()).translate(CONFUSABLE)
    expected_text = re.sub(r"[^A-Z0-9]", "", expected.upper()).translate(CONFUSABLE)
    return SequenceMatcher(None, actual_text, expected_text).ratio()


def value_score(actual, expected, kind):
    if kind == "text":
        return similarity(actual, expected)
    return identifier_score(actual, expected)


def read_field_best(image, rect, kind, expected):
    """OCR a field crop with progressively more expensive passes; stop as soon
    as a reading matches the expected value. Returns (best_text, best_score)."""
    crop = field_crop(image, rect)
    key = (tuple(rect), kind, expected, crop.shape, crop.tobytes())
    cached = getattr(_worker, "field_read", None)
    if cached and time.monotonic() < cached[0] and key == cached[1]:
        logger.debug("Unchanged field. Reusing exact OCR match.")
        return cached[2]
    _worker.field_read = None
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    whitelist = ""
    if kind == "identifier":
        whitelist = "-c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-/.,"
    threshold = verify_threshold(kind)
    best_text, best_score = "", 0.0
    passes = [(otsu, 7), (gray, 7), (otsu, 8)]
    for source, psm in passes:
        enlarged = cv2.resize(source, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
        enlarged = cv2.copyMakeBorder(enlarged, 25, 25, 25, 25, cv2.BORDER_CONSTANT, value=255)
        text = pytesseract.image_to_string(
            enlarged, lang="eng", config=f"--psm {psm} {whitelist}".strip()
        ).strip()
        if not text:
            continue
        score = value_score(text, expected, kind)
        if score > best_score:
            best_text, best_score = text, score
        if best_score >= threshold:
            break
    if ACTIVE_STATUS is not None and best_text and best_text == expected:
        _worker.field_read = (time.monotonic()+3, key, (best_text, best_score))
    return best_text, best_score


def verify_threshold(kind):
    return 0.85 if kind == "text" else 0.9


def verify_rect(rect, value, kind):
    """Re-grab the screen (no full OCR) and check the box content."""
    image = screenshot()
    text, score = read_field_best(image, rect, kind, value)
    return text, score >= verify_threshold(kind)


def read_selected_value(copy_key="c"):
    """Clear the paste source before selecting, retaining SAP auto-copy if available."""
    pyperclip.copy("")
    if pyperclip.paste():
        raise FieldVerificationError("Clipboard could not be cleared for SAP verification.")
    press("end")
    hotkey("shift", "home")
    hotkey("ctrl", copy_key)
    until = CONTROL.now() + .65
    while CONTROL.now() < until:
        CONTROL.checkpoint()
        copied = pyperclip.paste()
        if copied:
            return copied.strip()
        time.sleep(.035)
    return ""


def _underscore_match(frame,rect,expected,seen):
    """Require exact letters/digits and a visible low stroke at every separator."""
    expected=expected.upper()
    seen=seen.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+(?:_[A-Z0-9]+)+",expected):
        return False
    if not seen or seen.replace("_","")!=expected.replace("_",""):
        return False
    # Reject OCR separators at positions incompatible with the expected value.
    if not re.fullmatch(expected.replace("_","_?"),seen):
        return False
    # Work from the original pixels. Ignore SAP's beveled field border.
    x,y,w,h=rect
    if w<20 or h<13:
        return False
    pixels=np.asarray(frame.crop((x+3,y+3,x+w-3,y+h-2)).convert("L"))
    for threshold in (145,180):
        ink=pixels<threshold
        ys,xs=np.nonzero(ink)
        if len(xs)<8:
            continue
        start,end=int(xs.min()),int(xs.max())+1
        pitch=(end-start)/len(expected)
        if not 4<=pitch<=h*.8:
            continue
        # The main character band excludes the thin lines below the baseline.
        main=np.flatnonzero(ink.sum(axis=0)>=max(3,round(pitch*.33)))
        if len(main)<2:
            continue
        body=np.flatnonzero(ink[:,main].any(axis=1))
        if len(body)<5:
            continue
        baseline=int(body[-1])
        good=True
        for i,ch in enumerate(expected):
            lo=round(start+(i+.15)*pitch)
            hi=round(start+(i+.85)*pitch)
            cell=ink[:,lo:hi]
            if ch!="_":
                if cell[:baseline+1].sum()<3:
                    good=False
                    break
                continue
            low=cell[baseline+1:]
            if cell[:baseline+1].any() or not low.size or low.sum(axis=1).max()<.8*(hi-lo):
                good=False
                break
        if good:
            logger.info("Verified all %d underscore positions in SAP field image.",expected.count("_"))
            return True
    return False


def _smooth_id_match(gray,value):
    """Try antialiased text when hard thresholding loses parts of 5, 8 or B."""
    if not re.fullmatch(r"[A-Za-z0-9]{5,40}",value):
        return False
    from PIL import Image, ImageOps
    yy,xx=np.nonzero(gray<145)
    if len(xx)<5:
        return False
    # Include all ink, never crop to the expected ID length.
    im=Image.fromarray(gray).crop((int(xx.min()),int(yy.min()),int(xx.max()+1),int(yy.max()+1)))
    im=ImageOps.autocontrast(im)
    for scale,mode in ((4,7),(3,13)):
        CONTROL.checkpoint()
        enlarged=im.resize((im.width*scale,im.height*scale),Image.Resampling.LANCZOS)
        sample=ImageOps.expand(enlarged,border=20,fill=255)
        result=pytesseract.image_to_string(sample,lang="eng",config=f"--psm {mode}",timeout=3)
        if result.strip().upper()==value.upper():
            return True
    return False



class FieldVerificationError(RuntimeError):
    """An uncertain field is an automation problem. Do not move to another row."""


# 10 x 16 grayscale character samples from SAP material and numeric fields.
# Never substitute OCR look-alikes by spelling alone.
_ID_TILES = {
    '3': 'eJxtxj0OAUEYAFCKbSR+boJEu0dwASWtRqNVUSocwAXcQL0JyRYqjSgmGd/vjJmdTfQklF71iL4QxTGzT4YwvoSBpUIivkybrUFBqOfunmXT/gwsQPTjo6Snqso6v7HWUPYafRNTsFD7x2J4D2Cr6IKZb1XUKrDOljHsJgXbVecqTg+jLMtPhPLD/G9vxFx+TA==',
    'G': 'eJxtjDEKwkAUBUFj5QmscgMLCYikEL2AVl7Fe4j3EEQ8QUBQxGApFtnN/vf3Zzerna2LtVMNUwyDf4AB8xH4Gi6aMsQeHmydSKyW+T4bJdkmV+6cF6Lf26H3y30j2hqjyvRJNdCIv2XBcvUKujmlmh6DpNtZu8VBpG6vU9BxXDC3u3kbqnLST3qrC+KaQGz/8wWN+3vI',
    '0': 'eJxtwT0OAUEUAGDhNNYhNCqFSqLxk2wjcQEqtZIQpUtodk+gk6iXZHbnzbx5783MbpyARuf7EBHtF6KupTIWAnNQTQwozBxZTr32vGRuYLcP7jZi0uUA3s5Mrqa+L4qAbnpWIUvAAadbJXkCuvLLNepHn8Tb1YHl1S101MPMkz1urLnMGiJyaaszfjqhH6Y/PvqNfsA=',
    '8': 'eJx1w0EKAVEYB3BS7mBh5wSoSZIs2FlaTrmCE7iJtY0tG2VFU2yUlDKmed77vu//3sy8cQMu4Fc/JmYmol92GXutUDAJpNDWgNn0K7VQW2VouINbhVpL1HsnpWk+iuzV2JT6NIldjnPQCboHSqxZ3D/YL8mpaIBcbq0rcJx7V+bTp4/T0VawHlvlzaVdr85ST4CwCP74Ah41fLE=',
    '5': 'eJxtw0EOAUEQBdAZExmnEUs3sHAMkWArDiGxFBLhElbDVYREdFfVr+oe3TdgYeklj5iImb/VgoVgbYIq4cFefVKddcuqGt8BXewlgdnjNj+9hM0k6PRAGhxZTJOiLjo7JwRxMWN0jT6Tb7NsluDnG0FkvTLb9hvBsW5U6Dwse4MLiPEj+OMDWeN9NQ==',
    '2': 'eJx7/uz5s+cg9PzFizvvgdTjr8+fPvv66uWzD89ePH32+JgVA3/9o2cvXj9Qm/r4hHvF+/evOyo+vXt+yuLlyyfvgLqervN5+fLd09evX1+y2vvy5bN7b+9ftN30/OWzt4/eHLc48Pb9qydPXi4zu/b0/ctXT18Xxd16+ei40+vnz11YOFgYWXVevXoJBQgWMgAA8r198w==',
    '1': 'eJx79vz5MyACgqcf3j149fwVELz48PTFmzevgaynD16ssygGid0/Yd+9uhzEevny6Ys1lRDWgycbSyGsjy/WhrwCM9882egHYrx58uzVDp8n34Csd89fbPV48fTlq9fvnj5a7/7mLVDZEX4GDnZGprlvXryEglcvsQAA2euDGg==',
    '7': 'eJx79uTli5evXr16+fLNo5dvXr9+/fb164/vnr5+8u75qye3n2xiYWVgYuK99fr1Gs+n71/f1bj8CgRevtgQ+A7MevI0cz6E9f6x9tW3YNabjT5P37wAsV7nTH/y+imI9Uh135NHz0Gs7ZqvHj4Dy6YUPX/6+sVLvAAAbqGDUQ==',
    'B': 'eJx7+RIGPrx98/r16w9PHr56+e7FixcvX715/fL5y1dA8PrVm3cXRJiZGRn5Jn1/+vSRxq37j9bzbnz+9JHSlTe3X2VPBbK0zj96vEx+M5ClyMbGzlTw+sOb+2rnXj5906b99MlDrbMfX7966Lrt4z3V8/ffvloifumYLBMLEwOr3tanL1++ANv/4sVLLAAAZ3R0yg==',
    '9': 'eJw1zTEKwlAQBFBI8SuPIaQQvEUaG5uIpBVygFTiCbyAB5CApaWHsPAUWmgnCcS/f3dnXQKZ6jHFjIiw6BiYR9IAF2AK8o7rLKs6YkWz/eK9J1HkT1BqrwxbfED9+RiBZvPT03IdFboLob6VAywxhNtD9Dkz9PO7Kxm9igt5swqz6qFG461/KiZhkvMPmEiH5w==',
}


def _sap_id_pixels(frame,rect,expected,observed):
    """Require fixed pitch, no extra ink, and a positive glyph match at each discrepancy."""
    import base64, zlib
    expected=expected.upper()
    observed=observed.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{5,40}",expected) or len(expected)!=len(observed):
        return False
    if not re.fullmatch(r"[A-Z0-9]+",observed):
        return False
    differences=[i for i,ch in enumerate(expected) if observed[i]!=ch]
    if not differences or any(expected[i] not in _ID_TILES for i in differences):
        return False
    x,y,w,h=rect
    if not 23<=h<=28 or 10*len(expected)+7>w:
        return False
    pixels=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
    refs={c:np.frombuffer(zlib.decompress(base64.b64decode(_ID_TILES[c])),np.uint8).astype(float)
          for c in set(expected) if c in _ID_TILES}
    for top in (4,3,5,2,6):
        for left in (4,3,5,2,6):
            end=left+10*len(expected)
            if end>w-2:
                continue
            strip=pixels[top:top+16]
            if np.any(strip[:,2:left]<130) or np.any(strip[:,end:w-2]<130):
                continue
            cells=strip[:,left:end].reshape(16,len(expected),10).transpose(1,0,2)
            if any(np.count_nonzero(tile<145)<4 for tile in cells):
                continue
            # Check all available reference characters at one shared alignment.
            for ch,tile in zip(expected,cells):
                if ch not in refs:
                    continue
                a=tile.astype(float).ravel()
                b=refs[ch]
                a=a-a.mean()
                b=b-b.mean()
                score=float(a@b)/max(1.,float(np.linalg.norm(a)*np.linalg.norm(b)))
                if score<.957:
                    break
            else:
                logger.info("SAP ID %s verified from field pixels at positions %s (OCR %s)",
                            expected,[i+1 for i in differences],observed)
                return True
    return False


def exact_field(frame, rect, value):
    text, _ = read_field_best(frame, rect, "identifier", value)
    if text.strip().upper() == value.upper() or _underscore_match(frame,rect,value,text) or _sap_id_pixels(frame,rect,value,text):
        return True, value
    # Re-read the same pixels, not a re-paste. Crop the unused width so a
    # leading digit isn't clipped by segmentation or joined to a box border.
    gray = cv2.cvtColor(field_crop(frame, rect),cv2.COLOR_RGB2GRAY)
    for cutoff, mode in ((145,7),(185,8)):
        bw = cv2.threshold(gray,cutoff,255,cv2.THRESH_BINARY)[1]
        ink = cv2.findNonZero(255-bw)
        if ink is None:
            break
        x,y,w,h = cv2.boundingRect(ink)
        crop = cv2.resize(bw[y:y+h,x:x+w],None,fx=6,fy=6,interpolation=cv2.INTER_NEAREST)
        crop = cv2.copyMakeBorder(crop,24,24,24,24,cv2.BORDER_CONSTANT,value=255)
        chars = "0123456789" if value.isdigit() else "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./"
        alt = pytesseract.image_to_string(crop,lang="eng",
            config=f"--psm {mode} -c tessedit_char_whitelist={chars}").strip()
        if alt.upper()==value.upper() or _underscore_match(frame,rect,value,alt) or _sap_id_pixels(frame,rect,value,alt):
            return True,value
    if _smooth_id_match(gray,value):
        return True,value
    return False,text


def field_signature(frame,rect):
    # Keep a visual check after Tab, independent of clipboard availability.
    gray = cv2.cvtColor(field_crop(frame,rect),cv2.COLOR_RGB2GRAY)
    return gray < 130


def verify_unchanged(frame,rect,value,signature):
    current = field_signature(frame,rect)
    if current.shape == signature.shape and np.array_equal(current,signature):
        return True
    return exact_field(frame,rect,value)[0]


def _toolbar_match(frame,region,encoded,limit):
    import base64
    x,y,w,h=region
    gray=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
    sample=cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)
    best=None
    for scale in (1,1.25,1.5,2,.9,1.1,1.75):
        probe=cv2.resize(sample,None,fx=scale,fy=scale)
        ph,pw=probe.shape
        if ph>h or pw>w:
            continue
        scores=cv2.matchTemplate(gray,probe,cv2.TM_CCOEFF_NORMED)
        _,peak,_,(u,v)=cv2.minMaxLoc(scores)
        if peak>=limit and (best is None or peak>best[0]):
            best=(peak,x+u+pw//2,y+v+ph//2,scale)
    return best


def _command_box(frame):
    sap=SAP_WINDOW
    if sap is None or foreground_title()[0]!=sap._hWnd:
        raise FieldVerificationError("SAP command field unavailable. Check the active session.")
    x,y=max(0,sap.left),max(0,sap.top)
    hit=_toolbar_match(frame,(x,y+30,125,140),"iVBORw0KGgoAAAANSUhEUgAAABYAAAAXCAAAAAAqg+BCAAAB6klEQVQoFSXBO2hTURgA4P8/59x7btImJYTWJEWjaesDFAdBcZHipFBxkCqOToI4aEoFLejY1AduguIgPgbRxUFQuhQpBSm4aMVSSE1jY4aE5p2be875j5Z+HyrYZg0JboAHLmr4DxVYACgs/oJKM3UUxtMtCYxQW63lm2/pgXa/06vT2vhl2w0x1BYVvV1OxcgVQZM2Tp1njkbUYHLgZ0h1/ajUslZM3PCoh4ZeF2CYegFFsLHV2zs2fzhyTiAV7h8RGqwFVCUZuiZny8HcEJrnlQS1BFrqttt3bOzjV8+MXMTg3Z9wuONLS3arNqv6Py/RwPAkqqmDHafi9jFqbMykRCmX4bo3jer6sWL9DP8U8ZqTh3w7J+P9ZukZquyJleCus/IwMnGWP1HrGeHaH49R3xrLM28qXFeDML+Ag07I8L8zSLf3bHbjWVGlVHvhi4ij57uNaQzel2WnEs0KTusP9hsHI0UxegHN2qPjrFZI3GyF78VCgCCXdS6Bhl5+lyPmd8Kh1VGLkPy5LzbBUXe9p35zt2oEItruk0F56IqrXTSgX/DVA7zqq7jkTTefvsqQoUHL7OKrZFJJr7oZLl06TYwBGgBmqfMhr9o8nnFP7iKLCGgAMGCMk5JWc4taAAIgwQ6EbRZ2/ANf7u2vJ/9WTQAAAABJRU5ErkJggg==",.78)
    if not hit:
        raise FieldVerificationError("SAP command toolbar not found. No command sent.")
    _,cx,cy,scale=hit
    # Require the dropdown arrow as well as the green Enter icon.
    arrow=frame.crop((cx+round(180*scale),cy-round(6*scale),
                      cx+round(200*scale),cy+round(6*scale))).convert("L")
    if (np.asarray(arrow)<125).sum()<4:
        raise FieldVerificationError("Expand the SAP command field before running.")
    return (cx+round(28*scale),cy-round(9*scale),round(151*scale),round(18*scale))


def _command_ink(rect):
    frame=screenshot()
    if _command_box(frame)!=rect:
        raise FieldVerificationError("SAP command toolbar moved. No command submitted.")
    x,y,w,h=rect
    pixels=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
    return np.flatnonzero((pixels<130).any(axis=0))


def _select_command(guard,expected=None):
    """Select the current command directly, even when it contains a material ID."""
    guard()
    rect=_command_box(screenshot())
    if expected is not None and rect!=expected:
        raise FieldVerificationError("SAP command box moved. No replacement sent.")
    guard()
    click_rect(rect,x_offset=max(3,round(rect[3]*.3)))
    guard()
    ink=_command_ink(rect)
    occupied=len(ink)>0 and int(ink[-1]-ink[0]+1)>max(2,round(rect[3]/8))
    guard()
    hotkey("ctrl","a")
    time.sleep(.15)
    guard()
    # SAP auto-copy may replace clipboard contents on selection. Stage the
    # transaction only after this selection, never before it.
    return rect,occupied


def _check_replaced_command(rect,guard,value):
    """Read back an occupied box independently of the original paste source."""
    for attempt in range(2):
        guard()
        if _command_box(screenshot())!=rect:
            raise FieldVerificationError("SAP command field moved. No Enter sent.")
        guard()
        pyperclip.copy("")
        if pyperclip.paste():
            raise FieldVerificationError("Command clipboard could not be cleared. No Enter sent.")
        guard()
        hotkey("ctrl","a")
        time.sleep(.10)
        guard()
        hotkey("ctrl","c")
        copied=""
        for _ in range(12):
            time.sleep(.06)
            guard()
            copied=pyperclip.paste()
            if copied:
                break
        guard()
        press("end")
        if copied.casefold()==value.casefold():
            logger.info("SAP command replacement verified: %s",value)
            return
        if attempt==0:
            logger.warning("SAP command replacement not confirmed. Retrying Ctrl+A and Ctrl+V once.")
            _select_command(guard,rect)
            pyperclip.copy(value)
            guard()
            if pyperclip.paste()!=value:
                raise FieldVerificationError("Clipboard changed during command retry. No Enter sent.")
            hotkey("ctrl","v")
            time.sleep(.45)
    raise FieldVerificationError("SAP command replacement could not be verified. No Enter sent.")


def _command_shape(rect,guard):
    """Measure a single command independently of the field's insertion point."""
    guard()
    ink=_command_ink(rect)
    guard()
    width=rect[2]
    span=int(ink[-1]-ink[0]+1) if len(ink) else 0
    if span<=max(2,round(rect[3]/8)):
        return "blank"
    if span>width*.60:
        raise FieldVerificationError("Extra text in SAP command box. No Enter sent.")
    if span>=width*.22 and len(ink)>=width*.11:
        return "single"
    return "partial"


def _wait_command(rect,guard):
    """Wait for SAP redraws without reading characters or sending more keys."""
    stable=0
    blank=True
    for _ in range(20):
        shape=_command_shape(rect,guard)
        if shape!="blank":
            blank=False
        stable=stable+1 if shape=="single" else 0
        if stable==2:
            return True
        time.sleep(.15)
    if not blank:
        raise FieldVerificationError("SAP command is partial or changing. No retry or Enter sent.")
    return False


def _command_visible(rect,guard,value):
    if _wait_command(rect,guard):
        return
    # A missed paste is different from an ambiguous or delayed display.
    # Refocus only the original command box and recheck before keyboard input.
    guard()
    if _command_box(screenshot())!=rect:
        raise FieldVerificationError("SAP command box moved. No retry sent.")
    guard()
    click_rect(rect,x_offset=max(3,round(rect[3]*.3)))
    guard()
    press("home")
    time.sleep(.25)
    if _command_shape(rect,guard)=="blank":
        time.sleep(.2)
        if _command_shape(rect,guard)=="blank":
            logger.warning("SAP command box stayed empty. Typing %s once without clipboard.",value)
            guard()
            type_text(value.lower(),interval=.09)
            time.sleep(.3)
    if not _wait_command(rect,guard):
        raise FieldVerificationError("SAP command field is still blank. No Enter sent. Check SAP input focus.")


def _settle_navigation(code,guard):
    """Wait without sending input. The individual handlers still verify each form."""
    expected={"MM01":"create material (initial screen", "MM02":"change material (initial screen",
              "MMSC":MMSC_INITIAL_TITLE, "CS01":CS01_INITIAL_TITLE, "CA01":"create routing"}
    # Avoid classifying the previous transaction's status while SAP repaints.
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    red_since=None
    last_title=None
    ready_since=None
    while True:
        guard()
        frame=_capture_screen()
        guard()
        title=foreground_title()[1]
        if title!=last_title:
            logger.info("%s after Enter · SAP window %r",code,title)
            last_title=title
            ready_since=None
        current=normalize(title)
        patch=_status_patch(frame,SAP_WINDOW)
        now=CONTROL.now()
        if patch and patch[0]=="red":
            ready_since=None
            if red_since is None:
                red_since=now
            if now-red_since>=1.5 or now>=deadline:
                detail="Red SAP status could not be read"
                if ACTIVE_STATUS is not None:
                    # A repeated message can have identical pixels to the baseline.
                    ACTIVE_STATUS.previous=None
                    ACTIVE_STATUS.observe(frame)
                    if ACTIVE_STATUS.kind=="red":
                        detail=ACTIVE_STATUS.text
                raise FieldVerificationError(
                    f"{code} opening blocked on '{title}': {detail}. "
                    "Check SAP before restarting. No material data entered for this command.")
        else:
            red_since=None
            target=expected[code] in current
            other=any(label in current for label in expected.values()) or "sap easy access" in current
            if target or not other:
                if ready_since is None:
                    ready_since=now
                if now-ready_since >= (.35 if target else .85):
                    logger.info("%s navigation · %s · checking screen layout",code,title)
                    return
            else:
                ready_since=None
            if now>=deadline:
                raise FieldVerificationError(f"{code} initial screen not confirmed. Active window '{title}'. No further input sent.")
        time.sleep(.15)


def _restore_input_window(hwnd,name):
    """Return only from SAP's own suggestion list to the original input window."""
    CONTROL.checkpoint()
    active,title=foreground_title()
    if active==hwnd:
        return
    if title.strip().casefold()!="typeaheadpopup":
        raise FieldVerificationError(f"{name}: input window changed. No more keys sent.")
    pid=ctypes.c_ulong()
    owner_pid=ctypes.c_ulong()
    thread=user32.GetWindowThreadProcessId(active,ctypes.byref(pid))
    owner_thread=user32.GetWindowThreadProcessId(hwnd,ctypes.byref(owner_pid))
    if (not thread or not owner_thread or not pid.value or pid.value!=owner_pid.value
            or (thread!=owner_thread and user32.GetWindow(active,4)!=hwnd)):
        raise FieldVerificationError(f"{name}: suggestion window does not match the SAP session.")
    # Do not use Escape or Enter here. They can cancel the transaction or accept a suggestion.
    if foreground_title()[0]==active:
        logger.info("%s: restoring SAP focus from TypeAheadPopup.",name)
        user32.SetForegroundWindow(hwnd)
    for _ in range(12):
        CONTROL.checkpoint()
        current=foreground_title()[0]
        if current==hwnd:
            return
        if current!=active:
            break
        time.sleep(.08)
    raise FieldVerificationError(f"{name}: SAP suggestion window still active. No more keys sent.")


def paste_sap_value(value, name, *, command=False, rect=None):
    """Replace the current field in one paste, without exposing partial prefixes."""
    if not value or not value.strip() or re.search(r"[\x00-\x1f\x7f]",value):
        raise ValueError(f"{name}: expected one nonempty field value.")
    EVENTS.emit("step",text="Pasting "+name)
    input_hwnd=foreground_title()[0] if not command else None
    if not command and (not input_hwnd or SAP_WINDOW is None or not sap_in_front(SAP_WINDOW)):
        raise FieldVerificationError(f"{name}: SAP input window unavailable.")
    def guard():
        CONTROL.checkpoint()
        if not command:
            _restore_input_window(input_hwnd,name)
        if command and (SAP_WINDOW is None or foreground_title()[0]!=SAP_WINDOW._hWnd):
            raise FieldVerificationError("SAP command window lost focus. Further input cancelled.")
        if SAP_WINDOW is not None and not sap_in_front(SAP_WINDOW):
            raise FieldVerificationError(f"SAP lost focus while entering {name}.")
    guard()
    previous = pyperclip.paste()
    try:
        if command:
            if not re.fullmatch(r"/n(?:MM01|MMSC|CS01|CA01|MM02)",value,re.I):
                raise FieldVerificationError(f"Unexpected transaction {value!r}. No entry sent.")
            logger.info("Opening %s from SAP window %r",value,foreground_title()[1])
            command_rect,occupied=_select_command(guard)
            guard()
            if foreground_title()[0]!=SAP_WINDOW._hWnd:
                raise FieldVerificationError("SAP command lost focus before paste.")
            time.sleep(.12)
        else:
            if rect is None:
                raise FieldVerificationError("Missing input field for "+name)
            click_rect(rect,x_offset=min(20,rect[2]//2))
            guard()
            hotkey("ctrl", "a")
            time.sleep(.15)
            CONTROL.checkpoint()
            if foreground_title()[0] != input_hwnd:
                raise FieldVerificationError(f"{name}: SAP lost focus during Ctrl+A. No paste sent.")
        # SAP can copy selected text automatically. Stage the new value last.
        guard()
        pyperclip.copy(value)
        guard()
        if pyperclip.paste() != value:
            raise FieldVerificationError(f"Clipboard changed before pasting {name}.")
        hotkey("ctrl", "v")
        # Keep the clipboard intact while a remote SAP session consumes Ctrl+V.
        time.sleep(.45 if command else .25)
        guard()
        if command:
            if occupied:
                _check_replaced_command(command_rect,guard,value)
            _command_visible(command_rect,guard,value)
            guard()
            logger.info("Command visible for %s. Pressing Enter once.",value)
            press("enter")
            time.sleep(.4)
            _settle_navigation(value[2:].upper(),guard)
            if value.upper()=="/NMM01":
                # With MM01 already open, the title alone cannot prove Enter worked.
                deadline=CONTROL.now()+SETTINGS.screen_timeout
                while _command_shape(command_rect,guard)!="blank":
                    if CONTROL.now()>=deadline:
                        raise FieldVerificationError("SAP did not clear /nMM01. No material entered.")
                    time.sleep(.2)
                logger.info("SAP cleared /nMM01. Verifying the fresh initial screen.")
        else:
            logger.debug("%s pasted once. Moving focus with Tab.",name)
            press("tab")
        time.sleep(.35)
    finally:
        pyperclip.copy(previous)


def set_text_field(labels, value, copy_from=False, kind="identifier", rect=None, name=None, paste=False):
    """Locate the input and paste once."""
    if rect is None:
        image, _, lines = capture_ocr()
        label, rect = locate_field(image, lines, labels, copy_from=copy_from)
        name = name or label["text"]
    name = name or labels[0]
    paste_sap_value(value,name,rect=rect)


def find_dropdown_entry(lines, rect, target):
    x, y, width, height = rect
    best = None
    for line in lines:
        if line["top"] <= y + height - 2 or line["top"] > y + height + 600:
            continue
        if not (x - 20 <= line["left"] <= x + width):
            continue
        score = similarity(line["text"], target)
        if score >= 0.88 and (best is None or score > best[0]):
            best = (score, line)
    return best[1] if best else None


def dropdown_matches(rect, target):
    """Read the combo box content from a fresh grab and compare (no full OCR)."""
    text, score = read_field_best(screenshot(), rect, "text", target)
    return text, score >= 0.88


def list_is_open(lines):
    # An open dropdown list covers both the 'Change Number' row and the
    # 'Copy from...' header beneath the combo boxes.
    return (
        find_line_containing(lines, "change number") is None
        and find_line_containing(lines, COPY_FROM_SECTION) is None
    )


def close_open_list():
    _, _, lines = capture_ocr()
    if list_is_open(lines):
        press("escape")
        time.sleep(0.3)


def focus_dropdown_via_tab(material_rect, tabs):
    """Focus a combo without opening it: click the Material text field, then Tab."""
    click_rect(material_rect, x_offset=20)
    press("end")
    press("tab", presses=tabs, interval=0.12)
    time.sleep(0.15)


def select_dropdown(name, rect, target, material_rect, tabs):
    """Ensure the combo at `rect` shows `target`; `tabs` = Tab presses from the
    Material field to reach it (Industry 1, Material Type 2)."""
    current, ok = dropdown_matches(rect, target)
    if ok:
        logger.info(f"{name}: already {target}.")
        return

    # Attempt 1: keyboard type-ahead on the focused (closed) combo box.
    logger.debug(f"{name}: shows {current!r}; selecting {target!r} via keyboard.")
    focus_dropdown_via_tab(material_rect, tabs)
    type_text(target, interval=0.02)
    time.sleep(0.3)
    actual, ok = dropdown_matches(rect, target)
    if ok:
        logger.info(f"{name}: selected {target} (keyboard).")
        return

    # Attempt 2: open the list via its arrow button and click the entry.
    click_rect(rect, x_offset=rect[2] - 8)
    time.sleep(0.5)
    _, _, lines = capture_ocr()
    entry = find_dropdown_entry(lines, rect, target)
    if entry:
        click(entry["left"] + min(entry["width"], 80) // 2, entry["top"] + entry["height"] // 2)
        time.sleep(0.5)
    close_open_list()

    actual, ok = dropdown_matches(rect, target)
    if not ok:
        raise FieldVerificationError(f"{name}: expected {target!r} but the field shows {actual!r}.")
    logger.info(f"{name}: selected {target} (list).")


# ---------------------------------------------------------------------------
# Screen state
# ---------------------------------------------------------------------------
def detect_state(lines):
    """Classify what SAP currently shows: a popup, the data screen or None."""
    texts = [normalize(line["text"]) for line in lines]
    if any(
        text.endswith("/200 error") or "already maintained for this" in text
        for text in texts
    ):
        return "error"
    if any(
        "view selection only on request" in text
        or "create views selected" in text
        or ("select view" in text and "/200" in text)
        for text in texts
    ):
        return "select views"
    if any("organizational levels" in text for text in texts):
        return "organizational levels"
    if any("will be lost" in text or "data be lost" in text for text in texts):
        return "confirm exit"
    if any("last data screen reached" in text or "want to save your data" in text for text in texts):
        return "last screen"
    if any("basic data 1" in text for text in texts) or any(
        "create material" in text and "initial screen" not in text and "/200" not in text
        for text in texts
    ):
        return "data screen"
    return None


def error_message(lines):
    texts = [normalize(line["text"]) for line in lines]
    title_top = next(
        (line["top"] for line, text in zip(lines, texts) if text.endswith("/200 error")),
        None,
    )
    if title_top is None:
        title_top = next(
            line["top"] - 30 for line, text in zip(lines, texts) if "already maintained for this" in text
        )
    message = " ".join(
        line["text"]
        for line in sorted(lines, key=lambda line: line["top"])
        if title_top < line["top"] < title_top + 120
    )
    return message.strip()


def dismiss_popups():
    _,_,lines=capture_ocr()
    state=detect_state(lines)
    if state not in (None,"data screen"):
        raise RuntimeError(f"Resolve SAP dialog before continuing: {state}. No dismissal sent.")


def wait_for_initial_screen(sap):
    """Wait for the MM01 initial screen and return the located field boxes."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    last_error = "SAP initial screen labels are not visible yet."
    while CONTROL.now() < deadline:
        ensure_sap_active(sap)
        image, _, lines = capture_ocr()
        try:
            title = find_line_containing(lines, SCREEN_TITLE)
            if not title:
                raise RuntimeError("'Create Material (Initial Screen)' title not visible.")
            if detect_state(lines) in ("error", "select views", "organizational levels"):
                raise RuntimeError("A popup is still covering the initial screen.")
            return {
                "material": locate_field(image, lines, ["Material"])[1],
                "industry": locate_field(image, lines, ["Industry", "Industry Sector"])[1],
                "material_type": locate_field(image, lines, ["Material Type"])[1],
                "copy_from": locate_field(image, lines, ["Material"], copy_from=True)[1],
            }
        except RuntimeError as error:
            last_error = str(error)
        time.sleep(0.3)
    raise SapScreenTimeout(f"MM01 fields were not ready; no fields were entered. Last check: {last_error}")


def wait_for_state(expected, description):
    """Wait until SAP shows one of the expected states; return (state, image, lines)."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    while CONTROL.now() < deadline:
        image, _, lines = capture_ocr()
        state = detect_state(lines)
        if state in expected:
            return state, image, lines
        time.sleep(0.3)
    raise SapScreenTimeout(f"SAP did not show {description} within {SETTINGS.screen_timeout}s.")


def status_bar_text(image, lines):
    # SAP's status bar sits just above the Windows taskbar.
    top, bottom = image.height - 110, image.height - 60
    return " ".join(
        line["text"] for line in sorted(lines, key=lambda line: line["left"])
        if top < line["top"] < bottom and line["left"] < image.width // 2
    ).strip()


def find_enter_button(image):
    """Position of SAP's green check (Enter) toolbar button: it sits directly
    left of the command field, the first bordered box in the toolbar row."""
    for y in range(50, 80, 3):
        anchor = {"left": 0, "width": 0, "top": y - 8, "height": 16}
        rect = find_field_rect_by_border(image, anchor)
        if rect and rect[0] < 120 and rect[2] > 100:
            return rect[0] - 26, rect[1] + rect[3] // 2
    return None


def press_enter_until(expected,description):
    press("enter")
    return wait_for_state(expected,description)


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def configure_tesseract():
    tesseract_exe = next(
        (path for path in (TESSERACT_EXE, TESSERACT_USER_EXE) if path.is_file()),
        None,
    )
    if tesseract_exe:
        pytesseract.pytesseract.tesseract_cmd = str(tesseract_exe)
    try:
        pytesseract.get_tesseract_version()
    except pytesseract.TesseractNotFoundError as error:
        raise RuntimeError(
            "Tesseract OCR was not found. Install it or add its executable to PATH."
        ) from error


def open_mm01(sap):
    """Always start /nMM01, even when the current title already matches."""
    ensure_sap_active(sap)
    dismiss_popups()
    hotkey("ctrl", "/")
    time.sleep(0.2)
    paste_sap_value("/nMM01","transaction",command=True)
    time.sleep(0.6)
    # Confirm the initial layout before allowing any CSV input.
    try:
        dismiss_popups()
        return wait_for_initial_screen(sap)
    except FieldVerificationError:
        raise
    except (TimeoutError,RuntimeError) as exc:
        raise FieldVerificationError(f"MM01 initial screen unavailable: {exc}") from exc


def wait_for_basic_data_fields():
    """Wait for Basic data 1 and return the located field boxes."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    last_error = "Basic data 1 fields are not visible yet."
    wanted = {
        "description": ["Descr.", "Descr"],
        "gross": ["Gross Weight"],
        "net": ["Net Weight"],
        "unit": ["Unit of Weight"],
    }
    while CONTROL.now() < deadline:
        image, _, lines = capture_ocr()
        try:
            if detect_state(lines) != "data screen":
                raise RuntimeError("Basic data screen title not visible.")
            return {name: locate_field(image, lines, labels)[1] for name, labels in wanted.items()}
        except RuntimeError as error:
            last_error = str(error)
        time.sleep(0.3)
    raise SapScreenTimeout(f"Basic data 1 fields were not ready. Last check: {last_error}")


def _cell_matches(frame,rect,value,table=False):
    # A classification cell begins at its first glyph, immediately after the grid.
    x,y,w,h=rect
    crop=frame.crop((x if table else x+2,y+2,x+w-2,y+h-2)).convert("L")
    pixels=np.asarray(crop)
    if not pixels.size or (pixels<145).sum()<4:
        return False
    crop=cv2.resize(pixels,None,fx=4,fy=4,interpolation=cv2.INTER_CUBIC)
    crop=cv2.copyMakeBorder(crop,12,12,12,12,cv2.BORDER_CONSTANT,value=255)
    actual=pytesseract.image_to_string(crop,lang="eng",config="--psm 7").strip()
    return actual.upper()==value.upper()


def _mm01_single_entry(rect, value, name, *, weight=False, table=False, unit=False):
    paste_sap_value(value,name,rect=rect)


def _weight_warning(image,sap,*,switching=False):
    patch=_status_patch(image,sap)
    if not patch or patch[0] not in (("yellow","blue") if switching else ("yellow",)):
        return False
    kind,strip=patch
    def recognized(text):
        # The MM02 icon crop can remove "The n" from the left of the message.
        value=normalize(text)
        if switching:
            return bool(re.fullmatch(r"(?:(?:the )?net|et) weight is greater than the gross weight",value))
        return value=="the net weight is greater than the gross weight"
    # Only reuse OCR from this exact status image. Never trust a previous row.
    if (switching and getattr(ACTIVE_STATUS,"previous",None)==(kind,strip.size,strip.tobytes())
            and recognized(ACTIVE_STATUS.text)):
        return True
    for scale,psm in ((3,7),(4,6)):
        crop=strip.resize((strip.width*scale,strip.height*scale))
        if scale==4:
            crop=crop.point(lambda p: 255 if p>165 else 0)
        try:
            text=pytesseract.image_to_string(crop,lang="eng",config=f"--psm {psm}",timeout=3)
        except RuntimeError as error:
            logger.warning("Weight status OCR failed: %s",error)
            continue
        if recognized(text):
            return True
    return False


def _classification_started(lines,words=None):
    if words:
        try:
            if _class_labels(words,lines):
                return True
        except RuntimeError:
            pass
    return any(LEVEL3_PATTERN.search(normalize(item["text"])) or
               LEVEL4_PATTERN.search(normalize(item["text"])) for item in lines)


def _weight_transition(row,image,lines,words=None):
    """Acknowledge only this warning on the current material's Basic Data 1."""
    sap=SAP_WINDOW
    material=cell(row,MATERIAL_COLUMN)
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    attempts=0
    while True:
        if _classification_started(lines,words):
            return "classification"
        state=detect_state(lines)
        if state not in (None,"data screen"):
            raise RuntimeError(f"Basic Data blocked by {state}. No further Enter sent.")
        patch=_status_patch(image,sap)
        if not patch or patch[0] not in ("yellow","red"):
            return "ok"
        if patch[0]=="red" or not _weight_warning(image,sap):
            raise RuntimeError("Unexpected SAP message on Basic Data. No further Enter sent.")
        title=foreground_title()
        if (title[0]!=sap._hWnd or not re.search(r"\b(?:create|change)\s+material\s+0*"
                +re.escape(material)+r"(?=\s*\(|$)",title[1],re.I)):
            raise FieldVerificationError("Weight warning: active material not confirmed.")
        if attempts>=3 or CONTROL.now()>=deadline:
            raise RuntimeError("Net weight warning persisted. Check CSV columns C and D. No Save sent.")
        # Never acknowledge a different message or a view that changed during OCR.
        live=screenshot()
        current=_status_patch(live,sap)
        view=(max(0,sap.left),max(0,sap.top)+165,max(0,sap.left)+850,max(0,sap.top)+225)
        if (not current or current[0]!="yellow" or current[1].tobytes()!=patch[1].tobytes()
                or live.crop(view).tobytes()!=image.crop(view).tobytes()
                or foreground_title()!=title):
            image,words,lines=capture_ocr()
            if CONTROL.now()>=deadline:
                raise RuntimeError("Weight warning screen did not settle.")
            continue
        attempts+=1
        _flag("MM01","Net weight exceeds gross weight. SAP warning acknowledged.")
        logger.warning("%s: net weight %s exceeds gross %s. Enter %d/3, weights unchanged.",
                       material,cell(row,NET_WEIGHT_COLUMN),cell(row,GROSS_WEIGHT_COLUMN),attempts)
        press("enter")
        time.sleep(.9)
        image,words,lines=capture_ocr()


def fill_basic_data(row):
    """Fill Descr., Gross Weight, Net Weight and Unit of Weight from the same
    CSV row (columns B, C, D, E) and press Enter. Returns 'error' or 'ok'."""
    description = cell(row, DESCRIPTION_COLUMN)
    gross = cell(row, GROSS_WEIGHT_COLUMN)
    net = cell(row, NET_WEIGHT_COLUMN)
    unit = cell(row, WEIGHT_UNIT_COLUMN)
    logger.info(f"Basic data 1: Descr={description!r} Gross={gross!r} Net={net!r} Unit={unit!r}")

    rects = wait_for_basic_data_fields()
    if description:
        set_text_field(["Descr."], description, kind="text", rect=rects["description"], name="Descr.")
    if gross:
        _mm01_single_entry(rects["gross"], gross, "Gross Weight", weight=True)
    if net:
        _mm01_single_entry(rects["net"], net, "Net Weight", weight=True)
    if unit:
        _mm01_single_entry(rects["unit"], unit, "Unit of Weight", unit=True)

    step("Basic data 1 filled, pressing Enter")
    press("enter")
    time.sleep(1.0)
    image, words, lines = capture_ocr()
    if detect_state(lines) == "error":
        logger.warning(f"SAP error after Basic data 1: {error_message(lines)}")
        return "basic data error"
    status = status_bar_text(image, lines)
    if status:
        logger.info(f"SAP status bar: {status}")
    return _weight_transition(row,image,lines,words)


def _class_labels(words,lines):
    """Find both row labels, including split OCR blocks. Ignore trailing cell values."""
    labels={}
    for i,pattern in ((3,LEVEL3_PATTERN),(4,LEVEL4_PATTERN)):
        hits=[line for line in lines if pattern.search(normalize(line["text"]))]
        if len(hits)==1:
            labels[i]=hits[0]
    for first in words:
        if not re.fullmatch(r"gr[uv]p\w*",normalize(first["text"])):
            continue
        cy=first["top"]+first["height"]/2
        nearby=sorted([w for w in words if first["left"]<=w["left"]<first["left"]+340
                       and abs(w["top"]+w["height"]/2-cy)<=max(4,first["height"]*.35)],
                      key=lambda w:w["left"])
        token=""
        for w in nearby[:5]:
            token+=normalize(w["text"]).replace(" ","")
            match=re.fullmatch(r"gr[uv]p[a-z]+[li1]eve[l1i]([34])",token)
            if match:
                i=int(match[1])
                if i in labels and abs(labels[i]["top"]-first["top"])>10:
                    raise RuntimeError("Multiple Classification labels detected.")
                labels[i]=dict(first,width=w["left"]+w["width"]-first["left"])
                break
    if not all(i in labels for i in (3,4)):
        raise RuntimeError("Missing Classification Level "+", ".join(str(i) for i in (3,4) if i not in labels))
    return labels


def _open_class_tab(image,words,lines,row):
    """One navigation click only on a verified Basic Data view of this material."""
    sap=SAP_WINDOW
    handle,title=foreground_title()
    if not row or handle!=sap._hWnd or not re.search(
            r"\b(?:create|change)\s+material\s+0*"+re.escape(cell(row,0))+r"(?=\s*\(|$)",title,re.I):
        return False
    if detect_state(lines) not in ("data screen",None) or _classification_started(lines,words):
        return False
    patch=_status_patch(image,sap)
    if patch and patch[0] in ("red","yellow"):
        return False
    top=max(0,sap.top)
    left=max(0,sap.left)
    hits=[w for w in words if normalize(w["text"])=="classification"
          and top+140<w["top"]<top+420 and left<w["left"]<left+1100]
    if len(hits)!=1:
        return False
    tab=hits[0]
    cy=tab["top"]+tab["height"]//2
    cx=tab["left"]+tab["width"]//2
    if not any("basic data" in normalize(l["text"]) and abs(l["top"]-tab["top"])<20 for l in lines):
        return False
    region=(tab["left"],tab["top"],tab["left"]+tab["width"],tab["top"]+tab["height"])
    fresh=screenshot()
    if foreground_title()!=(handle,title) or image.crop(region).tobytes()!=fresh.crop(region).tobytes():
        return False
    live=_status_patch(fresh,sap)
    if live and live[0] in ("yellow","red"):
        return False
    _flag("MM01","Classification delayed. Selected the verified tab once.")
    step(f"MM01: selecting Classification at {cx}, {cy}")
    click(cx,cy)
    return True


def wait_for_classification_fields(row=None):
    """Wait for the Classification screen and return the two 'Grupperiung
    Level' value cells plus the OCR lines of that screen."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    last_error = "Classification fields are not visible yet."
    late_checked=False
    tab_clicked=False
    missing_scans=0
    while CONTROL.now() < deadline:
        image, words, lines = capture_ocr()
        # A slow session may first display the warning after the normal second Enter.
        if row is not None and not late_checked and not _classification_started(lines,words):
            patch=_status_patch(image,SAP_WINDOW)
            if patch and patch[0]=="yellow" and _weight_warning(image,SAP_WINDOW):
                late_checked=True
                transition=_weight_transition(row,image,lines,words)
                if transition=="ok":
                    press("enter")
                    time.sleep(.8)
                continue
        if detect_state(lines)=="error":
            raise RuntimeError("SAP Classification error: "+error_message(lines))
        try:
            labels=_class_labels(words,lines)
            cells={f"level{i}":find_table_cell(image,labels[i]) for i in (3,4)}
            missing = [name for name, rect in cells.items() if rect is None]
            if missing:
                raise RuntimeError(f"Value cell not found for {', '.join(missing)}.")
            a,b=cells["level3"],cells["level4"]
            if (abs(a[0]-b[0])>6 or abs(a[2]-b[2])>12 or abs(a[1]-b[1])<12
                    or min(a[2],b[2])<30 or min(a[3],b[3])<12):
                raise RuntimeError("Classification cell alignment uncertain.")
            if foreground_title()[0]!=SAP_WINDOW._hWnd:
                raise FieldVerificationError("Classification lost SAP focus.")
            return cells, lines
        except FieldVerificationError:
            raise
        except RuntimeError as error:
            last_error = str(error)
            missing_scans+=1
            if missing_scans>=2 and not tab_clicked and not _classification_started(lines,words):
                tab_clicked=_open_class_tab(image,words,lines,row)
            if missing_scans in (2,5):
                logger.info("Classification check %d: %s; active window %r",missing_scans,last_error,foreground_title()[1])
        time.sleep(0.3)
    raise SapScreenTimeout(f"Classification unavailable before Save. {last_error}")


def click_button_text(text):
    """Click a button/tab by its OCR text (used for the 'next' action)."""
    wanted = normalize(text)
    _, _, lines = capture_ocr()
    hits = [line for line in lines if normalize(line["text"]) == wanted]
    if not hits:
        hits = [line for line in lines if wanted in normalize(line["text"])]
    if not hits:
        raise RuntimeError(f"Button {text!r} not found on screen.")
    target = hits[0]
    click(target["left"] + target["width"] // 2, target["top"] + target["height"] // 2)


def click_classification_next(lines):
    """Click the 2nd icon of the toolbar under the 'Classification' title."""
    frame=screenshot()
    sap=SAP_WINDOW
    if sap is None or foreground_title()[0]!=sap._hWnd:
        raise RuntimeError("Classification is not the active SAP window.")
    x,y=max(0,sap.left),max(0,sap.top)
    titles=[line for line in lines if normalize(line["text"]).startswith("classification")
            and x<=line["left"]<x+320 and y+50<line["top"]<y+260]
    title_bar=any(y<=line["top"]<y+52 and x<=line["left"]<x+320 and
                  normalize(line["text"]).endswith("classification") for line in lines)
    if not titles and not title_bar and "classification" not in normalize(foreground_title()[1]):
        raise RuntimeError("Cannot verify the Classification screen.")
    hit=_toolbar_match(frame,(x+10,y+95,190,240),"iVBORw0KGgoAAAANSUhEUgAAABQAAAAWCAAAAADlKuPaAAABXElEQVQYGS3BzWoTUQCG4fc7c5I02HorLtyI0r0XYfypdSWoBak/mAgiZlx4AVJmci9FSy/A6MSfjWvdKNZmZs75RPR5tIrG/JVl/tGXUmsZGR7zn5qSCoE1IczIWKiZUyOwJkV89n1sCzVzagHWJMT0IOKAVqVrQObqZv4x2h9Y6GPpCmG45bYI3ZRgNXMWQFeEa6EtijSlyFqWLAzRIKPJlJi1LFkYYgrtKMH1KTHrfcnCckEf3d0+qb/2o6xmzsIgZanb7V5/+9VvalVSGzsrx7xz+fCeKPThJRWWi53YDdMlvylmay1LVVhpdONiP+4CsT1+pGWpSibmm9s5dt3Wz42jh1rNVducFnvnImdO2iHH+/r0QpVhPdgltNrW0fDOQJ+fjCtlpJxSv3fh8H57Vmpe+QAscJ/unn87S2mg1XOngCTCga6kp3kcst4Fh2BlYKNthx793jr9A8DPs9xmvBVOAAAAAElFTkSuQmCC",.83)
    if not hit:
        raise RuntimeError("Classification next arrow not found. No click sent.")
    score,cx,cy,scale=hit
    if abs(cx-x-67*scale)>14*scale or abs(cy-y-153*scale)>24*scale:
        raise RuntimeError("Unexpected Classification toolbar position.")
    logger.info("Classification next arrow at (%d, %d), match %.2f",cx,cy,score)
    click(cx,cy)


def fill_classification(row,*,already_open=False):
    """Basic data 2 -> Enter -> Classification: fill 'Grupperiung Level 3'
    from column J and 'Grupperiung Level 4' from column I, then click the
    next-screen icon. Returns 'error' or 'ok'."""
    level3 = cell(row, LEVEL3_COLUMN)
    level4 = cell(row, LEVEL4_COLUMN)
    logger.info(f"Classification: Level 3={level3!r} (J)  Level 4={level4!r} (I)")

    if not already_open:
        step("Basic data 2 shown, pressing Enter for Classification")
        press("enter")
        time.sleep(0.8)
    cells, lines = wait_for_classification_fields(row)
    if level3:
        _mm01_single_entry(cells["level3"], level3, "Grupperiung Level 3", table=True)
    if level4:
        _mm01_single_entry(cells["level4"], level4, "Grupperiung Level 4", table=True)

    next_button = (SETTINGS.classification_next or "").strip()
    if next_button:
        step(f"Classification filled, clicking {next_button!r}")
        click_button_text(next_button)
    else:
        step("Classification filled, clicking the next-screen icon")
        click_classification_next(lines)
    time.sleep(1.0)
    image, _, lines = capture_ocr()
    if detect_state(lines) == "error":
        logger.warning(f"SAP error after Classification: {error_message(lines)}")
        return "error"
    status = status_bar_text(image, lines)
    if status:
        logger.info(f"SAP status bar: {status}")
    return "ok"


def wait_for_mrp1_fields():
    """Wait for the MRP 1 view and return the material status and MRP
    Controller boxes."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    last_error = "MRP 1 fields are not visible yet."
    while CONTROL.now() < deadline:
        image, _, lines = capture_ocr()
        try:
            state = detect_state(lines)
            if state == "error":
                raise RuntimeError(f"SAP error: {error_message(lines)}")
            if state != "data screen":
                raise RuntimeError("Material data screen title not visible.")
            status_label = find_label_pattern(lines, MRP_STATUS_PATTERN, "Material status")
            controller_label = find_label(lines, ["MRP Controller"], anywhere=True)
            return {
                "status": find_field_rect(image, status_label),
                "controller": find_field_rect(image, controller_label),
            }
        except RuntimeError as error:
            last_error = str(error)
        time.sleep(0.3)
    raise SapScreenTimeout(f"MRP 1 fields were not ready. Last check: {last_error}")


def fill_mrp1(row):
    """MRP 1 view: material status from the settings and MRP Controller from
    column K. Returns 'error' or 'ok'."""
    controller = cell(row, MRP_CONTROLLER_COLUMN)
    status = (SETTINGS.mrp_status or "").strip()
    logger.info(f"MRP 1: Material status={status!r}  MRP Controller={controller!r} (K)")
    rects = wait_for_mrp1_fields()
    if status:
        set_text_field(["Material status"], status, kind="short", rect=rects["status"], name="Material status")
    if controller:
        set_text_field(["MRP Controller"], controller, kind="short" if len(controller) <= 3 else "identifier",
                       rect=rects["controller"], name="MRP Controller")
    return "ok"


# Only the question and the three-button strip, no material or session data.
_MM01_DIALOG = ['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']


def mm01_yes_point(image, sap):
    """Locate the question, then independently verify the Yes/No/Cancel row."""
    import base64
    left,top=max(0,sap.left),max(0,sap.top)
    right,bottom=min(image.width,sap.left+sap.width),min(image.height,sap.top+sap.height)
    if right-left<300 or bottom-top<140:
        return None
    gray=np.asarray(image.crop((left,top,right,bottom)).convert("L"))
    mask=cv2.threshold(gray,135,255,cv2.THRESH_BINARY_INV)[1]
    question,buttons,yes=[cv2.imdecode(np.frombuffer(base64.b64decode(v),np.uint8),0)
                          for v in _MM01_DIALOG]
    small=cv2.resize(mask,None,fx=.5,fy=.5,interpolation=cv2.INTER_AREA)
    for scale in (1,1.25,1.5,.9,1.1,1.75,2,.8):
        needle=cv2.resize(question,None,fx=scale*.5,fy=scale*.5,interpolation=cv2.INTER_AREA)
        if needle.shape[1]>small.shape[1]:
            continue
        hits=cv2.matchTemplate(small,needle,cv2.TM_CCOEFF_NORMED)
        _,score,_,(x,y)=cv2.minMaxLoc(hits)
        if score<.64:
            continue
        hits[max(0,y-12):y+13,max(0,x-25):x+26]=-1
        if hits.max()>=score-.06:
            raise RuntimeError("Multiple SAP save questions detected.")
        # In the reference image the question begins at 324,411 and row at 324,491.
        bx=max(0,x*2-round(14*scale))
        by=max(0,y*2+round(65*scale))
        part=mask[by:by+round(60*scale),bx:bx+round(425*scale)]
        row=cv2.resize(buttons,None,fx=scale,fy=scale)
        if any(i<j for i,j in zip(part.shape,row.shape)):
            continue
        _,quality,_,(rx,ry)=cv2.minMaxLoc(cv2.matchTemplate(part,row,cv2.TM_CCOEFF_NORMED))
        if quality<.56:
            continue
        xx,yy=bx+rx,by+ry
        label=cv2.resize(yes,None,fx=scale,fy=scale)
        region=mask[yy:yy+round(29*scale),xx:xx+round(120*scale)]
        if cv2.matchTemplate(region,label,cv2.TM_CCOEFF_NORMED).max()<.63:
            continue
        return left+xx+round(60*scale),top+yy+round(14*scale)
    return None


def mm01_material_visible(image, sap, material):
    pattern=r"\b(?:change|create)\s+material\s+0*"+re.escape(material)+r"(?=\s|$|\()"
    if re.search(pattern,sap.title,re.I):
        return True
    if re.search(r"\b(?:change|create)\s+material\s+[a-z0-9]",sap.title,re.I):
        return False
    # If the title doesn't carry the ID, read the actual Material box.
    frame,_,lines=capture_ocr()
    try:
        _,rect=locate_field(frame,lines,["Material"],anywhere=True)
    except RuntimeError:
        return False
    return exact_field(frame,rect,material)[0]


def _mm01_green_result(text):
    """Classify the operation only. The material was verified before Yes."""
    line=" ".join(text.split()).lower()
    if re.search(r"\b(?:not|no|never|cannot|could|unable|already|failed|failure|errors?|"
                 r"cancelled|canceled|warnings?|will|must|should|would|can|unsuccessfully|"
                 r"partially|incomplete|to be|bom|routing|classification|reference|copied|"
                 r"document|changes|plant|version|view|views)\b",line):
        return ""
    match=re.fullmatch(r"material\b.{0,100}?\s(created|saved)(?: successfully)?[.!]?",line)
    return "Material "+match[1] if match else ""


def _reread_status_id(strip,code,material,result):
    """Second rendering for audit only. Never authorizes a save or a screen action."""
    if not 8<=strip.height<=100 or strip.width>1600:
        return ""
    from PIL import ImageOps
    # For a simple three-part message, isolate the middle word on real
    # whitespace. Use the full alphabet, never a whitelist built from the CSV ID.
    if code in ("MM01","MM02") and re.fullmatch("[A-Za-z0-9_-]+",material):
        cols=np.flatnonzero((np.asarray(strip.convert("L"))<155).any(axis=0))
        gaps=[(int(a)+int(b)+1)//2 for a,b in zip(cols,cols[1:]) if b-a>=max(5,round(strip.height*.27))]
        if len(gaps)==2:
            part=strip.crop((gaps[0],0,gaps[1],strip.height)).convert("L")
            zoom=ImageOps.expand(part.resize((part.width*3,part.height*3)),border=14,fill=255)
            try:
                read=pytesseract.image_to_string(zoom,lang="eng",timeout=3,
                    config="--psm 7 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-").strip()
            except RuntimeError:
                return ""
            logger.info("%s isolated status ID OCR: %r",code,read)
            return read if read.upper()==material.upper() else ""
    gray=ImageOps.autocontrast(strip.convert("L"))
    high=gray.resize((gray.width*4,gray.height*4))
    padded=ImageOps.expand(high.point(lambda x: 255 if x>165 else 0),border=18,fill=255)
    try:
        text=pytesseract.image_to_string(padded,lang="eng",timeout=3,
            config="--psm 7 -c load_system_dawg=0 -c load_freq_dawg=0")
    except RuntimeError:
        logger.info("%s optional status ID OCR timed out",code)
        return ""
    text=" ".join(text.split())
    wording=_mm01_green_result(text) if code=="MM01" else _save_wording(code,text)
    if wording!=result:
        return ""
    match=re.search(r"\bmaterial\s+0*"+re.escape(material)+r"(?=[.!]?(?:\s|$))",text,re.I)
    if not match or _material_issue(code,material,text):
        return ""
    return text


def _mm01_saved_strip(patch,material):
    """Accept a new green success only on this transaction's post-Yes frame."""
    if not patch or patch[0]!="green" or ACTIVE_STATUS is None:
        return False
    strip=patch[1]
    key=("green",strip.size,strip.tobytes())
    if (ACTIVE_STATUS.kind!="green" or ACTIVE_STATUS.previous!=key
            or getattr(ACTIVE_STATUS,"before_mm01",None)==key):
        return False
    raw=ACTIVE_STATUS.text
    result=_mm01_green_result(raw)
    if not result:
        return False
    issue=_material_issue("MM01",material,raw)
    if issue:
        if _reread_status_id(strip,"MM01",material,result):
            issue+=" (matched on reread)"
        _flag("MM01",issue)
    _confirmed_message(result)
    logger.info("MM01 %s for CSV row material %s. Green SAP message: %r",result,material,raw)
    return True


def _mm01_fast_confirmation(frame,material):
    # The native title identifies the return to MM01 without a full-screen OCR pass.
    hwnd,title=foreground_title()
    if hwnd!=SAP_WINDOW._hWnd or SCREEN_TITLE not in title.casefold():
        return False
    return _mm01_saved_strip(_status_patch(frame,SAP_WINDOW),material)


def mm01_confirmation(image,lines,material,*,after_yes=False):
    if detect_state(lines) is not None or not find_line_containing(lines,SCREEN_TITLE):
        return False
    if foreground_title()[0]!=SAP_WINDOW._hWnd:
        return False
    patch=_status_patch(image,SAP_WINDOW)
    if patch and patch[0] in ("red","yellow"):
        return False
    if after_yes:
        return _mm01_saved_strip(patch,material)
    # A prior run has no live click context. Require its exact ID on recovery.
    bar=status_bar_text(image,lines)
    if not save_confirmed(bar,"MM01",material):
        bar=cs01_read_bar(image,SAP_WINDOW)
    if save_confirmed(bar,"MM01",material):
        _confirmed_message(bar)
        logger.info("MM01 confirmed for %s: %s",material,bar)
        return True
    logger.debug("Awaiting MM01 confirmation: %r",bar)
    return False


def confirm_mm01_dialog(material, image, lines):
    sap=SAP_WINDOW
    if detect_state(lines) in ("error","confirm exit") or not sap_in_front(sap):
        raise RuntimeError("Unexpected SAP message. Save not sent.")
    if not mm01_material_visible(image,sap,material):
        raise FieldVerificationError(f"Unable to confirm the active MM01 material {material}. No save sent.")
    handle,title=foreground_title()
    if handle!=sap._hWnd and "last data screen reached" not in normalize(title):
        raise RuntimeError("Unexpected SAP dialog. No save sent.")
    point=mm01_yes_point(image,sap)
    if point is None:
        # Some SAP versions combine all button captions into one OCR line.
        # Use their individual word boxes only inside the active save dialog.
        frame,words,details=capture_ocr()
        image=frame
        point=mm01_yes_point(frame,sap)
        if point is None and detect_state(details)=="last screen" and handle!=sap._hWnd:
            modal=gw.getActiveWindow()
            if modal and modal._hWnd==handle:
                labels={}
                for w in words:
                    key=normalize(w["text"])
                    x,y=w["left"]+w["width"]//2,w["top"]+w["height"]//2
                    if (key in ("yes","no","cancel") and modal.left<x<modal.left+modal.width
                            and modal.top+modal.height*.55<y<modal.top+modal.height):
                        labels.setdefault(key,[]).append((x,y))
                if all(len(labels.get(k,[]))==1 for k in ("yes","no","cancel")):
                    a,b,c=[labels[k][0] for k in ("yes","no","cancel")]
                    if a[0]<b[0]<c[0] and max(abs(a[1]-b[1]),abs(a[1]-c[1]))<12:
                        point=a
    if point is None:
        raise RuntimeError("Save question detected but Yes/No/Cancel layout not confirmed. No click sent.")
    if foreground_title()[0]!=handle:
        raise RuntimeError("Dialog changed before MM01 Save.")
    # Recheck the exact button area after OCR in case the window moved.
    x,y=point
    area=(x-40,y-9,x+40,y+9)
    old=np.asarray(image.crop(area).convert("L"),dtype=int)
    now=np.asarray(screenshot().crop(area).convert("L"),dtype=int)
    if (np.abs(now-old)>45).mean()>.07:
        raise RuntimeError("MM01 save dialog moved. No click sent.")
    before_sap_save()
    if foreground_title()[0]!=handle:
        raise RuntimeError("SAP focus changed before confirmation.")
    if ACTIVE_STATUS is not None:
        prior=_status_patch(image,sap)
        ACTIVE_STATUS.before_mm01=("green",prior[1].size,prior[1].tobytes()) if prior and prior[0]=="green" else None
    step(f"{material}: MM01 clicking Yes at {point}")
    click(*point)
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    while CONTROL.now()<deadline:
        time.sleep(.25)
        frame=screenshot()
        if _mm01_fast_confirmation(frame,material):
            return "ok"
        # Keep the original form and popup checks for other SAP layouts.
        frame,_,details=capture_ocr()
        if detect_state(details)=="error":
            raise RuntimeError("MM01 save rejected: "+error_message(details))
        if mm01_confirmation(frame,details,material,after_yes=True):
            return "ok"
    raise SaveUnconfirmed(f"Yes clicked once. Verify {material} in SAP. If created, set column M to Done before resuming.")


def resume_mm01_save(material):
    # Never restart MM01 or send a second save for an ambiguous result.
    image,_,lines=capture_ocr()
    if mm01_confirmation(image,lines,material):
        before_sap_save()
        return "ok"
    if detect_state(lines)=="last screen" or mm01_yes_point(image,SAP_WINDOW):
        return confirm_mm01_dialog(material,image,lines)
    raise RuntimeError("No matching open save dialog or confirmed MM01 result. Verify SAP before resuming.")


def save_confirmed(text,transaction,material):
    bar=" ".join(text.lower().split())
    if re.search(r"\b(not|failed|cannot|cancelled|canceled|error|already|unable|will|must|could|never|no changes|to be|can be)\b",bar):
        return False
    if transaction=="MM01" and " " in material.strip():
        return bool(re.fullmatch(r"material\s+0*"+re.escape(material.strip().lower())+
                   r"\s+(?:(?:has been|was|successfully)\s+)*(?:created|saved|changed)(?: successfully)?[.!]?",bar))
    ids = re.findall(r"\bmaterial\s+([a-z0-9_-]*[0-9][a-z0-9_-]*)\b",bar)
    if ids and any(v.lstrip("0")!=material.lower().lstrip("0") for v in ids):
        return False
    if transaction=="CS01":
        return cs01_success(bar)
    if transaction=="MM01":
        return (re.search(r"\bmaterial\b.*\b(?:created|saved|changed)\b",bar) is not None and
                re.search(r"(?<![a-z0-9])0*"+re.escape(material.lower())+r"(?![a-z0-9])",bar) is not None)
    return bool(re.search(r"\b(?:data|material|storage locations?|changes)\b.{0,90}\b(?:saved|created|updated|changed|maintained)\b",bar))


def finish_material(material,max_presses=12):
    """Press Enter through the remaining views (MRP 2/3/4, Advanced Planning,
    taken over from the template) until SAP asks 'Last data screen reached -
    save your data?', answer Yes and wait for the save confirmation.
    Returns 'error' or 'ok'."""
    for attempt in range(1, max_presses + 1):
        press("enter")
        time.sleep(0.7)
        image, _, lines = capture_ocr()
        state = detect_state(lines)
        if state == "error":
            logger.warning(f"SAP error while paging through the views: {error_message(lines)}")
            return "error"
        if state=="confirm exit":
            raise RuntimeError("SAP warns of unsaved data. No exit confirmation sent.")
        if state=="last screen" or "last data screen reached" in normalize(foreground_title()[1]) or mm01_yes_point(image,SAP_WINDOW):
            return confirm_mm01_dialog(material,image,lines)
        logger.debug("MM01 view %d: %s",attempt,state)
    raise FieldVerificationError("MM01 save question not detected.")


# Small dialog-relative samples from Organizational Levels. Only the "1400"
# glyphs and common SAP button/column labels are stored.
_ORG_BUTTON=(138, 18, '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')
_ORG_COPY=(87, 18, 'eJxlk9tvG0UUxnFsJ3ZNnNQxceykQn0DhQdAEeWBlz6goj7wF1BQSULbXJyIviCRSDQqIEFJKpBAqmhLUi6FSrRBCokqobZCJL7s7lzPzOytTeg/wlnbm0L4JGt95vI733yz63mokO7tBfqxdF3jtn8tmc5/E8t/6Bu15z9y/yuciSj+v6S10VqFnpK+57c5xrhP4CamRoW3t+t7OlQHekczB7AKZTzlPQxAwf5+E6M6dUwBEH5odveX7R8kAh/EKnM93ZPMZlajZW2zxsSBRD6w0sZVbqE7kejOjf5lzL5VczAEt42FwJDTiRVX/X3lecv4gdRKct8PpcZkVABe5GM3lL4LdHhOyUihR12tA1dJTysB2DvwvVCrYDdkWPieq0B636Q/RYr2XO0ZbUBK8oiADcQTjpaYPTBJlefKGKtc0MD9PTDSC6R8LIxCDDCQgVASlKsxAS5PjjVNCEqD1BdSma556lmFuY/T6dEmO35CcCFOv2CJALGVjtsj55fS+Qfyk1yia4YFpDT1avap0QfHU6lpEOgKsIfWdzNnOAQqDKRZzK3BvacnpXMkPVXnr79Bvs4TQmjxcwBfCxKHMNg1r0F/lL2h7xTek9ZQz2fWWjp7S2/1LmOqCEays9E3o1kNhBBWeU5Q+4P+HV6YDZTzU+8PTvkcc3/sbuBLBdSuJHLJTOJEfWhGcscZma1rWMjW1HCVwc7wFLBmZVa0qFIKcndwXkofqWIz/yU1sHroO3to0gD5pfeSOvVKjZ56U+BdK+70j4uwWbc5YhnZHFjGe/s2v+oUZ59guWwLrDvd50CQCHs7e436Zj1zuT78LhNsve+Suln8dWtkzSfKALOHJx0jJbfLiA2vJ3/GC97MX24enuVtbKNSFR0sBTL2cn0XOF7NVn6FabiWW7PKkzaTG/nviXVsfmHUNg2OtHpxSgohSQ3dUv57/wq6vdp7gwzE2GY5xoqGZ32Y+spo7hDbrlQJdS4m7zWHqhjRUmGbiaUXX/pCcIcJxJaqQDiqNAdM0Mo0UbBQbNj9M1Rul3HOGjnbwTIBzHoruSxcdnXMXuy5Rf7on7ZrQ6+p5kZuwqfNjZ7++5xQPAuznp1QEZUdnVCsARcP3RbrmfN2rfS+8qxobKdUNZ0QpACfXsmku1K536i32JVKVZm0Bo8lUtmzlgTZeOekZo5gyHUOj1PJGeeFcSalKy4k+7qq3KkdnXL4n4UJIpz8RBwCxxyoZygH/Hp8abGAU4cMvM0UZ4Raza1nbgaMoV8hKOFMiMguw10EiI3mBdvGdYTgFbcWxWYxB3lAnBXP4AyliFh87j7DJ2Wt43MRuUWuaNU8en9kq1Ws1ghuFuJ/WEpK83iOFhaTbgUa4RjaZO0naw3w6NOOse3Gbd4/h3lWhQ==')
_ORG_1400=(38, 16, 'eJwtUr9rlEEQvTMJ2KmdhYVgcRptbPyFjRZWAU8I2CT4u7A4hDQxGjCYzn/gAhJB0UOxsrNKIIQzWNjYySEEIphcEZO779vdmXkzzl5uYWH32/fmvXnzBTEzhqmyBoNfjEzEoAoFR3/eF5B/TmqmpqKSIdEIhqR+d9JwgwcYEwKLaXSSKFNmeb28HYdvNxYzaICfOrLlz0Dr0sjDwgUhS+cP34+pvNL8Mu+iziD9MF7rugxevzPuPHCTaH5U/J6CM9ZeZWlX2Dq+MUDtTeyFqPWfrPFWIYLbbTZtz2X3puXNF1TrsmLzcWL0GssJmw2Jmp68TWxfJ7M/w9KFQk53BdKueSf92UWS9asBZX/mpfewUkd23Dn5neXMDou0L8ouyqfzzKuXo1Lv+ULIKHY9aY1Wq5VDR/+Afl2LkGKmGbVz3aJy41NUrNRJd43Z2/x37q9XTWe3mYvJH9F64ztUpumNmGuRp+jl3PKpbYJYazba+3uefXizQGg+knhibMTX55iDnRgdO9ZlH8ZctXK376lr+axauZM4MecBUG6TSYQO5gA/I59C7l4tkS9P2Tj/HILgzm0/BzhcEM2jdZIwAhsP6rjHIUEPxmt9s/+bFwi/')


def _org_similarity(frame,anchor,x,y,sample):
    import base64,zlib
    w,h,encoded=sample
    ref=np.frombuffer(zlib.decompress(base64.b64decode(encoded)),np.uint8).astype(float)
    tile=pv_crop(frame,anchor,(x,y,w,h)).convert("L").resize((w,h))
    seen=np.asarray(tile,dtype=float).ravel()
    ref-=ref.mean()
    seen-=seen.mean()
    return float(ref@seen)/max(1.,float(np.linalg.norm(ref)*np.linalg.norm(seen)))


def org_layout(frame,anchor,code):
    if code not in ("MM01","MM02"):
        raise ValueError("Unknown organizational dialog.")
    y=291 if code=="MM01" else 210
    if _org_similarity(frame,anchor,561,y-9,_ORG_BUTTON)<.67:
        raise FieldVerificationError(f"{code} Organizational Levels: Default Setting button not located.")
    fields=[("Plant",(225,70,49,25))]
    if code=="MM01":
        if _org_similarity(frame,anchor,572,45,_ORG_COPY)<.70:
            raise FieldVerificationError("MM01 Copy From column not located.")
        fields.append(("Copy From Plant",(575,70,49,25)))
    return fields,(630,y,1,1)


def check_org_defaults(sap,code):
    """Confirm the current organizational fields without changing plant."""
    frame,anchor=mm02_wait(sap,"org")
    fields,_=org_layout(frame,anchor,code)
    for label,rect in fields:
        x,y,_,_=rect
        # Exclude the cursor just before the first digit. Compare every digit.
        if SETTINGS.plant=="1400" and _org_similarity(frame,anchor,x+6,y+4,_ORG_1400)>=.93:
            continue
        if not exact_field(frame,cs01_rect(anchor,rect),SETTINGS.plant)[0]:
            raise FieldVerificationError(f"{code} {label} default is missing or differs from {SETTINGS.plant}. Run SAP Check and Setup.")
    mm02_recheck(sap,"org",anchor)
    logger.info("%s verified plant %s in %d field(s). No paste.",code,SETTINGS.plant,len(fields))
    return anchor


def continue_org(sap,code,setup):
    """Resume at the verified dialog left by setup or the normal views flow."""
    if setup:
        if not getattr(setup,"inline_org",False):
            raise FieldVerificationError("Update defult.py together with main.py before running setup.")
        org=setup.configure(sap,code)
        if not org:
            raise FieldVerificationError(f"{code} setup did not identify Organizational Levels.")
    else:
        step(f"{code} · Select View(s), Enter for Organizational Levels")
        time.sleep(.3)
        press("enter")
        org=None
    anchor=check_org_defaults(sap,code)
    if setup:
        if anchor!=org:
            raise FieldVerificationError(f"{code} Organizational Levels moved. No Enter sent.")
        setup.record_defaults(code)
    step(f"{code} · Continuing from Organizational Levels")
    mm02_recheck(sap,"org",anchor)
    press("enter")


def mm01_paste(rect,value,name):
    paste_sap_value(value,name,rect=rect)


def process_material(sap, row, *, setup=None):
    """Run one MM01 attempt. Returns 'error', 'basic data error' or 'ok'."""
    material = cell(row, MATERIAL_COLUMN)
    reference = cell(row, REFERENCE_COLUMN)
    step(f"{material}: opening MM01")
    rects = open_mm01(sap)

    step(f"{material}: entering initial screen fields")
    mm01_paste(rects["material"],material,"Material")
    select_dropdown("Industry", rects["industry"], SETTINGS.industry, rects["material"], tabs=1)
    select_dropdown("Material Type", rects["material_type"], SETTINGS.material_type, rects["material"], tabs=2)


    # Final check of the combos (a value can be undone by a list that was still open).
    for name, key, target, tabs in (
        ("Industry", "industry", SETTINGS.industry, 1),
        ("Material Type", "material_type", SETTINGS.material_type, 2),
    ):
        text, ok = dropdown_matches(rects[key], target)
        if not ok:
            logger.warning(f"{name}: shows {text!r} after filling; re-selecting {target}.")
            select_dropdown(name, rects[key], target, rects["material"], tabs=tabs)

    mm01_paste(rects["copy_from"],reference,"Copy from Material")
    if ACTIVE_STATUS is not None:
        ACTIVE_STATUS.mm01_pending=True
    step(f"{material}: fields entered, Enter for Select View(s)")
    if setup:
        press("enter")
    else:
        state, image, lines = press_enter_until(
            ("select views", "error"), "the Select View(s) popup"
        )
        if state == "error":
            logger.warning(f"SAP error: {error_message(lines)}")
            return "error"
    continue_org(sap,"MM01",setup)
    state, image, lines = wait_for_state(("data screen", "error"), "the Basic data screen or an error")
    if state == "error":
        logger.warning(f"SAP error: {error_message(lines)}")
        return "error"
    if ACTIVE_STATUS is not None:
        ACTIVE_STATUS.mm01_pending=False
    step(f"{material}: Basic data 1 screen reached, filling data")
    result = fill_basic_data(row)
    if result not in ("ok","classification"):
        return result
    step(f"{material}: Classification")
    result = fill_classification(row,already_open=result=="classification")
    if result != "ok":
        return "basic data error"
    step(f"{material}: MRP 1")
    result = fill_mrp1(row)
    if result != "ok":
        return "basic data error"
    step(f"{material}: Enter through remaining views and save")
    result = finish_material(material)
    return "basic data error" if result == "error" else result


# ---------------------------------------------------------------------------
# Step 2: MMSC - storage locations
# ---------------------------------------------------------------------------
def open_transaction(sap, tcode, title_fragment):
    """Enter /n<tcode> and wait until a screen whose title contains
    title_fragment is visible. Returns (image, lines)."""
    ensure_sap_active(sap)
    dismiss_popups()
    hotkey("ctrl", "/")
    time.sleep(0.2)
    paste_sap_value(f"/n{tcode}", "transaction", command=True)
    time.sleep(0.6)
    dismiss_popups()
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    while CONTROL.now() < deadline:
        image, _, lines = mmsc_screen() if tcode == "MMSC" else capture_ocr()
        if detect_state(lines) == "error":
            raise RuntimeError(f"SAP error after /n{tcode}: {error_message(lines)}")
        if tcode == "CS01" and title_fragment in normalize(cs01_guard(sap)):
            if all(find_line_containing(lines, k) for k in ("Material", "Plant", "BOM Usage")):
                return image, lines
        if find_line_containing(lines, title_fragment):
            return image, lines
        time.sleep(0.3)
    raise SapScreenTimeout(f"/n{tcode} did not show a screen containing {title_fragment!r}.")


def stor_rows(image, words, count):
    """Find blank cell interiors under the Stor word in the classic SAP layout."""
    headers = [w for w in words if normalize(w["text"]) == "stor"]
    if len(headers) != 1:
        raise RuntimeError("Expected one Stor header. Check the MMSC list screenshot.")
    h = headers[0]
    x, y, width = h["left"], h["top"] + h["height"], h["width"]
    if width < 16:
        raise RuntimeError("Stor header too narrow to locate cells reliably.")
    # Sample the text area, avoiding the search-help button on the right.
    rgb = np.asarray(image)[y:, x:x + width, :3]
    bright = (rgb[:, :, 0] >= 242) & (rgb[:, :, 1] >= 232)
    bands = bright.mean(axis=1) >= 0.80
    bounds = np.flatnonzero(np.diff(np.r_[0, bands, 0])).reshape(-1, 2)
    rows = []
    for a, b in bounds.tolist():
        if b - a < 10:
            continue
        if b - a > 52 or (not rows and a > 0.55 * width):
            break
        if rows and a + y - (rows[-1][1] + rows[-1][3]) > 0.35 * width:
            break
        # A thin caret is normal in the active cell. Reject visible text.
        ink = (rgb[a+2:b-2, :, :].max(axis=2) < 155).any(axis=0)
        if ink.sum() > 3:
            break
        rows.append((x, y + a, width, b - a))
        if len(rows) == count:
            return rows
    return None


def mmsc_screen():
    image, words, lines = capture_ocr()
    if (find_line_containing(lines, MMSC_LIST_TITLE) or
            find_line_containing(lines, MMSC_INITIAL_TITLE) or detect_state(lines)):
        return image, words, lines
    # Sparse full-screen OCR can split the italic title on SAP's blue gradient.
    for label in words:
        if normalize(label["text"]) != "material":
            continue
        scale = max(.75, min(2.5, label["height"] / 14))
        x = max(0, label["left"] - round(2*scale))
        y = max(0, label["top"] - round(98*scale))
        band = image.crop((x, y, min(image.width, x+round(780*scale)),
                           y+round(45*scale))).convert("L")
        bw = band.point(lambda i: 255 if i > 120 else 0)
        title = pytesseract.image_to_string(bw.resize((2*bw.width, 2*bw.height)),
                                             lang="eng", config="--psm 7").strip()
        if any(k in normalize(title) for k in (MMSC_LIST_TITLE, MMSC_INITIAL_TITLE)):
            lines = lines + [dict(text=title, left=x, top=y+round(12*scale),
                                  width=band.width, height=band.height)]
            logger.info("MMSC recovered title: %s", title)
            break
    return image, words, lines


def wait_stor_rows(count):
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    reason = "MMSC list not visible"
    while CONTROL.now() < deadline:
        image, words, lines = mmsc_screen()
        if detect_state(lines) == "error":
            raise RuntimeError(f"MMSC: {error_message(lines)}")
        if find_line_containing(lines, MMSC_LIST_TITLE):
            try:
                rows = stor_rows(image, words, count)
                if rows:
                    return rows
                reason = f"Could not confirm {count} consecutive empty Stor cells from row 1"
            except RuntimeError as error:
                reason = str(error)
        time.sleep(0.3)
    raise SapScreenTimeout(f"{reason}. Check Page Down, existing values and SAP theme.")


# Small toolbar templates from the supplied SAP screenshot, excluding red markup.
_MMSC_ICONS = {"Page Down": "iVBORw0KGgoAAAANSUhEUgAAABYAAAAWCAYAAADEtGw7AAABCGlDQ1BJQ0MgUHJvZmlsZQAAeJxjYGA8wQAELAYMDLl5JUVB7k4KEZFRCuwPGBiBEAwSk4sLGHADoKpv1yBqL+viUYcLcKakFicD6Q9ArFIEtBxopAiQLZIOYWuA2EkQtg2IXV5SUAJkB4DYRSFBzkB2CpCtkY7ETkJiJxcUgdT3ANk2uTmlyQh3M/Ck5oUGA2kOIJZhKGYIYnBncAL5H6IkfxEDg8VXBgbmCQixpJkMDNtbGRgkbiHEVBYwMPC3MDBsO48QQ4RJQWJRIliIBYiZ0tIYGD4tZ2DgjWRgEL7AwMAVDQsIHG5TALvNnSEfCNMZchhSgSKeDHkMyQx6QJYRgwGDIYMZAKbWPz9HbOBQAAADsklEQVR4nI2Vy4seRRTFf/dWdX/PGRNQg0Fw6UJBXQkaBP0TBEF8EicOiWKUbHQnoiBIQCSELBKJCwUXWbj3j5CACokKbiLIxEnm8fXXX3fVvS6656WB5DaXqqabU6fOuXVL8iy5oTSpZTAq2ZrXSICyjCBGQAAQif0omGWszWhQkhlisvsNIIsSTcCBZBAMgkZOv3+abGkPWAwhAKDag3gH9MXZsxRFgbri7ogIGoCqTl7VyWfz1mfz1tvsvnLipGf3A3mneOW1N3zl7VWv6saruvGNre3dubpAl4aL0dHpx7uEuwNw5syZjrUGJELObScFdHIA7LzfS0wmQxapZd7MUQUthCY3mGTizk8mEOiMuZcwM9o2EYMyGExYWT1BjAXnzn9FLiIqIohIty0VLBsh7K6H9rm3/y5TSmBGUGVRVRQaaOsFb75+nPms6hi7QJNagioiQtM098T6woULZHem4zEZJ6fEyVOnWJ4eIqoIJjAeT3HPWJO5/PVF7mZfURSICKOiADoZQyxwz0SkY2xiJEu4JMIgU9GgKEokUHYVvONuXzGCEmNk0Xa7ExHKWDCfVzTeEEUEFUBaVt87Th02iEMI4th24LtzPzBmeFDgvVUoY7ELbMBosoRKQBEHMm1qqdoZOs08cexRnjz2GCxltvOMZgcH2WfnAUv/F+oiOMp98TCjyTLb1TYxggajmm0zDBNK6TGlB/c7gyogbvuXNdbtFhoSySqatEnKM1qvMDIbQAsHDfX/wnYnUczBvesXAwIDbanzGqNxYjRxymHD5JBwkxs4CxJOTbOnCCD7HugbkyvqEAV4efUlwnSTJGs0+SbzxRrT8ZB5+od3P1yhtAcZpMjlLy/2qEVXHfsl8Y6xu4NJB7xotnj6qYcoDy/Rjh+haja4eesvnn3+cWYbR4j2ANd/uoYxxzCUERA6Jff1lt2GBqiQuPLN9/x27TobtzbZXN9iMlxmqCOsarl29Wf++OU6lz6/hFLgCOQF+B1E3hcxmBG05Pxn3/LOx29xe/E3zzz3MOUi8uvVP7ny6Y+sN5kPTn5ETJFIQtxAA9Z77wIpZUSFwXCMayDinWYj7sdmUyaDo7S3R0yLZabe2XWkPIrUBZiStOnqwxXIu5XibrRNxrKTcfC6cU+NV37bN33N1/13P/XJi/7qBy/43G948trtwL1R97kX5u6b88oX1t01rZuLV40nSaShUKcZQRcs6ZhEJjCkpUTpjy0ZqPv5AO/bueNk67gXGjCcfwFJKDjs66kVmQAAAABJRU5ErkJggg==", "Save": "iVBORw0KGgoAAAANSUhEUgAAABYAAAAWCAYAAADEtGw7AAABCGlDQ1BJQ0MgUHJvZmlsZQAAeJxjYGA8wQAELAYMDLl5JUVB7k4KEZFRCuwPGBiBEAwSk4sLGHADoKpv1yBqL+viUYcLcKakFicD6Q9ArFIEtBxopAiQLZIOYWuA2EkQtg2IXV5SUAJkB4DYRSFBzkB2CpCtkY7ETkJiJxcUgdT3ANk2uTmlyQh3M/Ck5oUGA2kOIJZhKGYIYnBncAL5H6IkfxEDg8VXBgbmCQixpJkMDNtbGRgkbiHEVBYwMPC3MDBsO48QQ4RJQWJRIliIBYiZ0tIYGD4tZ2DgjWRgEL7AwMAVDQsIHG5TALvNnSEfCNMZchhSgSKeDHkMyQx6QJYRgwGDIYMZAKbWPz9HbOBQAAAD4ElEQVR4nHWUS4sdVRSFv73Po+re28/EvHTYYwcOJGB0IgjOBAdRh06FgGgIvohRBMVBHKgRf4GK0bETf4IPEHSSiRCMppPY9r237q06LwdVnY52Z0FxTlVxVq1ae+0t81zKTKAFIuAKjDJogaQQBLJAKQXISAEFJCsARYQkkOmf2wyTHLFNgTMvvMytbDDiyV3HSukwdBSBLJkeGREBQLUgBUQLCc+0jNDRBC0ZP/+bH69+hg0KUxlz7q13+fjTzwk7t7n61UUqDkIOWZfAE8+/yfkLbwNw5Z3XCAIWwDqLsZZm3uC6OSeAlfx/WlDZJ8zDfg6shgad75AUTOkwe8Rt27JcLIkpsllV2AjjLhxULAIoBiEjRAutg5rA2BuCKqIFGIghg6S7BE7BqTvEDEAyQuhV9+UiaSYoBANJ9F7ie84NVUcO8QKQklGJZACxfUIKaFE0WzTbw4n3Ee+ruIeiRTEZquCpg8eIx0ePLWAVsCXjcqZOHSqRpcLU+ft/c0AGWoUsCjlhNKP9v/TEPmWqtuNBb/EK3/+yzSMPH+MIcBMORK8BTgK7wE8/T6nXJyRdkCXThRkiA7GRgi/CU48/hjWFDy9fYbpoiCninGM+n98lLQKurkgdjGXMuK45feY03hR2w4J6XO97bIzFOcfW1hYjhWObRxhPJhhjiDHe7bg9qCrW1OROmS/nmHFEU0FEUGeQPWJrDVXl+GPnDsV7Jq5CQkZioQ9dQU0fIxFBE0hKJDFMRiOW7R1yF7CjMTH3HqsA0+mMtm05fvw4xlissYxHI5z3GGtIORFCIIRAbDtSiKysrBAoqLUYBImZUgqJQtlTLCIYa2iahnHlaZYLRD27syl1XWNG/y2fd57rd7YJtsIbiwoYhJT2m8wCVFXFfDZHRShWCZXhvU8+Qo1SSsEY8x9iI0pMQiuOSeV56blnD0TRKrA2qrl16yZbJ08xX8xocwarfPf1ZTbZb5W9NQ3XAjj74iW0gJS+YbT0Q0qrBK+fv8DVL7/gt2vXuH5jmyNrJ1gvjlPACnA0wGaE9QyrGTY6eADYBNi9zZqrqUqFC4YVN8bsKdbljJHJiBH8ZI3iRuwshkETYTzMIxmUVh7+XAJ1Pz47DL6asIyBpitkwKLw9KMPoW+8yrlL75PWjvLkM2eZrR/lxlCFyWBBCxRgFUh133lTv8o/foXdCO1kje2mJQMSUipBlQR888PvsHGMVy5+QI4ddZyyXoGEBoAgnpIN2iUWXaD1liIVG9U6RR1/NQ0bNvDrt5eREtqCNbQYwlCgSD86HWCGvQxqZbjPgy15iFYGwvCuBv4FKB+ccVUE+T8AAAAASUVORK5CYII="}


def mmsc_guard(sap):
    CONTROL.checkpoint()
    if foreground_title()[0] != sap._hWnd:
        raise RuntimeError("MMSC lost focus or a popup appeared. Check SAP.")


def toolbar_point(image, lines, action, cs01_band=None):
    import base64
    title = cs01_band or find_line_containing(lines, MMSC_LIST_TITLE)
    if not title or detect_state(lines) == "error":
        raise RuntimeError("Expected MMSC list before " + action)
    template = cv2.imdecode(np.frombuffer(base64.b64decode(_MMSC_ICONS[action]), np.uint8),
                            cv2.IMREAD_COLOR)
    # Search only the toolbar above the list title.
    bottom = title["top"]
    top = max(0, bottom - 150)
    left = max(0, title["left"] - 65)
    band = cv2.cvtColor(np.array(image)[top:bottom, left:left + 1280, :3], cv2.COLOR_RGB2BGR)
    hits = []
    for scale in (1, 1.25, 1.5, 0.9, 1.1, 1.75, 2):
        icon = cv2.resize(template, None, fx=scale, fy=scale)
        h, w = icon.shape[:2]
        if h > band.shape[0] or w > band.shape[1]:
            continue
        scores = cv2.matchTemplate(band, icon, cv2.TM_CCOEFF_NORMED)
        for _ in range(2):
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            hits.append((score, left + x + w // 2, top + y + h // 2))
            scores[max(0,y-h//2):y+h//2+1, max(0,x-w//2):x+w//2+1] = -1
    score, x, y = max(hits, default=(0, 0, 0))
    if score < 0.76 or any(s > score - 0.05 and max(abs(u-x), abs(v-y)) > 9
                           for s,u,v in hits):
        raise RuntimeError(f"Cannot uniquely identify {action} icon ({score:.2f}). Check SAP theme.")
    logger.info("SAP %s icon at %s, %s (%.2f)", action, x, y, score)
    return x, y


def paste_stor_page(sap, chunk, rows):
    mmsc_guard(sap)
    click_rect(rows[0])
    mmsc_guard(sap)
    if pyperclip.paste().splitlines() != chunk:
        raise RuntimeError("Clipboard changed before MMSC paste.")
    hotkey("ctrl", "v")
    time.sleep(0.55)
    mmsc_guard(sap)
    image, _, lines = mmsc_screen()
    if detect_state(lines) or not find_line_containing(lines, MMSC_LIST_TITLE):
        raise RuntimeError("Review SAP after location paste.")
    logger.info("MMSC sent one bulk paste for %d locations.",len(chunk))
    return image, lines


def next_stor_page(sap, count):
    mmsc_guard(sap)
    before, _, lines = mmsc_screen()
    point = toolbar_point(before, lines, "Page Down")
    mmsc_guard(sap)
    pyautogui.moveTo(*point, duration=.18)
    time.sleep(.15)
    for number in (1, 2):
        step(f"MMSC Page Down click {number}/2 at {point}")
        mmsc_guard(sap)
        click(*point)
        time.sleep(.8)
    # Wait for empty cells without sending any more navigation commands.
    started = CONTROL.now()
    while CONTROL.now() - started < SETTINGS.screen_timeout:
        mmsc_guard(sap)
        image, words, lines = mmsc_screen()
        mmsc_guard(sap)
        if detect_state(lines):
            raise RuntimeError("MMSC message after Page Down. Review SAP before continuing.")
        if find_line_containing(lines, MMSC_LIST_TITLE):
            try:
                blank = stor_rows(image, words, count)
            except RuntimeError:
                blank = None
            if blank:
                logger.info("MMSC confirmed %d empty rows after Page Down", count)
                return blank
        time.sleep(.35)
    raise SapScreenTimeout("MMSC could not confirm blank rows after Page Down. No further paste or save.")


def process_storage_locations(sap, row):
    """MMSC: enter material + plant, enter and verify storage locations page by page
    (PgDn between pages), save. Returns 'error' or 'ok'."""
    material = cell(row, MATERIAL_COLUMN)
    plant = (SETTINGS.plant or "").strip()
    locations = [loc.strip() for loc in SETTINGS.locations if loc.strip()]
    if not locations:
        raise RuntimeError("No storage locations configured for MMSC.")
    if any(not re.fullmatch(r"[A-Za-z0-9]{4}", code) for code in locations):
        raise ValueError("Expected four letters/digits per storage location.")
    if len(set(code.upper() for code in locations)) != len(locations):
        raise ValueError("Duplicate storage locations configured.")
    per_page = min(10, max(1, int(SETTINGS.mmsc_rows_per_page)))

    step(f"{material}: opening MMSC")
    image, lines = open_transaction(sap, "MMSC", MMSC_INITIAL_TITLE)
    _, material_rect = locate_field(image, lines, ["Material"], anywhere=True)
    _, plant_rect = locate_field(image, lines, ["Plant"], anywhere=True)
    set_text_field(["Material"],material,rect=material_rect,name="MMSC Material",paste=True)
    set_text_field(["Plant"],plant,rect=plant_rect,name="MMSC Plant",paste=True)
    mmsc_guard(sap)
    press("enter")
    started = CONTROL.now()
    while CONTROL.now() - started < SETTINGS.screen_timeout:
        image, _, lines = mmsc_screen()
        state = detect_state(lines)
        if state == "error":
            logger.warning(f"MMSC error: {error_message(lines)}")
            return "error"
        if not state and find_line_containing(lines, MMSC_LIST_TITLE):
            break
        time.sleep(0.3)
    else:
        raise SapScreenTimeout("MMSC list did not appear. Check suggestions and the SAP status bar.")

    pages = [locations[i:i + per_page] for i in range(0, len(locations), per_page)]
    previous_clipboard = pyperclip.paste()
    try:
        for index, chunk in enumerate(pages, start=1):
            step(f"{material}: MMSC page {index}/{len(pages)} - bulk paste {len(chunk)}")
            mmsc_guard(sap)
            if index == 1:
                rows = wait_stor_rows(len(chunk))
            else:
                rows = next_stor_page(sap, len(chunk))
            pyperclip.copy("\r\n".join(chunk))
            image, lines = paste_stor_page(sap, chunk, rows)
    finally:
        pyperclip.copy(previous_clipboard)

    mmsc_guard(sap)
    point = toolbar_point(image, lines, "Save")
    old_status=mmsc_bottom_left(image,sap)
    before_sap_save()
    step(f"{material}: MMSC save")
    mmsc_guard(sap)
    click(*point)
    return check_mmsc_after_save(sap,material,old_status)


def mmsc_status_result(text,material):
    """Return success, error, or unknown. Only MMSC uses the generic success text."""
    value=" ".join(re.findall(r"[a-z0-9_-]+",text.lower()))
    if re.search(r"\b(not|never|cannot|failed|failure|errors?|unsuccessful|cancelled|canceled|already|unable|must|could|will|no changes|not authorized|no data|not possible|incomplete|warnings?|partially|partly|unsuccessfully|without saving)\b",value):
        return "error"
    ids=re.findall(r"\bmaterial\s+([a-z0-9_-]*\d[a-z0-9_-]*)\b",value)
    if any(v.lstrip('0')!=material.lower().lstrip('0') for v in ids):
        return "error"
    if re.search(r"\bfunction (?:(?:was|has been|successfully) )?carried out(?: successfully)?\b",value):
        return "success"
    if save_confirmed(value,"MMSC",material):
        return "success"
    return "unknown"


def mmsc_bottom_left(frame,sap,detail=False):
    """Read the SAP window's lower left even when the taskbar height changes."""
    x=max(0,sap.left)
    bottom=min(frame.height,sap.top+sap.height)
    right=min(frame.width,sap.left+sap.width,x+920)
    if right-x<100 or bottom<50:
        return ""
    band=frame.crop((x,max(0,bottom-120),right,bottom)).convert("L")
    if detail:
        band=band.point(lambda v:255 if v>145 else 0)
    scaled=band.resize((band.width*3,band.height*3))
    return " ".join(pytesseract.image_to_string(scaled,lang="eng",
                       config="--psm 6" if detail else "--psm 11").split())


def mmsc_screen_kind(lines,title=""):
    for key in (MMSC_INITIAL_TITLE,MMSC_LIST_TITLE):
        if find_line_containing(lines,key) or key in normalize(title):
            return key
    return ""


def check_mmsc_after_save(sap,material,old_status):
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    last=""
    old_success=bool(_save_wording("MMSC",old_status)) or mmsc_status_result(old_status,material)=="success"
    time.sleep(.25)
    while CONTROL.now()<deadline:
        mmsc_guard(sap)
        frame=screenshot()
        handle,title=foreground_title()
        if handle!=sap._hWnd:
            raise RuntimeError("MMSC dialog after Save. Review SAP.")
        kind=mmsc_screen_kind([],title)
        text=mmsc_bottom_left(frame,sap)
        outcome=mmsc_status_result(text,material)
        if outcome=="unknown" or not kind:
            frame,_,lines=mmsc_screen()
            if detect_state(lines):
                raise RuntimeError("Unexpected SAP message after MMSC Save. Check the SAP window.")
            kind=mmsc_screen_kind(lines,foreground_title()[1])
            extra=status_bar_text(frame,lines)
            if mmsc_status_result(extra,material)=="unknown":
                extra+=" "+mmsc_bottom_left(frame,sap,detail=True)
            text=(text+" "+extra).strip()
            outcome=mmsc_status_result(text,material)
        if text!=last:
            logger.info("MMSC after Save: screen=%r bottom-left=%r",kind,text[:240])
            last=text
        if (outcome=="success" and re.search(r"\bmaterial\b",text,re.I)
                and not re.search(r"\bmaterial\s+0*"+re.escape(material)+r"(?=[.!]?(?:\s|$))",text,re.I)):
            outcome="error"
        if outcome=="error" and kind and not old_success:
            recovered=_retry_save_read("MMSC",sap,material,text,frame)
            if recovered:
                return recovered
        if outcome=="error":
            raise RuntimeError("MMSC reported a problem after Save: "+text[:200])
        if outcome=="success" and kind and not old_success:
            mmsc_guard(sap)
            _confirmed_message(text)
            logger.info("MMSC save confirmed for %s: %s",material,text[:200])
            return "ok"
        time.sleep(.25)
    raise SaveUnconfirmed("MMSC save unconfirmed. Verify SAP before retrying.")


def mmsc_previous_result(number,material):
    """Recover the original timed-out click only from its own log and error screenshot."""
    from PIL import Image
    row_tag=f"Row {number} material "
    for path in sorted(LOG_DIR.glob("sap_mm01_*.log"),reverse=True):
        log=path.read_text(encoding="utf-8",errors="replace")
        if row_tag not in log:
            continue
        part=log.rsplit(row_tag,1)[1]
        if "INFO    MMSC save" not in part and ": MMSC save" not in part:
            continue
        if not part.startswith((material+", L-Q=",material+", L-O=")):
            return False
        if not re.search(r"Settings: csv="+re.escape(Path(SETTINGS.csv_file).name)+r"\s",log):
            return False
        if "plant="+repr(SETTINGS.plant) not in log or "mmsc=True" not in log:
            return False
        match=re.search(r"INFO\s+(?:"+re.escape(material)+r": )?MMSC save\s*\n[^\n]*DEBUG\s+click \(\d+, \d+\)",part)
        if not match or re.search(r"INFO\s+Row \d+ material ",part):
            return False
        counts=re.findall(r"confirmed paste source and (\d+) populated Stor rows",part[:match.start()])
        if not counts or sum(map(int,counts))!=len(SETTINGS.locations):
            return False
        rest=part[match.end():]
        if "TimeoutError: MMSC save unconfirmed." not in rest or re.search(r"DEBUG\s+(?:click|press|hotkey|type) ",rest):
            return False
        shot=re.search(r"Screen saved to [^\n]*?(error_\d{8}_\d{6}\.png) for diagnosis",rest)
        if not shot:
            return False
        file=LOG_DIR/shot.group(1)
        if not file.is_file() or abs(file.stat().st_mtime-path.stat().st_mtime)>120:
            return False
        with Image.open(file) as raw:
            frame=raw.convert("RGB")
        # Check that this is still an MMSC screen, not an unrelated success message.
        header=frame.crop((0,0,min(frame.width,1300),min(frame.height,175)))
        heading=pytesseract.image_to_string(header,lang="eng",config="--psm 11")
        if "storage locations collectively" not in normalize(heading):
            band=header.convert("L").point(lambda v:255 if v>125 else 0)
            heading=pytesseract.image_to_string(band.resize((band.width*2,band.height*2)),lang="eng",config="--psm 11")
            if "storage locations collectively" not in normalize(heading):
                return False
        text=mmsc_bottom_left(frame,SAP_WINDOW)
        if mmsc_status_result(text,material)=="unknown":
            text+=" "+mmsc_bottom_left(frame,SAP_WINDOW,detail=True)
        logger.info("MMSC row %d matched %s; bottom-left=%r",number,file.name,text[:220])
        if mmsc_status_result(text,material)=="success":
            _confirmed_message(text)
            return True
        return False
    return False


def recover_mmsc(number,row):
    material=cell(row,MATERIAL_COLUMN)
    logger.info("Checking the prior MMSC result for %s. No paste or Save will be repeated.",material)
    mmsc_guard(SAP_WINDOW)
    if not mmsc_previous_result(number,material):
        frame,_,lines=mmsc_screen()
        text=mmsc_bottom_left(frame,SAP_WINDOW)
        if not (mmsc_screen_kind(lines,foreground_title()[1]) and not detect_state(lines)
                and mmsc_status_result(text,material)=="success"
                and re.search(r"(?<![a-z0-9])0*"+re.escape(material)+r"(?![a-z0-9])",text,re.I)):
            raise RuntimeError(f"Review save MMSC: verify {material} in SAP. If saved, enter Done in N{number}. No repeat sent.")
        _confirmed_message(text)
    return "ok"


class MaterialPopup(RuntimeError):
    """Unexpected dialog owned by the selected SAP session."""


def cs01_guard(sap):
    CONTROL.checkpoint()
    handle, title = foreground_title()
    if handle != sap._hWnd:
        if session_key(title) and session_key(title)==session_key(sap.title):
            raise MaterialPopup("CS01 unexpected SAP dialog: "+title)
        raise FieldVerificationError("CS01 lost session focus. Review SAP.")
    return title


def sap_green_status(frame,sap):
    x=max(0,sap.left)
    bottom=min(frame.height,sap.top+sap.height)
    patch=np.asarray(frame.crop((x,max(0,bottom-65),x+65,bottom)).convert("RGB"),dtype=int)
    r,g,b=patch.transpose(2,0,1)
    return int(((g>100)&(g-r>18)&(g-b>35)).sum())>=35


def cs01_success(text):
    text = " ".join(text.lower().split())
    if re.search(r"\b(not|no|cannot|failed|error|already|cancelled|unable|could|will|must|to be|can be|never)\b", text):
        return False
    if re.search(r"\bcreating bom for material\s*[:#(]*\s*[a-z0-9_-]*[0-9]",text):
        return True
    return bool(re.search(r"\b(?:bom|bill of material[s]?)\b.{0,100}\b(?:created|saved)\b", text))


# Monochrome title strips only, from the two supplied CS01 screens.
_CS_TITLES = {'initial': 'iVBORw0KGgoAAAANSUhEUgAAAaoAAAAcCAAAAAAVAKT2AAAEvklEQVRoBe3BAW4c12JFwTr7X/TN65meJkPBHw7sBBGgqvzxm8gfv4n88ZvIH7+J/L83R34Y8n9kjnyZIz8M+d+Sb+Ylf9cc+SfmyH8w5IchH/ORj3nJy1zyMkd+mlt+GMKQY8gPQ76Zt/wb8phH/p4h/8iQ/2TID0M+5ksu85HLXHKZS36YW34aYshlyA9DHvPIvyAf88jfNOQfGfI/NUc+5kuO+ZJjLjnmkp/mlr8w5K/MkY/5kn9B3uYSRv6mIf/EHPmfGvIxR8wR5oi5hLmEecmvhvylOfJXhnzMEYb8C/I2Ry6TIZNjLrnMS4655ZhLvgzNEUOOecsxtxxzyTFkMsS85TLkYwhDGHKZI+YlzEsM+WbIMWTIMWRuGWLechlymyMvy2UuMWSEueRtLjmGDHnJyxz5mFvMLcwt5iPmlo95NC9hbjEfMbcwbw1hbmHIYwhDzJHLHDEvMS9hyJc5cswjhsxHQ5hbGPIxR77MLfMWc8sxt5gvueRlyGNuzSPmkfloHvmYX8Q8Mh/NI+bWEPOIIR9zxBBz5GWOzFvmLebIlyHHfIkh89EQ84ghH/OSt/nI3JpHzCPmSy65DPky5JgjhpgwRww55oghH0PMkTliwhwx5JgjhhhyGWLCHDHkYx5hjrwMMTSaWwz5ZsgxxBwxxJDLEBPmiCEf8xHmCJMhlyGGzBFDDDFHLrkMecyRYwhDbkMYcgxhyG0IQ8yR2xCGHEMYMuQy5GOIIY95hCFvQwzNS0N+NUeYI+bIEIYcQz6GGPKYRwx5G3IZwpAhDJkjhrzkmCOPIcd8E+YWc4T5JrchDDHkmFvMEeabDLkMOeYWQz7mm8yRlzkyZC7NkV8NOYYwxBBz5BhyzC2GfJlHQ25Djvmm+SZDGPKSY448hhzzTeYRQ475JrchhjDEPGLIMd9kyGWIecSQjyHMkTnyMsSQOTJHfjXkGMIQQwy5DDGPGPLfzUtDbkOO+ab5JkMY8pJjjnwMOebIxxwZwhDmyA9DGGKOzJEhDGGOfAy5DDFHhhjyGHIMmSOXOWLIEEN+NUeYI4YYwpBjiDkyxJBfDM2RtyHHHLnNkY85Yshbjjnysgw55shtCEPMEebID0MYYsgQhpgjzJGPIZchQxhiyMccYY7MkWOOGGLIHPnVkGMIQwwxR44hQxhiyG3yNjRH3oYcc+Q2Rz6GMOQtx1zCyJBjjlyWIeaIOcJcciwfQ8wRQ4aYI+YIc8mxGHIZMsQcMeRjCHPEXGKOMOQ2hCHfDDmGMMQQc+QYMsQcMeQ25BgyR5gMOebIZZkjl8UQhrzlmC8Z8jKPzJeYt8wjtyEMMUfmEeYt88iQyxDziCGP+SbMlxxDbkMY8jG3DGGIIcxbQ8wjhnzMN5lHQ17mEfPIEIbccplHhrzMI/MI8xLzyG0IQwwxjzBvmUeGXIaYRwz5mC+5zCPHkI8h5shtPjKEIYYwbw0xjxhymy855pYhL/OIeWQIQ255m5cw5DYvOeZoyDGXHPOSxxBDGMIcDTnmkmNewpDLEOZoiCEf88htXvIy5DaEIR9ziyEMMeSYS4YwR0MMecxb3uYlhtzmJS/zEoYw5JY/fhP54zeRP34T+eM3kT9+E/njN/Ff+0ZMO6Ok0ioAAAAASUVORK5CYII=', 'overview': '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'}


def cs01_anchor(frame, sap, page):
    import base64
    x0, y0 = max(0, sap.left), max(0, sap.top)
    region = np.asarray(frame.crop((x0, y0, x0+min(1250, sap.width), y0+260)).convert("L"))
    _, region = cv2.threshold(region, 125, 255, cv2.THRESH_BINARY_INV)
    title = cv2.imdecode(np.frombuffer(base64.b64decode(_CS_TITLES[page]), np.uint8), 0)
    for scale in (1, 1.25, 1.5, .9, 1.1, 1.75, 2):
        target = cv2.resize(title, None, fx=scale, fy=scale)
        if target.shape[1] > region.shape[1]:
            continue
        score, (x,y) = cv2.minMaxLoc(cv2.matchTemplate(region,target,cv2.TM_CCOEFF_NORMED))[1::2]
        if score >= .80 and y > 45*scale:
            return x0+x-round(34*scale), y0+y-round(99*scale), scale
    return None


def cs01_rect(anchor, rect):
    left, top, scale = anchor
    x,y,w,h = (round(v*scale) for v in rect)
    return left+x, top+y, w,h


def cs01_read_bar(frame, sap):
    end = min(frame.height, sap.top + sap.height)
    left = max(0,sap.left)
    strip = frame.crop((left,max(0,end-105),min(frame.width,left+1050),end)).convert("L")
    return pytesseract.image_to_string(strip.resize((strip.width*2,strip.height*2)),
                                       lang="eng",config="--psm 11").strip()


def cs01_save_button(frame, anchor):
    left, top, scale = anchor
    band = dict(left=max(0,left),top=top+round(95*scale))
    point = toolbar_point(frame, [], "Save", cs01_band=band)
    x,y = point
    radius = round(11*scale)
    rgb = np.asarray(frame.crop((x-radius,y-radius,x+radius,y+radius)).convert("RGB"), dtype=int)
    blue = (rgb[:,:,2]-rgb[:,:,0] > 45) & (rgb[:,:,1]-rgb[:,:,0] > 20)
    if blue.mean() < .12:
        raise RuntimeError("CS01 Save icon is disabled.")
    return point


CS_TIMEOUT="Review save CS01 - CS01 Save clicked but no BOM confirmation detected. Verify SAP before rerunning."


CS_WARNING="Review save CS01 - CS01 error or warning after Save. Review SAP status."


def _cs_returned(frame,sap):
    # A clean transition permits the following steps, never a fabricated save.
    if not cs01_anchor(frame,sap,"initial"):
        return False
    patch=_status_patch(frame,sap)
    if patch and patch[0] in ("red","yellow"):
        raise RuntimeError("CS01 error or warning after Save. Review SAP status.")
    bar=cs01_read_bar(frame,sap)
    if re.search(r"\b(no|not|cannot|already|failed|error|cancelled|unable|invalid|warning|denied|missing|must|rejected)\b",bar,re.I):
        raise RuntimeError("CS01 unexpected status: "+" ".join(bar.split())[:220])
    return True


def _bom_line(frame,sap,material,initial):
    """Read the entire message independently of color fragments in the text."""
    from PIL import ImageOps
    patch=_status_patch(frame,sap)
    if patch and patch[0] in ("red","yellow"):
        return ""
    green=sap_green_status(frame,sap)
    if not initial and not green:
        return ""
    left=max(0,sap.left)
    end=min(frame.height,sap.top+sap.height)
    width=min(sap.width,frame.width-left)
    if width<300 or end<65:
        return ""
    # Text starts near x=45 at 100%. Locate the line by its horizontal ink,
    # excluding the status icon, SAP logo and right-hand client information.
    band=frame.crop((left+42,end-54,left+min(780,int(width*.46)),end-4)).convert("L")
    ink=np.asarray(band)<150
    ys=np.flatnonzero(ink.sum(axis=1)>=9)
    strips=[]
    for group in np.split(ys,np.where(np.diff(ys)>3)[0]+1):
        if not 7<=len(group)<=30:
            continue
        y1,y2=max(0,int(group[0])-3),min(band.height,int(group[-1])+4)
        xs=np.flatnonzero(ink[y1:y2].any(axis=0))
        if len(xs)<40 or xs[0]>55:
            continue
        xs=np.split(xs,np.where(np.diff(xs)>45)[0]+1)[0]
        strips.append(band.crop((0,y1,min(band.width,int(xs[-1])+4),y2)))
    if patch:
        strips.append(patch[1])
    votes=[]
    for strip in strips:
        for scale,threshold in ((3,None),(4,165),(2,128)):
            CONTROL.checkpoint()
            probe=ImageOps.expand(strip,6,fill=255)
            probe=probe.resize((probe.width*scale,probe.height*scale))
            if threshold:
                probe=probe.point(lambda p:255 if p>threshold else 0)
            text=" ".join(pytesseract.image_to_string(probe,lang="eng",config="--psm 7",timeout=3).split())
            if re.search(r"\b(not|cannot|failed|error|already|cancelled|rejected|unable|invalid|no)\b",text,re.I):
                return ""
            if not save_confirmed(text,"CS01",material):
                continue
            if not re.search(r"\bmaterial\s*[:#(]*\s*0*"+re.escape(material)+r"(?![\w/-])",text,re.I):
                continue
            if "creating bom" in text.lower() and not initial:
                continue
            if not re.search(r"\b(created|saved)\b",text,re.I) and not (initial and (green or (patch and patch[0]=="blue"))):
                continue
            votes.append(text)
            if len(votes)>=2:
                return votes[0]
    return ""


def _review_cs_warning(sap,number,row):
    """Recover only a matching screenshot plus independent post-click log evidence."""
    from PIL import Image
    material=cell(row,0)
    step(f"Row {number} · Checking previous CS01 warning. No Save will be repeated.")
    token=re.escape(material)
    stamps=re.findall(r"\[Check (\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) CS01\] yellow SAP message: "
                      r"(?:Creati)?ng BOM for material "+token+r"\.?(?= \||$)",cell(row,11),re.I)
    if not stamps:
        return "review"
    day,clock=stamps[-1]
    date=day.replace("-","")
    for path in sorted(LOG_DIR.glob("sap_mm01_*.log"),reverse=True):
        CONTROL.checkpoint()
        log=path.read_text(encoding="utf-8",errors="replace")
        if not re.search(r"Settings: csv="+re.escape(Path(SETTINGS.csv_file).name)+r"\s[^\n]*plant="
                         +re.escape(repr(SETTINGS.plant)),log):
            continue
        marker=f"Row {number} material {material}, L-Q="
        if marker not in log:
            continue
        part=re.split(r"\n[^\n]*?INFO\s+Row \d+ material |=== Run finished ===",log.rsplit(marker,1)[1],1)[0]
        hit=re.search(token+r": CS01 General Item Overview - clicking Save at (\(\d+, \d+\))\s*\n[^\n]*DEBUG\s+click \1",part)
        if not hit:
            continue
        if "Review save CS01 - awaiting SAP confirmation" not in part[:hit.start()]:
            break
        rest=part[hit.end():]
        shot=re.search(r"Screen saved to [^\n]*?(error_row"+str(number)+r"_CS01_"+date+r"_\d{6}_\d+\.png) for diagnosis",rest)
        if not shot or re.search(r"DEBUG\s+(click|press|hotkey|type) |SAP status \(red\)",rest):
            break
        wording=r"(?:Creati)?ng BOM for material "+token+r"\.?\s*$"
        if not re.search(clock+r" INFO\s+SAP status \(yellow\) "+wording,rest[:shot.start()],re.M|re.I):
            break
        if not re.search(r"INFO\s+SAP status \((?:blue|green)\) "+wording,rest[shot.end():],re.M|re.I):
            break
        file=LOG_DIR/shot.group(1)
        if not file.is_file():
            break
        with Image.open(file) as raw:
            frame=raw.convert("RGB")
        if not cs01_anchor(frame,sap,"initial"):
            break
        patch=_status_patch(frame,sap)
        if patch and patch[0]=="red":
            break
        wide=cs01_read_bar(frame,sap)
        if not (_save_wording("CS01",wide) and save_confirmed(wide,"CS01",material)
                and re.search(r"\bcreating bom for material\s+0*"+token+r"\.?\s*$",wide,re.I|re.M)):
            break
        _confirmed_message("Creating BOM for material "+material)
        logger.info("CS01 confirmed from %s and original log. No repeat Save.",file.name)
        return "ok"
    logger.warning("CS01 evidence insufficient for row %d. Verify in SAP. No repeat Save.",number)
    return "review"


def recover_cs01(sap,number,material):
    """A prior Save may have succeeded. Never reissue CS01 during recovery."""
    from PIL import Image
    step(f"Row {number} · checking previous CS01 evidence without repeating Save")
    tag=f"Row {number} material "
    for path in sorted(LOG_DIR.glob("sap_mm01_*.log"),reverse=True):
        CONTROL.checkpoint()
        log=path.read_text(encoding="utf-8",errors="replace")
        if tag not in log:
            continue
        part=log.rsplit(tag,1)[1].split("=== Run finished ===",1)[0]
        if "CS01 General Item Overview - clicking Save at" not in part:
            continue
        if not part.startswith(material+", L-Q=") or "plant="+repr(SETTINGS.plant) not in log:
            break
        if not re.search(r"Settings: csv="+re.escape(Path(SETTINGS.csv_file).name)+r"\s",log):
            break
        click=re.search(re.escape(material)+r": CS01 General Item Overview - clicking Save at (\(\d+, \d+\))\s*\n[^\n]*DEBUG\s+click \1",part)
        if not click or "Review save CS01 - awaiting SAP confirmation" not in part[:click.start()]:
            break
        rest=part[click.end():]
        shot=re.search(r"Screen saved to [^\n]*?(error_row"+str(number)+r"_CS01_\d{8}_\d{6}_\d+\.png) for diagnosis",rest)
        if not shot or "TimeoutError: CS01 Save clicked" not in rest or re.search(r"DEBUG\s+(click|press|hotkey|type) ",rest):
            break
        file=LOG_DIR/shot.group(1)
        if not file.is_file() or abs(file.stat().st_mtime-path.stat().st_mtime)>120:
            break
        with Image.open(file) as raw:
            frame=raw.convert("RGB")
        if not cs01_anchor(frame,sap,"initial"):
            break
        if not _cs_returned(frame,sap):
            break
        bar=_bom_line(frame,sap,material,True)
        if bar:
            logger.info("CS01 row %d verified from %s: %s",number,file.name,bar)
            _confirmed_message(bar)
            return "ok"
        cs01_guard(sap)
        return "review"
    raise FieldVerificationError(f"CS01 still unconfirmed for {material}. No Save repeated. Verify BOM in SAP for plant {SETTINGS.plant}, usage Z. Only if confirmed, enter Done in O{number} and resume.")


# Fixed-pitch character samples from the SAP CS01 overview, 10 x 14 pixels.
# Unknown glyphs and different layouts use normal field verification.
_CS01_GLYPHS = {
    '7': 'eJwlzbENwjAQBVAkZ5EgBmANpIgZoGMFRkCpaJkASpSCMRiAgoiz7+6fjUM2wIRfveJ//SECVgJWy++UTBldNXPOVb238yoayfyBNjEIXUMDaWml3SnkJNCxr+/jSwCVy5o1KIC8PeKvsLhFTLou1Uf+abP/eNPD9JrNP6lstTiafAEAM3Ab',
    'N': 'eJwBjABz/+bp6urp6ejo5ufq6urq6eno6Ono7Ovq6unp6Ojn6gIDlefGEggDReu3DTjc6+FsdeTjslBDdO/uaHfg8LJUwSDc5Gpy6uWySOhtVuxkeOztsk3h3hudan3g57JD6e6uLlt86OWySers3kAGb+bsBgEHnezGEH7i6+ns6evl5uzq6Onj5Ojk6ujk6OfjNIthfQ==',
    '0': 'eJwBjABz/+rl6Onp6+/s6urk6unq7Orn6Orq5emaKQZS4erq6eqInezqx1nr5ujmSd/p8eVRu9zqxmbs6fHjXZjr67Q26Ojr5mtz6emwLe7m5+RlgODnzUDp8OXmZJfn49sb0unj40vB6uDgj3Lg65Be5Ofl5OlqAwVh4uro6e/w6eTo6urq6urj8OTr5+bn6OnqCEpspg==',
    '8': 'eJwFwTEKwkAQAMBg6Sss7MVKiIIEJK0PSCM+wNovWVjaiWXEgGAnKEHP3bvd273kYmHvDHP0xEKOVQxpYO9ZYJIkRU0mUH6ItCvU6DXzEl+ju4IMTozl9PnrtBynWVqyt7y5Way2Fl2VY0QzrJr3eQ02tsu6cbA4fnA/F9PJZdbrrx5grAqKb40EZA7Ow5cJ/lSYat8=',
    '9': 'eJx78fT5y5ev374GEq9ePAcS716/evUokZUx8s7Tx89epns/enUx/+qDtw9Vbz1+/HDKvGcPr4JYT/pznr8Fy/YY+r589uZ+Kgdj1ALP50/fvHv5/Nmz1sbnL14+ffX2zQ2FHa+fv7j5+ukZp7kvX7144cXE5H3kxbuXQOuA+PnLJ69ePwc54N2rdy+eAwAeQWpv',
    '6': 'eJwBjABz/+rq6enr7ujk6ebp6err5uTo6+jp6OXmqT4ACXHm6OvwhjOe6enp6OjssUHg8PLl6enp40uY3OTr6+rp6eEyuWIEDoHp6endLGBy6eaWeevq3xVu4fDr6Ebu5+ltcuPn69xF7efjxxSi5NRPoOTw6ebdPQYNg+jo6Orq6fDj4ujo6Ojp6unp6+Lp6ujoT5hp/Q==',
    '4': 'eJwNyTsKwkAURmFFxAfYiP1YiSDiHmys3IzLEN2OuAMLyxiLMSLJnczc/85kEgR705ziO46NBWIIkbny8IC0/drtWHtyKHHcqIdQhL/NLiphw8D+kM8TGIPz6pO1RvVdXYv3Ujckp2Gn2+8NnlSRdaB1Wgg1gThbaJEfO9lNRtMX8nYGBpfWMDuyLHXwfx2IaOM=',
    '2': 'eJwVxrEJwkAUAFCCgi7gAi5gYSUKFmctziHYuIClI9g7hQiCZTSFoGUgwdzdv/9/7vKjLmDyqgdamNECkS0JHbUwnkeDXbt0eOB4sbVFsd9ARveZAHOoTXVZERldon6oM32FGF7TU46IUifjq6dm1XHyDD/TbL1M/eemHKLqdPtRb2RCZgHRsVjxxjEzvDnXf/1ia74=',
    'D': 'eJx7+RIfUGZgZeRga3n3/OUrrw1P376JrXz68kXo1qfv7z9U2vHyje/uD++fv0quevnCY9vrV09e9RZBWO+fxs6GsF49ddsBYT1uL/j0UpiJiYVZqOfD65fP37x+/frdi5cfXr56AwQv3rx+/BIACz1oVA==',
    '1': 'eJwtyjESAUEQBdDaqg3kziJ1A8tZBDiDfC+BKlQJlBtIHEEy3dO/e3qNgNys2h/8/4LfebKUFKpm5oPkNN1QUNX7ZLtfUioCcFmRfyUW7das6IHrzDODiw5N5zk/y/E2/3AO+jI/N28LkQk4LiggymM8qqu6akEYovKfvuUHuEpw1w==',
}


def _cs01_pixels(frame,rect,value):
    """Require a complete, aligned match including blank space after the ID."""
    import base64,zlib
    x,y,w,h=rect
    value=value.upper()
    if not value or not 23<=h<=28 or any(c not in _CS01_GLYPHS for c in value):
        return False
    width=10*len(value)
    if width+7>w or x<0 or y<0 or x+w>frame.width or y+h>frame.height:
        return False
    refs=np.array([np.frombuffer(zlib.decompress(base64.b64decode(_CS01_GLYPHS[c])),np.uint8)
                   for c in value],dtype=float)
    refs-=refs.mean(axis=1,keepdims=True)
    refs/=np.linalg.norm(refs,axis=1,keepdims=True)
    gray=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
    for top in (5,4,6,3,7):
        for left in (5,4,6,3,7):
            end=left+width
            if end>w-2:
                continue
            band=gray[top:top+14]
            if (np.any(band[:,2:left]<145) or np.any(band[:,end:w-2]<145)
                    or np.any(gray[2:top,2:w-2]<145) or np.any(gray[top+14:h-2,2:w-2]<145)):
                continue
            cells=band[:,left:end].reshape(14,-1,10).transpose(1,0,2).reshape(-1,140).astype(float)
            cells-=cells.mean(axis=1,keepdims=True)
            norms=np.linalg.norm(cells,axis=1)
            if np.all(norms>100) and np.all((cells*refs).sum(axis=1)/norms>=.96):
                return True
    return False


class CS01Unverified(RuntimeError):
    """No Save attempted. Only this row needs review on a stable overview."""


def _cs01_boxes(frame,anchor):
    # Re-locate nearby borders when font scaling shifts the header fields.
    boxes=[]
    scale=anchor[2]
    for spec in ((180,184,409,26),(180,211,49,25)):
        nominal=cs01_rect(anchor,spec)
        x,y,w,h=nominal
        hint=dict(left=x-round(55*scale),width=round(25*scale),top=y,height=h)
        found=find_field_rect_by_border(frame,hint)
        if (found and abs(found[0]-x)<=12*scale and abs(found[1]-y)<=7*scale
                and abs(found[3]-h)<=6*scale and .75*w<=found[2]<=1.25*w):
            boxes.append((found,True))
        else:
            boxes.append((nominal,False))
    return boxes


def _cs01_copy(sap,window,rect,*,select_all=False):
    """Read only. Do not accept the previous paste source as evidence."""
    previous=pyperclip.paste()
    try:
        if cs01_guard(sap)!=window:
            raise FieldVerificationError("CS01 changed before field check.")
        click_rect(rect,x_offset=min(15,rect[2]//2))
        if cs01_guard(sap)!=window:
            raise FieldVerificationError("CS01 changed on field selection.")
        if select_all:
            # Editable input. Select the entire field rather than using Shift+Home
            # from a caret that may still be at the start of the material.
            pyperclip.copy("")
            if pyperclip.paste():
                raise FieldVerificationError("Clipboard could not be cleared for CS01.")
            hotkey("ctrl","a")
            time.sleep(.12)
            if cs01_guard(sap)!=window:
                raise FieldVerificationError("CS01 focus changed during selection.")
            hotkey("ctrl","c")
            value=""
            for _ in range(12):
                CONTROL.checkpoint()
                time.sleep(.06)
                value=pyperclip.paste().strip()
                if value:
                    break
        else:
            value=read_selected_value()
        if cs01_guard(sap)!=window:
            raise FieldVerificationError("CS01 changed while copying the field.")
        return value
    finally:
        pyperclip.copy(previous)


def _cs01_header(frame,boxes):
    return tuple(frame.crop((x+2,y+2,x+w-2,y+h-2)).convert("L").tobytes()
                 for (x,y,w,h),_ in boxes)


def _cs01_same_glyphs(sample,frame,rect,material):
    """Compare each glyph against the clipboard-verified input from this row only."""
    if sample is None:
        return False
    x,y,w,h=rect
    if not (23<=h<=28 and 400<=w<=420 and sample.shape==(len(material),16,10)):
        return False
    pixels=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
    def centered(values):
        data=values.reshape(len(material),-1).astype(float)
        return data-data.mean(axis=1,keepdims=True)
    a=centered(sample)
    best=0.
    # Both forms use fixed-pitch SAP fields. Border detection may shift the
    # whole string. Never shift individual characters or accept extra ink.
    for top in (4,3,5,2,6):
        for left in (4,3,5,2,6):
            end=left+10*len(material)
            if end>w-2 or top+16>h-2:
                continue
            if (np.any(pixels[2:h-2,2:left]<130) or np.any(pixels[2:h-2,end:w-2]<130)
                    or np.any(pixels[2:top,2:w-2]<130) or np.any(pixels[top+16:h-2,2:w-2]<130)):
                continue
            cells=pixels[top:top+16,left:end].reshape(16,len(material),10).transpose(1,0,2)
            b=centered(cells)
            norms=np.linalg.norm(a,axis=1)*np.linalg.norm(b,axis=1)
            if np.any(norms==0):
                continue
            best=max(best,float(np.min((a*b).sum(axis=1)/norms)))
            if best>=.97:
                logger.info("CS01 clipboard-verified material matched every character (%.3f)",best)
                return True
    logger.info("CS01 best minimum character match %.3f. Checking field text.",best)
    return False


def _cs01_isolated_field(frame,rect,target,observed):
    """Check a single OCR disagreement on the same complete, fixed-pitch field."""
    from PIL import ImageOps
    observed=observed.strip().upper()
    if (not re.fullmatch("[A-Z0-9]{5,35}",target) or len(observed)!=len(target)
            or not observed.isalnum() or not 400<=rect[2]<=420 or not 23<=rect[3]<=28):
        return False
    differences=[i for i,c in enumerate(target) if observed[i]!=c]
    if len(differences)!=1:
        return False
    x,y,w,h=rect
    strip=frame.crop((x+2,y+2,x+w-2,y+h-2)).convert("L")
    ink=np.asarray(strip)<145
    end=2+10*len(target)
    if ink[:,end:].any() or ink[:,:2].any():
        return False
    cells=ink[:,2:end].reshape(ink.shape[0],len(target),10)
    if np.any(cells.sum(axis=(0,2))<5):
        return False
    i=differences[0]
    tile=strip.crop((2+i*10,0,12+i*10,strip.height))
    # Use the whole alphabet. A 0 is never substituted for Q by rule.
    tile=ImageOps.autocontrast(tile)
    bounds=tile.point(lambda p:255 if p<140 else 0).getbbox()
    if not bounds:
        return False
    tile=tile.crop(bounds)
    for scale,mode in ((6,10),(5,8)):
        CONTROL.checkpoint()
        probe=ImageOps.expand(tile.resize((scale*tile.width,scale*tile.height)),border=14,fill=255)
        try:
            char=pytesseract.image_to_string(probe,lang="eng",timeout=2,
                config=f"--psm {mode} -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789").strip()
        except RuntimeError:
            return False
        if char!=target[i]:
            return False
    logger.info("CS01 isolated character %d matched twice. Full field length verified.",i+1)
    return True


class _CS01Refresh(Exception):
    """Discard an obsolete pre-save frame. Never retry a Save."""


def _cs01_check_title(sap, expected):
    # cs01_guard rejects popups and other HWNDs before any retry is considered.
    current = cs01_guard(sap)
    if current == expected:
        return
    overview = "create material bom: general item overview"
    if (overview in normalize(current) and
            (not expected.strip() or CS01_INITIAL_TITLE in normalize(expected)
             or overview in normalize(expected))):
        logger.info("CS01 title settled from %r to %r. Rechecking the overview.", expected, current)
        raise _CS01Refresh
    raise FieldVerificationError(f"CS01 unexpected title change from {expected!r} to {current!r}. No Save sent.")


def _cs01_verify(sap,window,anchor,frame,material,deadline,sample=None):
    expected=(material,SETTINGS.plant)
    for attempt in range(1,4):
        _cs01_check_title(sap, window)
        boxes=_cs01_boxes(frame,anchor)
        results=[]
        missing=[]
        for label,(rect,located),target in zip(("Material","Plant"),boxes,expected):
            if label=="Material" and _cs01_same_glyphs(sample,frame,rect,material):
                ok,seen=True,target
            elif _cs01_pixels(frame,rect,target):
                ok,seen=True,target
                logger.debug("CS01 %s verified by full character comparison",label)
            else:
                ok,seen=exact_field(frame,rect,target)
                if not ok and label=="Material" and anchor[2]==1 and _cs01_isolated_field(frame,rect,target,seen):
                    ok,seen=True,target
            logger.info("CS01 check %d %s expected=%r read=%r box=%s",attempt,label,target,seen,rect)
            if not ok and located and cs01_anchor(frame,sap,"overview")==anchor:
                # Only click a confirmed field on the same, unchanged overview.
                live=screenshot()
                if (cs01_anchor(live,sap,"overview")!=anchor
                        or _cs01_header(live,boxes)!=_cs01_header(frame,boxes)):
                    missing.append(label+" changed")
                    results.append(False)
                    break
                copied=_cs01_copy(sap,window,rect)
                ok=bool(copied) and copied.upper()==target.upper()
                logger.info("CS01 %s clipboard match=%s",label,ok)
                if ok:
                    # Selection can invert a copied field. Keep the new appearance.
                    selected=screenshot()
                    if results and _cs01_header(frame,boxes)[0]!=_cs01_header(selected,boxes)[0]:
                        # Selecting Plant can clear the highlight on Material.
                        # Re-read that field instead of trusting stale pixels.
                        results[0]=(_cs01_same_glyphs(sample,selected,boxes[0][0],material)
                                    or exact_field(selected,boxes[0][0],material)[0])
                        if not results[0]:
                            missing.append("Material changed")
                    frame=selected
            results.append(ok)
            if not ok:
                missing.append(label)
        latest=screenshot()
        _cs01_check_title(sap, window)
        if cs01_anchor(latest,sap,"overview") not in (None,anchor):
            raise FieldVerificationError("CS01 window changed. No Save sent.")
        if (all(results) and _cs01_header(latest,boxes)==_cs01_header(frame,boxes)
                and (cs01_anchor(latest,sap,"overview")==anchor or
                     "create material bom: general item overview" in normalize(window))):
            return latest,boxes
        reason=", ".join(missing) or "unstable header"
        if attempt==3 or CONTROL.now()>=deadline:
            break
        logger.warning("CS01 retrying %s on a fresh screen. No re-entry.",reason)
        time.sleep(.4*attempt)
        frame=screenshot()
    if cs01_anchor(latest,sap,"overview")!=anchor or cs01_guard(sap)!=window:
        raise FieldVerificationError("CS01 overview unavailable. Check SAP before continuing.")
    raise CS01Unverified(f"CS01 {reason} not verified after {attempt} checks. No Save sent.")


def process_cs01(sap, row):
    material = cell(row, MATERIAL_COLUMN)
    start = CONTROL.now()
    step(f"{material}: opening CS01")
    ensure_sap_active(sap)
    cs01_guard(sap)
    hotkey("ctrl", "/")
    time.sleep(.1)
    paste_sap_value("/nCS01", "transaction", command=True)
    deadline = CONTROL.now()+SETTINGS.screen_timeout
    while CONTROL.now() < deadline:
        window = cs01_guard(sap)
        image = screenshot()
        anchor = cs01_anchor(image,sap,"initial")
        if anchor:
            fields = {}
            for label, y in (("Material",250),("Plant",304),("BOM Usage",331)):
                x,top,width,height = cs01_rect(anchor,(100,y-6,60,12))
                hint = dict(left=x,top=top,width=width,height=height)
                rect = find_field_rect_by_border(image,hint,min_width=12 if label=="BOM Usage" else 20)
                if not rect or abs(rect[0]-cs01_rect(anchor,(180,0,0,0))[0])>6:
                    break
                fields[label] = rect
            if len(fields)==3:
                break
        if CONTROL.now()-start > 1.5:
            # If Windows scales the title font differently, use the label-based locator.
            image,_,lines = capture_ocr()
            if detect_state(lines):
                raise RuntimeError("CS01 initial screen blocked. Check SAP.")
            if CS01_INITIAL_TITLE in normalize(window) or find_line_containing(lines, CS01_INITIAL_TITLE):
                fields = {}
                for label in ("Material","Plant","BOM Usage"):
                    hint = find_label(lines,[label],anywhere=True)
                    fields[label] = find_field_rect_by_border(image,hint,min_width=12 if label=="BOM Usage" else 20)
                if all(fields.values()):
                    break
        time.sleep(.1)
    else:
        raise SapScreenTimeout("CS01 initial fields not found.")
    mat, plant, usage = fields.values()
    if not (mat[1] < plant[1] < usage[1] and abs(plant[0]-usage[0]) <= 5
            and 12 <= usage[2] <= 45 and usage[2] < plant[2]):
        raise RuntimeError("Unexpected CS01 field layout.")
    # Tab after the material paste normally selects Plant. A selected value
    # may appear inverted, and a caret can look like an extra digit.
    cs01_guard(sap)
    set_text_field(["Material"], material, rect=mat, name="CS01 Material", paste=True)
    sample=None
    if 400<=mat[2]<=420 and material.isalnum():
        initial_title=cs01_guard(sap)
        copied=_cs01_copy(sap,initial_title,mat,select_all=True)
        if not copied:
            logger.info("CS01 Material clipboard empty. Retrying read once without pasting.")
            copied=_cs01_copy(sap,initial_title,mat)
        if copied and copied.upper()!=material.upper():
            raise CS01Unverified("CS01 initial Material differs from the CSV. No Save sent.")
        if copied:
            sample=True
    targets = {"Plant": SETTINGS.plant, "BOM Usage": "Z"}

    for label,target in targets.items():
        cs01_guard(sap)
        paste_sap_value(target,"CS01 "+label,rect=fields[label])
    cs01_guard(sap)
    if 400<=mat[2]<=420 and material.isalnum():
        source=screenshot()
        if sample is None:
            # The editable field and the gray overview have different contrast.
            # Only learn the glyphs from a positively verified input.
            ok,seen=exact_field(source,mat,material)
            if ok or _cs01_isolated_field(source,mat,material,seen):
                sample=True
        if sample is True:
            sample=ca_material_sample(source,(0,0,1),mat,material)
    logger.info("CS01 fields ready in %.2fs",CONTROL.now()-start)
    press("enter")
    deadline = CONTROL.now()+SETTINGS.screen_timeout
    next_check = CONTROL.now()+1.5
    while CONTROL.now()<deadline:
        window = cs01_guard(sap)
        frame = screenshot()
        anchor = cs01_anchor(frame,sap,"overview")
        if not anchor and CONTROL.now()>=next_check:
            bar = cs01_read_bar(frame,sap)
            if re.search(r"already exists|already maintained|not allowed|not defined|cannot be created|not authorized",bar,re.I):
                raise RuntimeError("CS01 rejected request: "+bar)
            next_check = CONTROL.now()+2
            if "create material bom: general item overview" in normalize(window):
                # Font fallback for the same SAP layout. Verify both values below.
                anchor = (mat[0]-round(180*mat[2]/409),mat[1]-round(238*mat[2]/409),mat[2]/409)
        if not anchor:
            time.sleep(.1)
            continue
        try:
            _cs01_check_title(sap, window)
            if CS01_INITIAL_TITLE in normalize(window) or not window.strip():
                # The client area can repaint before Windows updates its caption.
                time.sleep(.15)
                continue
            try:
                point = cs01_save_button(frame,anchor)
            except RuntimeError:
                time.sleep(.15)
                continue
            frame,boxes=_cs01_verify(sap,window,anchor,frame,material,deadline,sample)
            if cs01_success(cs01_read_bar(frame,sap)):
                raise RuntimeError("Existing BOM confirmation visible before Save. Check SAP.")
            _cs01_check_title(sap, window)
            fresh=screenshot()
            _cs01_check_title(sap, window)
            if (_cs01_header(fresh,boxes)!=_cs01_header(frame,boxes)
                    or cs01_save_button(fresh,anchor)!=point):
                raise FieldVerificationError("CS01 header or Save button changed. No Save sent.")
            _cs01_check_title(sap, window)
        except _CS01Refresh:
            time.sleep(.15)
            continue
        before_sap_save()
        if cs01_guard(sap)!=window:
            raise FieldVerificationError("CS01 changed during CSV checkpoint. No Save sent.")
        final_frame = screenshot()
        if (cs01_guard(sap)!=window or _cs01_header(final_frame,boxes)!=_cs01_header(frame,boxes)
                or cs01_save_button(final_frame,anchor)!=point or cs01_guard(sap)!=window):
            raise FieldVerificationError("CS01 changed during CSV checkpoint. No Save sent.")
        step(f"{material}: CS01 General Item Overview - clicking Save at {point}")
        click(*point)
        break
    else:
        raise SapScreenTimeout("CS01 General Item Overview or enabled Save not found.")
    deadline = CONTROL.now()+SETTINGS.screen_timeout
    time.sleep(.25)
    previous=None
    returned_at=None
    yellow_since=None
    while CONTROL.now()<deadline:
        window=cs01_guard(sap)
        frame=screenshot()
        patch=_status_patch(frame,sap)
        if patch and patch[0]=="red":
            raise SaveUnconfirmed("CS01 error or warning after Save. Review SAP status.")
        if patch and patch[0]=="yellow":
            if yellow_since is None:
                yellow_since=CONTROL.now()
                logger.info("CS01 waiting for status color to settle after Save. No input sent.")
            if CONTROL.now()-yellow_since>=3:
                raise SaveUnconfirmed("CS01 error or warning after Save. Review SAP status.")
            previous=returned_at=None
            time.sleep(.25)
            continue
        yellow_since=None
        initial=bool(cs01_anchor(frame,sap,"initial")) or CS01_INITIAL_TITLE in normalize(window)
        bottom=min(frame.height,sap.top+sap.height)
        left=max(0,sap.left)
        key=(window,initial,frame.crop((left,bottom-60,left+780,bottom)).tobytes())
        if returned_at is not None and not initial:
            returned_at=None
        if initial and key!=previous:
            returned_at=CONTROL.now() if _cs_returned(frame,sap) else None
        if returned_at is not None and key==previous and CONTROL.now()-returned_at>=1.5:
            cs01_guard(sap)
            return "review"
        if key==previous:
            time.sleep(.25)
            continue
        previous=key
        bar=_bom_line(frame,sap,material,initial)
        if not bar:
            wide=cs01_read_bar(frame,sap)
            logger.info("CS01 after Save: screen=%r, status=%r",window,wide[:180])
            if re.search(r"not saved|not created|cannot be saved|already exists",wide,re.I):
                raise RuntimeError("CS01 save rejected: "+wide)
            # Retain the previous explicit save confirmation path for messages
            # without an ID only on a green, returned CS01 initial screen.
            if (initial and sap_green_status(frame,sap) and not re.search(r"\bmaterial\b",wide,re.I)
                    and re.search(r"\b(created|saved)\b",wide,re.I) and save_confirmed(wide,"CS01",material)):
                bar=wide
        if not bar and initial and _save_wording("CS01",wide):
            recovered=_retry_save_read("CS01",sap,material,wide,frame)
            if recovered:
                return recovered
        if bar and cs01_guard(sap)==window:
            _confirmed_message(bar)
            logger.info("CS01 saved in %.2fs: %s",CONTROL.now()-start,bar)
            return "ok"
        time.sleep(.25)
    raise SaveUnconfirmed("CS01 Save clicked but no BOM confirmation detected. Verify SAP before rerunning.")


# CA01: the templates contain labels only. All positions are relative to
# the matched screen or dialog, never relative to the underlying form.
_CA_LABELS = {'initial': (34, 99, 'iVBORw0KGgoAAAANSUhEUgAAAWYAAAAbCAAAAABqhnphAAAECklEQVRoBe3BgW4bhpVFwTn//9F3HyWSUm14kxZpUAOZyT/+BvnH3yD/+BvkH3+D/A+ak7/GnHyZk381J/8t+WY+5M+ak1+Zt/yhOTlD/i3zlB8MMSdnyA+GfDOf8lfI27zlzxnyS/Mlf2TIw5B/x7zkB0MMeRjygyFv85a/QF7mLX/SkF+ab/IHhvxn5im/MORX5uRlvuQvkE/zEEb+pCG/MifmIf+/OflPDfmlOfmVIS9zwpC/QD7NycNkyOTMQ858ypmnnHnIlyFnyMM85GEIQ+YpQwwZ8mGeYsg3Q86QIWfIPGWI+ZSHIU9z8mF5mIcYMsI85NM85AwZ8iEf5uRlnmKewjzFvMQ85W3IGcK8xJyY07w0xHwJ8xZDvswJ8yWGzEtzYp7CkJc5eZuX5inmKWeeYr7kIQ9z8jZPzVvMW+alecvLnDCEeYshDJmXhpgvMW8xJ1+GnPkSQ+alIeYthrzMh3yal8xT8xbzFvMlD3kY8mXImRNDTJgTQ86cGPIyhDkxJ4YYwhBDHoYYYk7mxBBDvhlyhpgTQwx5GGLCnBjyMi9hTpgMOXNiyJyYkyHm5CEPQ97m5AxhyNMQhpwhDHmZL2EIQ+bEnBhyhpgTc5oThvxkTpgTczInhpwhL0PMyct8yZBPQx6GMGQIQ+bEnDzkzMnbkDPfhHmKOWG+ydN8CUPOkCEMMSdniCEMGcKc/GTIGcIQQ8zJGXLmKYZ8mbeGPA05803zTYYw5EPOnLwNOfNN5i2GnPkmT/OShyFnyBCGGPIwxBCGDGHIz4acIQwxxJCHIeYthvyr+dCQpyFnvmm+yRCGfMiZk5chZ05e5mRODGFOfjRkTpgT5jQnhjDkDDEnhsyJOfnJnDAnhhjCkDPEnMzJkJ8MzcmnIWdOnubkZU7MyYecOfmwDDlz8jSEIeaEOfnBnMwJc8KQIQwxJ2eIIQwZwpCfDTlDGGKIOTlDhjDEkKfJp6E5+TTkzMnTnLwMYcinnHkII0POPOQsQ8yJOWEecpaXIcyJOTHEEHNiTs4QQxgyJ3NiyDdDzhCGGGJOzpAh5sSQpyFnyJwwGXLmIWeZh5zFEIZ8ypkvGfJh3jJfYj5l3vIyhDkxb2HewnxqiCHMyXyJIS/zlCEMMSfmU0PMlwx5mW8yb83Jw7zFvGUIc/IpD/OWIR/mLfMW5kPMW57m5MyJecqZtzCfGmIIQ8xbzMnTvGQIQwxhPjXEvMWQp/mSM08Z8mHeYt4yhCFP+TQfwpCn+ZAzpyFnHnLmQ96GPMwJ85BPQ4acecgQQxjCnIYY8jIvGcIQQ848ZAjzEkPe5lM+zYcY8jQf8mE+hCEMecrvY8hvKb+BCXPyW8pvYF7ye8pvYJ7ym8pvYD7kt/V/xLfxK6FPt/oAAAAASUVORK5CYII='), 'select': (24, 72, 'iVBORw0KGgoAAAANSUhEUgAAALIAAABOCAAAAAChsRPWAAAEZElEQVRoBdXBAW7cVgJEwXr3P3TvJ7XS2IhiAwYmMKuab+QvlsfJ4+Rx8q2Rv1SYS36w/KE58lsTk381Rz5NbmFi8mXyRyZMfmdi8i8mLJ8mtzBh8mnyR5bL5DcmvzL5yeQWJkwYmSNGTBMj5pJjiJEPk9syjRwjpmmOzNGEIeaSD8unkTlyhAkLy2TCMhlhmUwsLJZlcpvclpGJZTJym0xMLCYTy4fJh2UyuYWJiYllYmKZMLFMTCbHxHKb3JYJy8Qy+b9lYjJhmZh8GDkmlsktzJFjYZlYWCYsLBOT5bKw3Ca3ZcKysEwuQyYmy7FMTL6MLCyTW5hMmFsTc2vC3JqYLJe55TK5LROWuTVhYpmYLMcyMfnBNLcmtzAxsdwmltuE5TYxWS7Ly+S2TFiW24SFZWKyHMvE5AfTcpvcwsTE5DIxuUyYXCYmk2PyslwmE5bJZcLCMjGZsExMfjBNLpNbmDCxXCYsl8mxXCYmFsvyMmFiYmK5TJhMJiYWk4nJbWFiuUxuYXJMDJkcQyaXIRMThhjyaY4wlxxDJsdoMZowxMTkNpccQ4wceZfJW+RdJm+Rd5m8RR4nj5PHyePkcfI4eZw8Th4nj5PHyeOEueRl8rO55DsTk/9GmJh8mfxsYvKNicl/I0yYfJr8bMLknyb/oTBhMkfmiJEPEyYMMTHN0WQuOebIO4QJy22yHMvkNmFhMZmYTEwmFhaTdwgTkw/LxMRym5iYsExMJiYTkwnLO4Q5chsysbDc5sixHMvEZGIyMVmO5R3CZMLEMjG3XCYTlmOZmExMJibLsbxDmJhYWCaWl4mJ5VgmJhOTiclyLO8QJiYWlonJl4WJCcvEZGIyMZmwvEOYMJlMJixfJkwsJpORicnEZGLyDmFyTOaIEUNuk2NiCKOJ0WRiYmh5h7zP8g55i8XkHfIWc+Qt8jh5nDxOHiePk8fJ4+Rx8jh5nDxOvjXk7xTmkh8sf2IueZn8bC75zsTkV8LE5MvkT0xMvkx+NjH5xsTkV8KEyafJn5gw+TT52YTJP01+K0yYMDJHjJgmRswlxxAjHyZM5sgcMfJhwoQhJqY5mswlxxx5CRMWlsmEZTLCMplYWCzL5DZhuU0mLJPbhIXFZGIyMZlYWExewsTExDIxsUyYWCYmk2NiuU1MPiwTE8ttYmLCMjGZmExMJiwvYY4cC8vEwjJhYZmYLJeF5TZHbkMmFpbbHDmWY5mYTEwmJsuxvITJhLk1MbeWY25NTJbL3HKZTJhYJuaWy2TCciwTk4nJxGQ5lpcwMbHcJpbbhOU2MVkuy8vExMIysbxMTCzHMjGZmExMlmN5CRMTk8vE5DJhcpmYTI7Jl4mJhWVi8mViYsIyMZmYTEwmLC9hwsRymbBcJsdymZhYLMuXCZPJZMLyZcLEYjIZmZhMTCYmL2FyTAyZHEMmlyETE4YYcpsckzlixJDb5JgYwmhiNJmYGFpe8gTLS/5yi+UH+cvNkR/kcfI4eZw8zv8AB1X/bQiJRoIAAAAASUVORK5CYII='), 'copy': (10, 259, 'iVBORw0KGgoAAAANSUhEUgAAAP0AAAAWCAAAAAAu3cVhAAAB2klEQVRYCeXBUW4kVQJFwTj7X/TlZbrSzJgWaqTiA1VEPlk+WT5ZPln+3uTb5HdM/hNymUf+3+TbZPIy+aXJDxOT3zGZ/DB5rzwmfzX5Npm8TH5p8sPE5HdMJj9M3iuPyV9Nvk3+x+SXJj9M/pHJvy6PyTFHGDIxuUwmhubIbYghJoYwjybmiLnkZY7maJojRkzTZI68SR6Tl8limSxfJpPFMvmyWCaTyWQysSYmE5OJ5WWxRkwmLJMRk8vkPfKYPJblMi0vk8lymXxZLhPLZGKZHBOTicnE5DY5JkwmJpYJk9vyHnlMLnNkcow8JpPJMfkyORaWycKyXCYmy7FMTG7LZcJkYmGZMGHIe+QxOSYWQ4a8TCaGTF6GzK3J3FouE5PlWCYmt+UyYTIxtyZMJpb3yGNyLCzHZJp8mUyOyeTbZLlNlttymZgsxzIxuS2XCZOJ5TZhsrC8Rx6TY2G5LJPly2RyWSZ/WiaXyeQyOSYmE5OJyW1yTJhMTC4TJgvLe+QxOSaTYzKZ3CbTYjK5LSwTy2RimVgTE4vJxOQ2sSZMJiaXCZPJ5D3ymFzmyBATk8tkMoSRyxDmyMQcMUdGE3PExORlaMLEyByZMDFH3iOfLJ8snyyfLJ/sD9m2Myakb1RtAAAAAElFTkSuQmCC'), 'header': (34, 99, 'iVBORw0KGgoAAAANSUhEUgAAAaoAAAAbCAAAAAAIBZROAAAEvUlEQVRoBe3BAY4c2WFEwXj3P3T610x1dYsSRUqADRO7EfnbHyJ/+0Pkb3+I/O0Pkf+H5sj/viH/l+bIr82RD/kwX/K75sjPzCO/NEeOIf+ROXLMkd8x5FfmJf/CHPl35ksY8huGfMpjHvk9Q35q3vIrQy5D/iNDLkN+y5BfmUf+2ZB/Yx4Z8huGfMrLPPKbhvzUfMgvDPkvDbkM+S1DfmXe8k+G/Nw8Mkd+bY58yre5hJHfNORn5oi55N+bI/+dOXLMkd8x5FfmiLnkB3PkZ+YSRob8hiH/IN/myGUyZHLMJcd8yzG3HHPJ25BjyGUuuQxhyNwyxJAhX+YWQx5DLnPkMpcc8y3f5pbLXHIMmdyGHHPEfMsxt8y3fJgjl8mQId/mkm9ziSHmyJd8mSMvc4u5hbnFvMTc8hhyDGFeYo6Yo3lpiHkL84ghjyGXIcfcwtxyzCPMLeaWb3PkmCPmFvOSecnLHHmZtxxzyzG35sgc+ZbLHHnMrXnEPDIvzSMvc4QhzCOGMGReGmLeYh4xR17mH8Q8Yh4xj5hHzC3fhlzmyDwyL80jtznymLeYR8xLhsyRWy5D3oYcc8QQE+aIIcccMeRlCHPEHDHEEIYYchliiDkyRwwx5DGfYo6YIxPmyBwxZI6YI0M+DLnMkQlzxJDLhDlyG/I2xByZI4bMESZDQx65DHnMkWMIQ25zxJBjCENe5i0MYcgcMUcMOYaYI+ZojjDkR/MphjDkNmSOMGQIQ+bI2xy5DLnNEUPehrwMecwRQwxhyJBvc8tbjjnyGHLMhzC3mCPMh9zmLQw5hgxhiDlyDDGEIUOYIz+YI8ccmQ9hbhnCkPmQIR+GXOYIc4s58mVuuc2RxxCGzIeG3OZbPuSYI48hx3zIPGLIMR9ym5dchhxDhjDEkMsQQxgyhCE/GnIZYj5kHhnCkPmQIR+GXObIPGLIZR65zZHHEIbMh4bc5pa3HHPkZcgxR17myBCGMEd+NGSOMEeYozliCEOOIeaIOZoj5siPhlyGzJGXOTJkCHM0R16GfJgjxxyZI0MYcsyRIS9z5GWOGDJHbnPk27zkLccc+bIMOebIbQhDzBHmyA/myBxhjjBkCEPMkWOIIQwZwpAfzZFjjsyR2xCGDGHIHHkZ8mGOMEeGMMQcYQhDXubIl2UIQ+bIbY58G5ojbznmEkaGHHPJsQwxR8wR5pJjeRnCHDFHDDHEHDFHjiGGMGSOzBFDHkMuc2SOXJYh5sgcmSNzybEY8mEIc8QQc8QcYYg58jKXMDKEIXPJMc0RJkNz5C3HvGXIl3lk3mK+ZR55GcIcMY8wjzDfGmIIc2TeYshjyGUI88i8Zd5iHhnyYT6EeYv51rzlZd4yR8wR88g8miNz5JHLPDLkyzwyjzBfYh65zZFjjphbjnmE+dYQQxhiHjFHXubIMUeYR+YR8wjzyJAP85ZjHmG+ZB55m0eGMIR5xNwyxBx55Nt8CUNu8y3M0ZBjLjnmSx5DLnOEueTbkCHHXDLEEIYwR0MMeQy5DPky38IcDWGOhlzmSxjyYW65zdGQYy4xR0M+zZcwhCGX+ZLLfIkh5sgjf44hf1n5A0yYI39Z+QPMS/668geYW/7C8geYL/lL+x9QFUA6Ms/XOQAAAABJRU5ErkJggg=='), 'operations': (34, 99, 'iVBORw0KGgoAAAANSUhEUgAAAbMAAAAbCAAAAADTvj5sAAAE2klEQVRoBe3BAY4jBnZEMb77H7rypZbUHQOOZw1skjGWzH/8bvIfv5v8x+8m//G7yf9Dc/J/aU7+t8zJr8kP85RfNSd/Zj7yl+bkDPmXzVP+tjk5Q37ZPOVvGvKL8jEf+TVD/tR8y18Z8jDkXzRv+buGPAz5RfOWv2fIL8rbfOQXDflT80P+wpC/a77lbxryr5pv+ffLl3kII79mTv7MnJiH/M/m5G+aE/OQv2fIv2hOzEP+7fJlTh4mQyZnHnLmS8685MxDvg05Qx7mIQ9DGDIvGWLIkKd5iSEfQx7mxNCQL/OQM2QyX3LmJUPOPORhyJBvQx7mNCcMOfOQM2SewpAhD/MQc2IIQ57yNCdv8xLzEuYl5i3mJR9DzhDmLebEnOatIeZbmI8Y8jYnD3MyHznzEvOSeYl5a07MW8y3vM3Jw5zmxJyYl5ifYk5DzrxkTgwxJ095mJOPeWk+Yj4yb81H3uaEIcxHDGHIvDXEfIv5iDl5mZOnOZmPmI+Yl+Yj89YQ8xHzLS9z8jSnOTFkPmJ+iiFDzEfmZE4M+ZKHId+GnDkxxIQ5MeTMiTl5GcKcmBNDDGGIIQ9DDDEnc2KIIW9z8jQnQ8xpTszJkIcJc2LIw5A5McQQc/IyJ09zmpMhc2KIIWdOhhgyJ4YMMSdDXvIw5GNOzhCGvAxhyBnCkLf5FoYwZE7MiSFniDkxpzlhyB8M+TJkCHMawpAhP8yJIWdOhjBkTgx5G/JlyJwMGcKQOTlzMmKIIQwZMg8Z8pIzJx9DzvwQ5iXmhPkhL/MtDDlDhjDEnJwhhjBkCHPy383J05wMYWh+yJAv8xJzcoYMOUOGMORlTp7mZMiQ+SFDHuY0xJD5IUPmoSFvOXPyMeTMD5mPGHLmh7zMWx6GnCFDGGLIwxBDGDKEIX8wJ09DDGFofsiQh/mIIQ9DhpwhQxjyMidPQ8xLzA8Z8jA0hCHzQ4ZGoyFvOXPyNuTMyducDGEIc/JHQ+aEOWFOc2IIQ84Qc2LInJiTP5iThzmZE/OWtzk5czInhpw5zQlD5sSQtzl5mBPzkjl5G/I0X8KQOfmYp8xTPnLm5GkZcubkZQhDzAlz8gdzMicMOUOGMMScnCGGMGQIQ/5oTs6cGMLQnLwNOUMYYk7OkCFnyBCGvM3JmRPmS8zJ25Cn+RKGzMnHPDVP+ZYzD2FkyJmHnGWIOTEnzEPO8jaEOTEnhhhiTszJGWIIQ+ZkTgz5mIeYE3NiyDzkLIacIebEnJwhc2KIIQx5m4eYkzNPYR5yFkOe5ilnyDyECfOQecgPOfMtQ57mI/Mt5kvmI29DmBPzEeYjzJeGGMKczLcY8m2+hfkI85EhD/Mt5ktzMh8xJ4Z8m295mKec+ciQL/MU5sR8hHnIPOSHPMxHhjzNR+YjzJfMR17m5MyJecmZjzBfGmIIQ8xHzMm3+ciZt5z5yJCH+QjzlCHMSxjCkG/zkad5yMN8ZMiXecgZwnyEOTEnP+XLPIUhL/MlzGnImYececrHkIc5YR7yZciQMw8ZYghDmNMQQ/6becrDvOXLPIUhT3MacuYhQ8485QxhyE/zlJc5eZkvMeTLnDwMeZgvOUOYk5/y+xjy14b8c+U3MGFO/tqQf678BuYtf21O/rnyG5iX/IIh/2D5DcxTfsmQf7D/AuGkXDoe68bIAAAAAElFTkSuQmCC')}


def ca_anchor(frame, sap, page):
    import base64
    x0,y0=max(0,sap.left),max(0,sap.top)
    x1,y1=min(frame.width,sap.left+sap.width),min(frame.height,sap.top+sap.height)
    if page in ("initial","header","operations"):
        x1,y1=min(x1,x0+1200),min(y1,y0+280)
    if x1<=x0 or y1<=y0:
        return None
    roi=np.asarray(frame.crop((x0,y0,x1,y1)).convert("L"))
    roi=cv2.threshold(roi,130,255,cv2.THRESH_BINARY_INV)[1]
    dx,dy,encoded=_CA_LABELS[page]
    template=cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)
    for scale in (1,1.25,1.5,1.1,.9,1.75,2):
        test=cv2.resize(template,None,fx=scale,fy=scale)
        if any(i>j for i,j in zip(test.shape,roi.shape)):
            continue
        scores=cv2.matchTemplate(roi,test,cv2.TM_CCOEFF_NORMED)
        _,quality,_,(x,y)=cv2.minMaxLoc(scores)
        if quality<.79:
            continue
        scores[max(0,y-10):y+11,max(0,x-15):x+16]=-1
        if scores.max()>quality-.05:
            raise RuntimeError(f"CA01: ambiguous {page} screen.")
        return x0+x-round(dx*scale),y0+y-round(dy*scale),scale
    return None


def ca_guard(sap,page):
    check_input_window()
    handle,title=foreground_title()
    if handle!=sap._hWnd:
        phrase={"select":"select type","copy":"create using copy function"}.get(page)
        if not phrase or phrase not in normalize(title) or not sap_in_front(sap):
            raise RuntimeError(f"CA01: unexpected SAP dialog on {page}: {title}")
    return handle


def ca_wait(sap,page):
    end=CONTROL.now()+SETTINGS.screen_timeout
    time.sleep(.25)
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        frame=screenshot()
        anchor=ca_anchor(frame,sap,page)
        if anchor:
            ca_guard(sap,page)
            logger.info("CA01: detected %s screen at %s",page,anchor)
            return frame,anchor
        time.sleep(.2)
    raise SapScreenTimeout(f"CA01: {page} screen not detected. Check SAP. {cs01_read_bar(frame,sap)[:180]}")


# Individual SAP font samples from the supplied copy and initial screens.
_CA_GLYPHS = {'G': 'iVBORw0KGgoAAAANSUhEUgAAAAoAAAAOCAAAAAAzyNJ3AAAApUlEQVQIHQGaAGX/Aev/AAEAAAAA/wAB6QEC+wIEA/z9/AHp/gEK9Q7tCAIAAe7/5W/y0B5+n6YB6Otpgjr3+7aSugHlbGQ0CfMKA/gAAchTwAcH/wQB/gUBzW+mC/kL/PwE/AHKWL4M9zbw+QdmAe1kbSgM+/jfd6wB7suHjhwCA8qIpgHs/992w/8FTn8cAev3CwL9/QD/BwAB7AD/Af8AAAAAAeLtRWW5gtKjAAAAAElFTkSuQmCC', '0': 'iVBORw0KGgoAAAANSUhEUgAAAAoAAAAOCAAAAAAzyNJ3AAAApUlEQVQIHQGaAGX/AecD+gQBAAIE/f4B5/0G/wEC/v0BAgHq/AOxj9xMkAkAAen/nxRQ/t6TkfsB4QJklQsJ9GxsIAHt2J+H/gbxfD1SAePPgbQAAf2ECncB7Md4x/YG+3gfYgHl7W6tBPn/dzhPAeX8ObwT/gFgeSgB7vWq6GsPpcWLAgHs+QWAmwBdgQX+AeoI//r5BQEA/wAB5AEN8wf9/gAAAMx+R7JbJ7fLAAAAAElFTkSuQmCC'}


def ca_distinguish_g(frame,anchor,rect,expected,observed):
    """An OCR 0 is never accepted as G without independent pixel evidence."""
    import base64
    if len(expected)!=len(observed) or expected==observed:
        return False
    differing=[i for i,(a,b) in enumerate(zip(expected,observed)) if a!=b]
    if not differing or any(expected[i]!="G" or observed[i]!="0" for i in differing):
        return False
    scale=anchor[2]
    for i in differing:
        x,y,w,h=cs01_rect(anchor,(rect[0]+2+10*i,rect[1]+3,14,18))
        area=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
        scores={}
        for letter,encoded in _CA_GLYPHS.items():
            sample=cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)
            sample=cv2.resize(sample,None,fx=scale,fy=scale)
            scores[letter]=float(cv2.matchTemplate(area,sample,cv2.TM_CCOEFF_NORMED).max())
        logger.info("CA01 character %d: G match %.2f, zero match %.2f",i+1,scores["G"],scores["0"])
        if scores["G"]<.84 or scores["G"]-scores["0"]<.12:
            return False
    return True


def ca_read(frame,anchor,rect,value,label):
    field=cs01_rect(anchor,rect)
    ok,actual=exact_field(frame,field,value)
    if not ok and len(value)>1:
        x,y,w,h=field
        # SAP uses a monospace font. Trim only trailing blank space or the cursor.
        right=x+min(w-2,round((4+10*len(value))*anchor[2]))
        gray=np.asarray(frame.crop((x+2,y+2,right,y+h-2)).convert("L"))
        bw=cv2.threshold(gray,150,255,cv2.THRESH_BINARY)[1]
        if np.any(bw==0):
            crop=cv2.resize(bw,None,fx=5,fy=5)
            crop=cv2.copyMakeBorder(crop,32,32,32,32,cv2.BORDER_CONSTANT,value=255)
            actual=pytesseract.image_to_string(crop,lang="eng",
                config="--psm 8 -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-/").strip()
            ok=actual.upper()==value.upper()
    if not ok and label=="copy Material":
        ok=ca_distinguish_g(frame,anchor,rect,value.upper(),actual.strip().upper())
    if not ok:
        raise FieldVerificationError(f"CA01 {label}: expected {value!r}, read {actual!r}. No submission.")
    logger.info("CA01 verified %s = %s",label,value)


def ca_pair(sap,page,anchor,value):
    boxes=((240,184,409,25),(240,211,49,25)) if page=="initial" else ((225,43,409,25),(225,70,49,25))
    for rect,target,label in zip(boxes,(value,SETTINGS.plant),("Material","Plant")):
        ca_guard(sap,page)
        if ca_anchor(screenshot(),sap,page)!=anchor:
            raise FieldVerificationError(f"CA01 {page} moved before {label}.")
        paste_sap_value(target,"CA01 "+page+" "+label,rect=cs01_rect(anchor,rect))
    frame=screenshot()
    if ca_anchor(frame,sap,page)!=anchor:
        raise FieldVerificationError("CA01 fields changed unexpectedly.")
    ca_guard(sap,page)
    if page=="initial":
        return ca_material_sample(frame,anchor,boxes[0],value)


def ca_radio_selected(frame,anchor):
    # Routing is first; three other radio controls must be clear.
    checks=[]
    for cy in (56,83,110,137):
        x,y,w,h=cs01_rect(anchor,(12,cy-3,6,6))
        center=np.asarray(frame.crop((x,y,x+w,y+h)).convert("L"))
        checks.append((center<110).mean()>.16)
    return checks==[True,False,False,False]


def ca_saved(bar,material):
    text=" ".join(bar.lower().split())
    if re.search(r"\b(?:not|errors?|failed|no|already|cannot|cancelled|canceled|unable|will|could|must|warnings?|never|to be)\b",text):
        return False
    ids=re.findall(r"\bmaterial\s+([a-z0-9_-]*\d[a-z0-9_-]*)\b",text)
    if any(v.lstrip("0")!=material.lower().lstrip("0") for v in ids):
        return False
    return bool(re.search(r"\b(?:routing|task list)\b.{0,145}\b(?:created|saved)\b",text))



# The title can repaint before the fields. Match Overall Status or the
# Operation Overview table caption independently of the title.
_CA_BODY = {'header': (29, 538, 105, 19, 'iVBORw0KGgoAAAANSUhEUgAAAGkAAAATCAAAAAC2UHxBAAABGUlEQVQ4Eb3BQW4bQQAEMdb/H92ZHRmCD0aM5CAyn5JPyafkn0wm/yEvc+Q3k8mXOTJ5m/wkjwmTX0wm14Rl8jb5SR7LY/J3k8k1uSZvk5/kmFxrwsSIaZojJpNrueZojszRxMSQI8fkWhYmy2Tkmkwm1+SaXJOJicliOXJMrmVimVgmX5bJ5GXkmLwsExOT5UuOybVMJgvL5DFkMnkbmRxDJiYmk5cck2uxLOZqwsQymXwzTUwsExMTQ44ck2sxLZZrwsIymXwzTSwsExOTY3LksTwmjJg8Jiwsk8k308TCMjExeSxHHhMmx+RYHhMmk8nkWphMTCYTk5HHcuRljjwmjyGTY45MJtc8wshoMTKaDHnkU/Ip+ZQ/ByCyFJd72AQAAAAASUVORK5CYII='), 'operations': (36, 266, 161, 20, 'iVBORw0KGgoAAAANSUhEUgAAAKEAAAAUCAAAAADAPQKsAAABdUlEQVRIDc3BMZZTSQBFMd39L/pN/fKQuA+YgMBSvl2+Xb5dvl2+XV7myEcTk9+bI59M/kYeEyafTEx+Z8Lkg8nfyGN5TD6Y/NHymPwbOSaPyTzCEHM0R+ZoYo6YR14m15owGWIawjQxZGJi8ibH5FpGJpPJyDWZmExMJpaXybUsTJPJiIVpMpksJpZ3OSbXNGGZmCb/WyYmE5OJyTW5lollYpowsUwmlsXE8i7H5FomLAvL5JgjE5PlWCYm1+SaJpOFacJkMllYpqHJuxyTa5mwzNWEiWVishzTxOSaXItlMleTY1lM5mpa1uRdjsljMmFZrgkLy8RkOZaJyTV5TEyL5Zoc02IyudYy8kMey2MyMZk8JiwsE5OJycTkZXlMDDF5TI4hJpNrZOSHPCZMTEwmjwmTycRkYjIxeZkwOSZMLJPHhMnEYsTkh7zMEeYR5sjkmCNGE3PExOSXOfKYHHNk8pgwMUdMmPyQN5OvkjeTr5Jv9x9o9P0VFuUuZAAAAABJRU5ErkJggg==')}


def ca_body_stamp(frame,anchor,page):
    import base64
    dx,dy,dw,dh,data=_CA_BODY[page]
    x,y,w,h=cs01_rect(anchor,(dx,dy,dw,dh))
    label=cv2.imdecode(np.frombuffer(base64.b64decode(data),np.uint8),0)
    label=cv2.resize(label,(w,h))
    region=np.asarray(frame.crop((x-4,y-4,x+w+4,y+h+4)).convert("L"))
    mask=cv2.threshold(region,130,255,cv2.THRESH_BINARY_INV)[1]
    if cv2.matchTemplate(mask,label,cv2.TM_CCOEFF_NORMED).max()<.70:
        return None
    plant=(240,319,49,25) if page=="header" else (223,317,47,26)
    stamps=[]
    for rect in ((180,211,409,25),plant):
        ink=field_signature(frame,cs01_rect(anchor,rect))
        if ink.sum()<8:
            return None
        stamps.append(ink.tobytes())
    return tuple(stamps)



def ca_material_sample(frame,anchor,rect,material):
    # Use only the verified value from this row. SAP renders ten pixels
    # per character at the supplied scale. Reject extra trailing ink.
    x,y,w,h=cs01_rect(anchor,rect)
    if anchor[2]!=1 or 4+10*len(material)>w-25 or not material:
        return None
    gray=np.asarray(frame.crop((x+4,y+4,x+w-25,y+20)).convert("L"))
    end=10*len(material)
    if np.any(gray[:,end:]<130):
        return None
    cells=gray[:,:end].reshape(16,len(material),10).transpose(1,0,2)
    if any(cell.std()<12 for cell in cells):
        return None
    return cells.copy()


def ca_check_material(frame,anchor,material,page,sample):
    rect=(180,211,409,25)
    current=ca_material_sample(frame,anchor,rect,material)
    if sample is not None and current is not None and sample.shape==current.shape:
        scores=[float(cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0])
                for a,b in zip(sample,current)]
        logger.info("CA01 %s Material minimum character match %.3f",page,min(scores))
        if min(scores)>=.97:
            logger.info("CA01 verified %s Material %s against initial field",page,material)
            return
        if min(scores)<.85:
            raise FieldVerificationError(f"CA01 {page} Material: character {int(np.argmin(scores))+1} differs from initial {material}. No submission.")
    ca_read(frame,anchor,rect,material,page+" Material")


def ca_check_status(frame,anchor,status):
    if SETTINGS.ca01_status!="4":
        ca_read(frame,anchor,status,SETTINGS.ca01_status,"Overall Status")
        return
    import base64
    x,y,w,h=cs01_rect(anchor,status)
    if anchor[2]==1:
        sample=cv2.imdecode(np.frombuffer(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAoAAAAQCAAAAAAKFLGcAAAAl0lEQVQIHTXBTQoBcRwG4PcdYyMlHxsya0tlSuIOOAkHcAFHsJOaI0wiC8qGrTVbtjZC5v971dQ8Dx2IlChAgieIQuqbBwXIhsdLABqlaP48NcUEePSXk30NlGkUzrpxHZQtVjt/sK16tHsnDtU6lzy+ounHT3KFW4VOHn6ufWgYBcjevXXg6MzXeJMUr2UaIYAQKGQoZP564UPfBNU6KgAAAABJRU5ErkJggg=="),np.uint8),0)
        field=np.asarray(frame.crop((x+3,y+4,x+w-3,y+20)).convert("L"))
        if not np.any(field[:,11:]<130) and cv2.matchTemplate(
                field[:,1:11],sample,cv2.TM_CCOEFF_NORMED)[0,0]>=.97:
            logger.info("CA01 verified Overall Status 4 from SAP digit sample")
            return
    ca_read(frame,anchor,status,"4","Overall Status")


def ca_verified_form(sap,page,material,sample=None):
    _,anchor=ca_wait(sap,page)
    end=CONTROL.now()+SETTINGS.screen_timeout
    previous=None
    failures=0
    last_error=None
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        time.sleep(.22)
        ca_guard(sap,page)
        frame=screenshot()
        if ca_anchor(frame,sap,page)!=anchor:
            previous=None
            continue
        stamp=ca_body_stamp(frame,anchor,page)
        if stamp is None or stamp!=previous:
            previous=stamp
            continue
        try:
            ca_check_material(frame,anchor,material,page,sample)
            plant=(240,319,49,25) if page=="header" else (223,317,47,26)
            ca_read(frame,anchor,plant,SETTINGS.plant,page+" Plant")
        except RuntimeError as exc:
            if "No submission." not in str(exc):
                raise
            failures+=1
            if failures>=3:
                raise
            last_error=exc
            logger.warning("CA01 reading a new frame after %s",exc)
            previous=None
            continue
        fresh=ca_recheck_form(sap,page,anchor,stamp)
        return fresh,anchor,stamp
    if last_error:
        raise last_error
    raise SapScreenTimeout(f"CA01 {page} fields did not settle. No submission.")


def ca_recheck_form(sap,page,anchor,stamp):
    ca_guard(sap,page)
    frame=screenshot()
    if ca_anchor(frame,sap,page)!=anchor or ca_body_stamp(frame,anchor,page)!=stamp:
        raise RuntimeError(f"CA01 {page} changed after verification. No submission.")
    return frame


def _save_wording(code,text):
    """Extract only transaction-specific wording, never an OCR identifier."""
    if re.search(r"\b(?:not|no|never|cannot|failed|failure|errors?|already|unable|cancelled|canceled|rejected|unsuccessful|unsuccessfully|partially|invalid|incomplete|warnings?|will|could|must|would|should|can|to be|without)\b",text,re.I):
        return ""
    for line in text.lower().splitlines():
        line=" ".join(line.split()).strip(" .!")
        if code=="CA01" and re.fullmatch(
                r"(?:routing|task list) (?:(?:was|has been) )?(?:successfully )?(saved|created)(?: successfully)?(?: with group\b.*| (?:and |for )?material\b.*)?",line):
            return "Routing saved" if "saved" in line else "Routing created"
        if code=="MMSC":
            if re.search(r"\bfunction (?:(?:was|has been|successfully) )?carried out\b",line):
                return "Function carried out"
            if re.search(r"\b(?:storage locations?|data|material|changes)\b.{0,90}\b(?:saved|updated|maintained|changed|created)\b",line) and not re.search(r"\b(?:bom|routing|version)\b",line):
                return "Storage locations saved"
        if code=="CS01":
            if re.fullmatch(r"creating bom for material\b.*",line):
                return "Creating BOM for material"
            if re.search(r"\b(?:bom|bill of materials?)\b.{0,100}\b(?:saved|created)\b",line):
                return "BOM saved"
        if code=="MM02" and re.fullmatch(r"material\b.{0,90} (?:changed|saved)(?: successfully)?",line):
            return "Material changed" if "changed" in line else "Material saved"
    return ""


def _retry_save_read(code,sap,material,first,frame):
    """One read-only retry of a live save. Never use this for historical CSV recovery."""
    message=_save_wording(code,first)
    if not message:
        return None
    def valid_screen(image):
        hwnd,title=foreground_title()
        if hwnd!=sap._hWnd:
            raise FieldVerificationError(f"{code}: SAP focus changed during save check.")
        patch=_status_patch(image,sap)
        if patch and patch[0] in ("red","yellow"):
            raise SaveUnconfirmed(f"{code} warning or error after Save. Verify SAP.")
        if code=="CS01" and not (cs01_anchor(image,sap,"initial") or CS01_INITIAL_TITLE in normalize(title)):
            return False
        if code=="MMSC" and not mmsc_screen_kind([],title):
            return False
        return bool((patch and patch[0] in ("green","blue")) or sap_green_status(image,sap))
    if not valid_screen(frame):
        return None
    narrow=getattr(ACTIVE_STATUS,"text","")
    issue=_material_issue(code,material,first)
    if issue:
        _flag(code,issue)
    if code=="CA01":
        group_issue=_group_issue(first,narrow)
        if group_issue:
            _flag(code,group_issue)
    logger.info("%s: rereading SAP status once for CSV material %s. No repeat Save.",code,material)
    time.sleep(.35)
    CONTROL.checkpoint()
    new=screenshot()
    if not valid_screen(new):
        raise SaveUnconfirmed(f"{code} status disappeared on retry. Verify SAP.")
    second=cs01_read_bar(new,sap)
    if foreground_title()[0]!=sap._hWnd:
        raise FieldVerificationError(f"{code} lost focus during status retry.")
    if _save_wording(code,second)!=message:
        raise SaveUnconfirmed(f"{code} save message not confirmed on retry. Verify SAP.")
    retry_issue=_material_issue(code,material,second)
    if retry_issue:
        patch=_status_patch(new,sap)
        if patch and _reread_status_id(patch[1],code,material,message):
            logger.info("%s material %s verified on isolated status line",code,material)
            if not issue:
                _flag(code,"Retry "+retry_issue+" (matched on reread)")
            retry_issue=""
    if retry_issue and retry_issue!=issue:
        _flag(code,"Retry "+retry_issue)
    if code=="CA01":
        group_retry=_group_issue(first,narrow,second)
        if group_retry and group_retry!=group_issue:
            _flag(code,group_retry)
    if not getattr(ACTIVE_STATUS,"notes",None) and not re.search(r"\bmaterial\s+\S+",first,re.I):
        _flag(code,f"OCR retry for CSV material {material}: {first.splitlines()[0][:120]}")
    _confirmed_message(message)
    logger.info("%s: save confirmed by repeated wording. Continuing %s.",code,material)
    return "ok"


def process_ca01(sap,row):
    material=cell(row,MATERIAL_COLUMN)
    reference=SETTINGS.ca01_reference.strip().upper()
    if not reference or material.upper()==reference:
        raise ValueError("CA01 needs a reference material different from the target.")
    ensure_sap_active(sap)
    dialog=None
    if cell(row,STATUS_COLUMN).startswith("Stopped CA01 - CA01 copy Material:"):
        current=screenshot()
        dialog=ca_anchor(current,sap,"copy")
        if dialog:
            ca_guard(sap,"copy")
            # The underlying target and the modal copy source occupy different fields.
            base=(max(0,sap.left),max(0,sap.top),dialog[2])
            ca_read(current,base,(240,184,409,25),material,"existing target Material")
            ca_read(current,base,(240,211,49,25),SETTINGS.plant,"existing target Plant")
            sample=ca_material_sample(current,base,(240,184,409,25),material)
            step(f"{material}: resuming CA01 in verified Copy From dialog")
    if not dialog:
        step(f"{material}: opening CA01, reference {reference}")
        ca_guard(sap,"initial")
        hotkey("ctrl","/")
        time.sleep(.15)
        paste_sap_value("/nCA01","transaction",command=True)
        _,anchor=ca_wait(sap,"initial")
        sample=ca_pair(sap,"initial",anchor,material)
        step("CA01: Copy from")
        click(*cs01_rect(anchor,(112,153,1,1))[:2])
        frame,dialog=ca_wait(sap,"select")
        if not ca_radio_selected(frame,dialog):
            click(*cs01_rect(dialog,(15,56,1,1))[:2])
            time.sleep(.2)
            frame=screenshot()
        if ca_anchor(frame,sap,"select")!=dialog or not ca_radio_selected(frame,dialog):
            raise FieldVerificationError("CA01: Routing radio button not verified.")
        ca_guard(sap,"select")
        press("enter")
        _,dialog=ca_wait(sap,"copy")
    step(f"CA01: copying routing from {reference}, plant {SETTINGS.plant}")
    ca_pair(sap,"copy",dialog,reference)
    press("enter")
    frame,anchor,stamp=ca_verified_form(sap,"header",material,sample)
    status=(240,535,39,25)
    ca_guard(sap,"header")
    step(f"CA01: setting Overall Status to {SETTINGS.ca01_status}")
    paste_sap_value(SETTINGS.ca01_status,"CA01 Overall Status",rect=cs01_rect(anchor,status))
    ca_recheck_form(sap,"header",anchor,stamp)
    press("enter")
    frame,anchor,stamp=ca_verified_form(sap,"operations",material,sample)
    old=cs01_read_bar(frame,sap)
    if ca_saved(old,material) or _save_wording("CA01",old):
        raise RuntimeError("CA01: prior routing confirmation visible before Save.")
    fresh=ca_recheck_form(sap,"operations",anchor,stamp)
    point=cs01_save_button(fresh,anchor)
    before_sap_save()
    ca_recheck_form(sap,"operations",anchor,stamp)
    step(f"{material}: CA01 clicking Save at {point}")
    click(*point)
    end=CONTROL.now()+SETTINGS.screen_timeout
    while CONTROL.now()<end:
        time.sleep(.25)
        ca_guard(sap,"save")
        frame=screenshot()
        bar=cs01_read_bar(frame,sap)
        logger.info("CA01 SAP status: %r",bar[:220])
        if re.search(r"\b(?:not saved|cannot|already exists|not created|error|failed)\b",bar,re.I):
            raise RuntimeError("CA01 rejected: "+bar[:180])
        if (_save_wording("CA01",bar) and _group_issue(bar,getattr(ACTIVE_STATUS,"text",""))):
            recovered=_retry_save_read("CA01",sap,material,bar,frame)
            if recovered:
                return recovered
        if ca_saved(bar,material) and (not re.search(r"\bmaterial\b",bar,re.I) or
                re.search(r"\bmaterial\s+0*"+re.escape(material)+r"(?=[.!]?(?:\s|$))",bar,re.I)):
            _confirmed_message(bar)
            return "ok"
        recovered=_retry_save_read("CA01",sap,material,bar,frame)
        if recovered:
            return recovered
    raise SaveUnconfirmed("CA01 Save clicked once. Verify routing in SAP before retrying.")


# MM02 production version creation.
_MM02_IMAGES = {'initial': (33, 99, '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'), 'views': (3, 3, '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'), 'org': (8, 42, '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'), 'data': (25, 139, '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'), 'tabs': (-57, -11, 'iVBORw0KGgoAAAANSUhEUgAAAEQAAAAXCAAAAACXYrY3AAAEYklEQVQ4EU3BS4ikVxXA8f85935V1VPTAZOYiYiLKKggaAiETFRCEggxIAiiSExWbrQyVV3Vj5lmCD4ILjRV3fV93aSdLLJLfIGIBNEs1DzABBJFV6IiuhhdZWa6erq6uuq79xwbRxx/P5nWLtwkLuJeQDgS5X8sRyn8qCBpxAxwccBpTJdU9v/25j6OcEM8bt6azn7I5v96613jpsb8rtn9d7n85XeX23Nuinekuz8m11568MMCzg11c/HPxatPIC999n3O/7vsv/686E8+/UETbtLL/OJxuVpeiCIIQspLVoPzbD+k3fMEgThrJk4I+HbXGH89hcX1o4YtNVtYow51HHXkankhqIuAmTTmCNiwr3l3QwrcKMju4MB21xlfrHXKpCW8x06Rs+Qw7Mm18rwGE3BRrwsy7qO++M6GREGoEU44sN11ys2ZpfPuzfzt7FbE23IYnZNr5UYQB8dePbuMAXmr77KzrhE40NfvuQPcgfE52F0/mn9jLsEN00Z+5tYchwPZL9dDVkvT4vWfj5sZxX2rj++sLyJQ+8UHHl0mBXHZ7jrPdUR7VcNDxrJtjkKOwzXZL9c1i0/elJd1O1pQPI/7zs5aCkBafio99vCs3XLxsuvsdZReVRAyZnlzK6Y4XJVJOVAXn73hv8ylugK57OdQraUA+HxTH72vrS0XL7vOXkfpVQVqkrNtboUch2syKQcCvPJyEedjRYFU9VOsVnMA2ocXD5Yfk7OnXLzqOnsdpVcVhIyZXdiKKQ7XZFIOBPjNT+NCS0GBVPVTrFZzACR+LdRPLh4SF6+6zl5H6e6G1HRy0t7zIcVRTyblQAB56+hnVrkokKp+itVqDsDilq80v/jJppmLV11nr6M++M4kFBm7LZBDjsMNmZQDAayQ1360YypAqvopVqs5cEJWP/fIYRN18arr7HXUVy0tS5b8zel3xyHH4brsVwMBwrx448c7RgBS1c+hWk0RmJ9+6gufOSJHoOo6ex31r7YW7ZyxZ4qnq5DDaEMmu52I47j/4Z4iNWe6dO3SOS12By6A+NtnsyPi2Z7rGaP1RghAPW+nlaxlXeS9czLdHiRBRNAYcyK7Uq4fHL+wsoQLrevNLOBZgo5WjPG3ZpIAbaYV5v69mI8urciV3UEU3CGEnGKQehbLXsNGT885YacXwUHEs41XjEsrCzvlQkqt1jyG6eyWensg179/7xnEOeHz4vRUj/cX7zwp/oP7b+c/ivYh0DrcP/xVF3/xU3fmICDNA2m6p/rq0mtPyOTF+97Pf2XR1Krfze98yfnhJ85EcAp3A+J8Nv/tl336ysc/UDfAETXBk1+d/vFxmfzp91dAcMBEOWrdrnd/VPzvb1+pBaPADbBGu3HvR471z3/9R63giJrgufHe4oEzMlskVW4wEQ2Wsqo3r7SaCZyIGyc8W0sXwZMGHBNREzyrSAoyzbUq4IALLjZbtnDQdncVnIgbCJZMQ5HCglYN7iomeA4Sjhv/BggNadPJc+mgAAAAAElFTkSuQmCC')}


_MM02_IMAGES.update({'mrp4': (42, 428, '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'), 'overview': (9, 42, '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'), 'details': (10, 340, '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'), 'report': (425, 262, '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'), 'new': (543, 524, 'iVBORw0KGgoAAAANSUhEUgAAAF8AAAAUCAAAAADOuL6GAAAEmklEQVQ4y61VbWgcRRieeWd29+7y3cM0BqMlsTYmilErNSRCFEqrRUL0jw1BRKs2WjCVlloKwR+WCkX7I1CxolZtEWwx4hcIgSJWqNZqa9AaS9NaTZpcc7WXy+3t7nw5s3u5XKP+EFyYnd3Zd9+P533mGTyL/s/LJ2U5SyGEUTQAZ8J1XLRQC89qYRWpUpt/vbBSSMKCP4zpYpMSp//dvxCUECXV/K8KQIWXkPNlRO/RbLyap+hNyqIfWfwYhQ4n7RaClS95jGtvxqdeURDaiT9bq96fc5lcOShlWgiWZzLAAoRCgQwUYlz7zLYlqyvrkt/liatmiRKuFJnWl5UIGPf8HMvmb+4LTCYJy0OM5HVAyQXIMDWbwJtc5bgBsCpAUkpFApXhLJfN+Z7nc20s7WcyMxND93VNSisxy1VcBQpSXsBcFJRZMs5jgSulkLPcYdJLhM1QoNPXs8DdY59TiymsM6YcLMQCphJY2jXKQShm6SS4ZHkIek5PbXU8EVOKeRycaqFoIqhIA7Xixw44jHMGviQUfGbaiyACUlo3PbZ3tlJnpLF7t+G6xjl7zxpPqh33ziT8pzb4QpfJkEWJRWp3jvzE5dv19fVXxD3n9zSsONveVN10Q8rz735RUct20GhtXbLLy4UdhKhfNpnbND3iKYEk/mj74ekNa6ZWnfnZdUfGTrpw6gHLGMV9xbkGqomfoMMvfJjq78bHr3928kz97vHps313TkhOqcH69/6hS+m1mYShBY78I66Abh+c0OFofvCJ9mxf7qtry887o7H2dPyiWM6LBNcjUTXuDz7Znn0087FnalcdECfr8xOqQKZfJ5uD2MBSE0rzB4eLQkPZbb/lYIbSpG2O1FlyWfs4pFY//IH8vryxhPoYYUkuQ1sWllrMNgEd/0DNstXINpw3YN+YfM7LJeIyxJ/KkPNS508GdjzuC3V5ZiOmIM/R1m/g8NMtO1O/XFNR4Hh0n8s0z8z0Y4ujKWGWYFX605axB21DFGOxbNvm5bTzEI42WOEvjAH3Jt8BoJVlQ6npixe2OB1HT7u3JW/54lRvtMN87CAgEv0I99dUDqWmLlzcBtihZHTqkzaL8ayuDDR9GOk5N9Nx9Dg2lFYQwhRuXOFs2ZsGkqw66ylpKa++4jNSS9f+lm5QYeG28iV3xR+7NsWqK7UNIkLOBYAwyfiYxqVl25o9juPFSW5XYoyapDX+eF5ZYqq3XnM/tnnfDzly8Gux9K7dD13K37rPbcXEUMEiVlzRbzvv2E7Lnn/jpGvv/xIeGbkCSxJHnKA/53AWBDxgwfB+Ik646yKVocg0IKSRR8XA1hjjvdBDg9sPUdJ4pMuSK5Y0VoBunTZmr71a7ibe6xQSr4ceEjQPk4HhFnrsYPfrsY2vuAZqQ5eOddsoPVzOwqzxJbUgleYucYiWBlMVRRRUKGkAhS5LKNHjSBXNn4CAIyhqoKEPgkJ7Q4kMTwT9rPtSlEccyqXBEuNITNWCj0IqxSEBo9KtghDFi88V/PeDpuSDbhlefKTgqHxcNCq8mju9OtzVERZ5wiVqv2BiMML/dEiFi38B4m6ZfTe6RY0AAAAASUVORK5CYII='), 'check': (709, 45, 'iVBORw0KGgoAAAANSUhEUgAAAGMAAAAVCAAAAAB3Kw+VAAADZUlEQVRIx5VVTYgURxR+r6q6e3r/ZiUQXRIw7iUkmBxcSHLLYSUE1D0Eg5INCSFBwaAgQTSQkBwCOUQPIuhByMWIBxXdsKy3RASV/J0kPyDEgGSW/Ky6u5nZ7q56r1Ld87M909Ob+B2Gqeqq7/197xUuWwfIIbfAbJX+CugGdw64j9j6058EQFkQgOkWWigD2jU54L9syMxVW7yWgTx1fwgQKa40Y+k5ZWQsgj42u22Y/o51wlwK2X3zTSOwdtVf7gQo0GDxHucX8hATlyPSgdFExOL5xRfY2vZZ2wSzmZh/Md20nb10N7dwUJyFYKHojJGCfbi53eUI5541/1CfXKBSSOlt4VJpmyyFlIheWeXiJQjow6lT83d//mr/YhhHKgHPmQ08sBz5GAg7yHHdonImXNZSnpQMHWxXHE3/RdGElQLoxpmj26waHb0KixUPvYB0iDYWpmrIMSYP/EiFRnAgGj4hZuopaLAfefuL8zk5uXHKuUsGeMjbu27s40ZizLlNY0/NJ8hnHxsffwNQCzm3floxNpOOCL2ZKbdhlbDmh6lqYpENYuPEZO3SqVsj9vz7Xy68vVvHs4dnanel9kL+9sBnn5PklpaKqRfYp9rtUuE9EQsBLH0Gted1ObHh6wYde/NpmL4zm3y65xkhvhCIP+04thORAcoq6/q8rL/Jca8Qe9TuZCY0g7f/flLYsWp9YeVRPzFBoH88PfscxKKlzH7TQtjSEaJJeMrWKTdSALxl894TG8d//622NCpJhmCvLFxOGqVDZu16gFOOmpzj1aupLHXVO1q7/cedg4+vQ5LDSwB7r589N9CcjJDptmgDsaDnFlBSOFm7kBhOpCDpE8Wgo0eqv0pS0ttQ+cXzIykxGP/kyDcrwJ0Wf5g4XF/BK/s+OsPS+27rA82gg0RV1Lsnrvv3Z77X+45fC+O3llwAu96ZakiPSgurEMpnuivjkR0vfzBYhytVo2E4GSAOXxvYGcnNM2p64FXBL40YqeqHLm65NCFLBYp/ZbOqzI5XD5KAZUP6iZIajBhaHLk3zFoJuRxquRLaSkS+jYYiRarrLck/dX+uNdq7c8eQedMeFjbHlypbpoW32Lc/oDTIVUWmJwh7XjzbeiCbvGK1yXvyIuB/If8+ZeyZa+mwhTVbI8O/THL8cffTIBUAAAAASUVORK5CYII='), 'bom': (471, 327, 'iVBORw0KGgoAAAANSUhEUgAAAG8AAAAUCAAAAACmSzy+AAAEs0lEQVRIx71VbUhdZRx/Xs/LvXrVrbnKtppjRVHBqMFYo7lV24rsS0GKGGuy2DK8BhlYpFstKJuNVds+OCkNtKzobUOlgWPLkCE4KCioT4Wr+TLv9XruPc953nqO3mu63gaFz/lwznnOef6//+/3/J/fHybAfx5QX/2/CPwPAy4pnkHDYkn5yTTQS4enEWp5718k1X/C0xoobdaaBzNyU3+r4YL4AvK0+uvoGmafw/tsOGjqU6KJ2jGKvMInH0Uonen6VKyqKRMvj7gniuhUy8ANHdngM0WZ/Kk8DX1AoVZQWAjPEG4zjqM4MMEFwMjyKXczdjDZ0pSHAgylRgQGFg+REZzj5zgrOm/sOD3Q9OGIJXh87PO+uneO6YZl+Wd46pcfbj6ay9fSMBnjDDoZEnAMMZrxMaGBledm+KxWJgkmEzoNpfQChytOmVZKC5UwWBKHWCTk6APXcjnZUD4q/O6764XYcHzfltvQnufK8rseGiqUWXViaQcd+Uhbq5/NA7JyLOi2KlTR8QJVNYYe2RtqHBk9MgRKirc+rJuHRTnzSzsdaY++Fc7tvNfhxJAMMX3bsPZscuGTlZwMPqY9kF6945tpe83m9ycurQcstxu+45+aerf/s30nUgi1l20qWb490hbxdNvJp2f5uSJ+37neVkUJa+pa//GpwQ8AdGT9tnN9rQogZeSZ44cCAvwaDuwdd6mJ4pIgYiO5ZiSCyRNxWL5cIQXnjrQCpGf/NRpujBxowbix/fmSdAfHtsIE41ByHzk0FXEOcxbVSQajEiKEUSHOwJWHzHqGs3qGI/+wExWndx9bNjFZIBQCP7qU65s2fdGOBZZ6rmBi3s+/PTVNCObXIrNxFc1Db4IibvLRUhrNIdYvNly2V+yswtxW0agWROuZaLzhAC7dXI05Desgh4dkTIgHh3+6456eXTia/rV/f5pJ0EjwGOIoW5+BWFV8KF8qVwoA01Ovra2q7lAOksjQCHPXtLSLqPG3e7dHPcoCVynDcPqWLyPJiTeu3+L6JHv+wvSTUtK882cKeeXAQV+cj2+73cLYdpjHSSZXn54d1L2ShJb/VSMILr20de/GzrrvGc1gRIgRDjsnG8cjbgHB1JTGxVEp4vUAna2bTEVoPsDSBtnzB+DYnpS50VjzOhS52NMbXPf4A5efmbTvfF29MMKcV28tnHKzOnzXPYhVbYX8Nu5mWtfuGo823t9/0Mxjuq6N9Q2mhqmsqYYKqrNHE0FtpYB9X89csMXuqqwNGDyIlEShtyhqC2VOKKACc0gUszg1WyC4TXJbqCAKywYJER5AiASUVKlZU+OOFpgwEhAStihmc0QhN7WAMeQQ/4GnASLCoEBL8mgQmKIyfuDblgV8yrCG2uUKZr0NGWMBDlOYFWQg4dqddoSZMiG0xVyiAh04YWrmm7SJJ0xxKQGkPbtcz+1faBTKdl1HMZISbkRBGuVFwPGBBYhhyBMyJD3HzzORAosqSxj+rvKZpbFl1gpbUJH0kBdDs5YsAjQzTajyp9PQjyE8b7yJ0BhU1mbNheebWviabd2LOzhc0GPNT3Dekhe6uM4Z9uKWTBb1AXhlf9JXGP4/tnR4FVO/A16OTf2d3zvYAAAAAElFTkSuQmCC'), 'close': (844, 7, 'iVBORw0KGgoAAAANSUhEUgAAABIAAAATCAAAAAC4+QIuAAABH0lEQVQY0zWQO07DQBRF32/GseMEEURLRZ89sAqKVBSkhZ3QUiJBVsMekFhAfrYnnt8b3HCPdIpTXlwjFED4X8G53NU3i2KjzyqV8dAdvJjW5qQKSJg02KpVMRxdz8iEmjW3VoxY77s9GWMo+airJYgIAL242Ttrv431DhGpdMEO5J6P5QnAWX8GyjzOJDax2TeJTeUZcOPb8/hYnSqqzLCbLbua7wv46ud7XbP//IWMOQhkx0cb6wvUYw5XDklgbPrL1plSzKZ5o3ZoCRZJX0Nz+doN8/CqcQHUjezczKoRUSaCfKQM6Zbj6SPlnfJplQLgQ7iOZTHI2VSiEry3UsyBYQSI3epoImIy0nPk6UTI3OeIgLGQllJ0SpMmdAp/sRaioakw9xEAAAAASUVORK5CYII='), 'version': (228, 47, 'iVBORw0KGgoAAAANSUhEUgAAACoAAAAQCAAAAABFSbJMAAAB/UlEQVQoz0VSv2sUQRR+b96bu73LD0wTIYkoghY2VrFTC8FCtPEfUCGgjRYWgo0IYmVjqZVoBHtRsJQ0wR9dQEGDhYEkgnLn5Ux2d2be881eNMuyM/t+fPPm+z4U+P+gOPtqdLZgDK49mMD+vuBzTnN6r1RdU5XjiggCzl5IBFAxWUgU8B9qZNhpkVgAIXcZVELKsMlamyM1A0mGeHraX6wArH9xnheClExh+ew9IYNzsFS0mHzL35ekT/h9enDDCcZn/mO4fdWl8OXMp+vRGRi4eLJ/ZDNU9SMS3H51XuLhXysR45sLkA6Fd4U7unRtajLm+RwDtlEpUkXQm+s63jrwQXWz6GiU6a+1C7GmXsqobLdSGp56fTlx2nhrJ2Gxgbr+WaVd0nfS0PaDVVablQ24nMHOpN0e6g5sd5hS5kIYJIXkOyjFTsORM2J47eesZB6mx2HMGmYA57pesT08RrtE5iULA2V3ZYpMpdkffSNqbR5x/3oPAwwO0p5ADa+xZbyuXmHp3nqo7uXEca988zHyi/ETNlUec4Sty0hEzhXnfsda7hAulJKS1HcZLu2EMPw263P6+aDEqvVnzDQX1qx7Fs01ypSFaWbb2Pxh6c0uVZFdA7XXoEVgbEw0Mg2OHKV2YzKgwLtTJ1dDNlBK3kqSWtNWB5Rrn80XuPoLlQLvdLCQupoAAAAASUVORK5CYII='), 'description': (291, 47, 'iVBORw0KGgoAAAANSUhEUgAAAFkAAAARCAAAAACTa19yAAAD+ElEQVQ4y31UW4hWVRTea+99zvnP/P/onzXVNI7jDL5EPfVQdJEeeokKpDB8sIdIK0IIBMnJahyLUvRVeuhF6Td8iCCCMghKM0aMYB6CXvJSFlTmoON/OZe911qtfY7aTEiHw7msva7f+tYCcnEWA6ilF1HE4Q2q1wpvXnK2VJNvCMq4+iZDQVKJgAntMreiykFeG6H5H8//uq41kCUjrgSgtIJomaVoscrX7a5zJ6NucrGocHjUfgmpDmojAtAacid/etb3FRBcy6DWVmZQp5ZNPV2XB1WF1Ytv5A7XPrXmifdCInh5oq3F9VcYpMwJS0xSqDQ6PSgYFEXWK+UHAKRDuFyAJAgHCr2Ar7B0CK6OFEKiFn05T2E7+ezQpnnJx4Y0LaGRG8W0KQVgNDAGlGlyel5CK2gILlqAk9uURdwkCQwUIwfz4JqvwxhyhcfSLx8iLTgzI+STppncumC1P7wyTTYZa4gO6ceLsXegdAfTZNVC0Zt440MzdNF+rJP2ovLr3tpgk7fJ8w2X13oLcJUmKXSw4oI+nJWDLVML1Nl2LC/zbq7g25c//QzjguIj08f7zz3Ry6P957NueuSl7wfbHs20P7Cp/Gb/PP23u6iKj+yTAZ2Z3Hlids67U62TvbX7+uj84ppdJ9Kjpc/Hdpf98dcL/rXdycb3uYxxaob82XYnH9/DfnH1TI7CEcwmZpEQnVudmMQmc46IdVUAlfaDVroemxcujYauxPjni8efkY8o0r91747dLW1UsICR+/nSfazHxmrO0lI+BQqj3pHlg1fWf6L6wbP01PvR6bn+CWW7LoWK5Z1zx0A6muV4+erz0Lzt93PADW/oSr45NcM/ncWb8tygiRzN3vmFSqW5germ5KXv7rEa3MqkX/GUdrzw8LrNrIZSMzby7hZVeu2j0rJZ1Tq4kSNhZz2qy2dMuSQnoyPV9VZYrqzXmbXG5A3i0Tv+CH4HMDw1s3UeNed6ZPgMoWskkRrWqCZX/GJiFUGDjWKKSq7A8BHpQG7dM+z5Aj4S6pbxjak12f6c4CljGq/tPaXyjSBjsfXVB/8qCsDGmwd+VENHT0c+E1PYs+t0iZ0fBq1eQLJVrRW2BcomYHBpyibb7p8FknhGWRv//XWsWgfTecedRKkNxdqdnnoTq+bW7PRInaaGB6501+xFIUDxvszv/Xl/ZLrEwe3TBQkn/MW7TMh5xZm1Q0ms7l0kX6KsDNIZWItkFWJSUuIM66KhvEyTYCnVcQTGs5XtFJD1Oh8iZUvRksFkmVES4DGRfjlbJFItB9ZoIQCoflNsSDHGVO8cDmpaeqBEwFJmkGp20nAEfX0Dy4GpnuFYV4BDvUPFHv4Bn5oltP/Ku8UAAAAASUVORK5CYII='), 'until': (638, 182, 'iVBORw0KGgoAAAANSUhEUgAAAGcAAAAQCAAAAAAuDT5cAAAD2UlEQVQ4y61UzWtdRRSfM3Pvfa9J1Fis4FKwtuDCRRa6saEkERHTFl2Iim2q6ELcqaEiNm0DDWKWwZULk4bEEv8AFzYipBHsh2ixCU1LY9ModVNj8t69M3PmHM+8m9e8dCkOzP34nZnz8TsfkFdANRYaUKzuW8Cs45sVgyoPxjObV1TQm1gTEC1NYQuWKNaZYmZSygNEtdC65AqAd1ExaIC8tBEFTVVAArEXQHTIJxKUnjSw6J5gskHrqFq+UlP63xIMxz9Ik00sVMSj7dEqG6NFXcYofCRi2MZrGB/xeokprTQtv59mXQti2/O5nlOthmR7+q7nZEO/+X1/pXp6O68VHoTK4Q2MHr6X6XcLrTGjDwWrYYxmEwOlmW/s6yb31rNriu90Lw4S3zOhFClcfm7hA4wAFy+9XVudH25xgnUYXNrIxz6noPiT4h/87JQNaRi8vl4IJhQK5iMWVTnCjRDyV+cth4JnPyaOiyjuwN5bnh0m+axNDgWk291RwsQUiNDlT922uf1qusD63j+Y/fhZH9a7VgPaqWnH9T2rxG7ibB444ZSojcwXK3t1gEow1Sb1ZbpAOZ16BaSyN5AML3dCKRYEwPhiB2BS3KRQ6WhnsOEaVrhoI23DDcEe6CBj8RYmJHnU9uau6tezDxrSQsSl1jTH4uowfjHmx9Slzv4cPSYUUPyXAgRd7T9q0jPjVx1g72trPD52kaHSP4AweXrJMfa+vs4TYxdAJ5IfbHv8TvF8999kpEhiPFtFJfpAhcyKQYmazfV3jj0TjZcuKFiHod3VzvMnCqOzE3sezn4dTrieDO1uS+dHNyL25M70imCN6kYKzt796Ew95IHOHwqhkR+hXxIgIrLnXi6YrWAr3VdDrZEfG1wur5CzI+8nP90gshiwmDyeeyuItRMn19g6Ueamhmoo3Y4GveF2XNSoJbO20YWkSLoHNEEq+TGZE07Vt0dnntBpDLNIpVatClhV0v9upCcjSIRGHOoznCljtBvpq6ok0aL/eK+R7AT68sgv7EZ33q1HB+desSEQsvvhkWw+esuB5w7mwVJt5MhfHJb3x0LE+YeyCx4dFbl1116cloPsAt7qnfEUoygWXpj0wQcha6XvGxSGlOzvu5TZt4SWrjyWZEL8TGRsrrP9R8eefns0MSqtTjEeMCpR8HQkNb+0q/qTiw4drFYHLnsmT/0Ahy9b9IyHdmRvXhQsuANKD/ws5jAAxdrl5tAEaLZpnF3SxUJXCUE5W1iBaqkUKMUl1pCWw2pz2DaxWEdb01fxvQEH3BDD/eNb/de1zc6WtVaf/xc7/wIcHKAVt4OPyAAAAABJRU5ErkJggg=='), 'alt': (228, 371, 'iVBORw0KGgoAAAANSUhEUgAAABYAAAAQCAAAAAA3htD6AAAAm0lEQVQY011QwQ3CMBCzL2mRkDoEg/BlLVinA/DnwwC8+MIUlSpSk2sVaGNF0TnxOecwQQECwHmfQVgmP1ogRcC4iH0VmEnD7XjxphUMfJ2e59onIhyu3Z3VsQnsqKZWU0rGh1irszSNtUmey99TbVLybGzM+TbKEnR47zKw76cVmKaxRfCOtT0T+fEPM45sVMyiTV7lu9DiP9EXiypNIgHeHskAAAAASUVORK5CYII='), 'usage': (548, 371, 'iVBORw0KGgoAAAANSUhEUgAAAA0AAAAQCAAAAADoyKrlAAAArUlEQVQI1y2PMQ7CYAiFgZ/GONhD6O45HD2HJzCd3LyE7kbP0cTNyd14BAfb2sKTv0oChLwX+GBjAjERAcJCv2Dkqvwfxi4Ey7ZIZxIA82lRpPLqCI0we36ax3IhYXAfBlizujlCdHStv9cXWOdgz+cq7M1JhcLnx433h6o3aOytT2dCmeCiSPftuQS/gozIrE6adMK73pxhwkMQUluYMlrVwLKEYBUUOr7jGfsLIhhgYWVmMuUAAAAASUVORK5CYII='), 'report_version': (204, 139, 'iVBORw0KGgoAAAANSUhEUgAAACwAAAAQCAAAAABIV8ILAAAB9klEQVQoz22SMWgUQRSG583szOyul5gQD847MWAgWFlpIcLZWoidlZ0g2qgpRNDGSsHeQsTCQhBEa0ExoI2g2JpIuIhCgsZc3M3e3e7M7pvnXu44c+rPGxhmPn7+GX6I2LgI+vN/8TGOGIOd+VuDIw6cC0mTCKIgBuj5uYCAA/lGCMMEUGlAQ0tOmBcWI5VbXxgpHx2tXuhFxjD3vDl9pV1S6C+euU3DGPBuutaoTR7YfycT2RP9fvPGNQgU3J95tXrzlq9N1FxagFHmZtxYbrd/3g2YKp6d6mB946Og7PVxL2z03vSC2stLUzSCdSdwuUboefR9X2gDcXgNaWNvQNo7uIrcAlo7gL0yvrbUOfniYld3tlZcBSVrGfj2mQMwaMmcsQqsj+CMsSOEJpGF6qZC2zIgOWWEcw77/4nabY9i8DT8sDJvNfGiMUGGEOY0zs8CIuFcrgDTwh/BVqOovK0r1/XrScKC/MusAliOfJStQ2HmgCsDHi9j9eHCkpDJp+tB6p+/V3QeV04YWV14APxp9ViuGBBHI60praNoUXqwB8A7vd5O06uKnVv7sRWnvy4zcfbrdhQvzYAOGH+4GccQMWJhj3FnKLAhcsr4VAJkJhKPnKdYOhGHKPzUFiGDeNChnUUAf7o3fJPbVSb+b7fGdm73/W+5MuskzfSyUQAAAABJRU5ErkJggg=='), 'report_plant': (595, 82, 'iVBORw0KGgoAAAANSUhEUgAAACsAAAAQCAAAAACqi9lyAAAB5klEQVQoz6VSv2sUQRSe92bfzt4vj0OFnCJEbALGVtJYSAqLFGJlJwSxUExlYUT/ANHSdEpIYResAxaCStIoEixiZVQwcuvt4d3t/didmZ3n7iF6doJfNcx88973vvdBV/wzUPwnF36f+C9uogPz+uL94t6zQsLlmdAHgGDz/OFrI83s9NOFoyuxldJiXXxYen+jKM+J5GzjoEFDluKxet66vSrRyk3a/n5rlYAlGpp9uVJ1RWdP0+cHD6voMOu/WhTBXPyOIH1xieKT0Y5Bg0lqEs+WJ+KUvndlXnHg2065BGQaByz2q84cglMdf1xFVVKg1ZtcIkje+HLTz4zsivBtTJmt7IlaskuELtvTznhTc6b7a+uVsXVDLxsdqUkrCUfQV5pJlpShYNoztf31QqP58Vxk/DnBILx41lWOl320Oj7GqKe4bJfD1uDbmZ0ZMs1oaD3XPl3GZthXHLdOUNYr/BWQBkIyoABIYZDmJe3VNdDPGvMwhuuPsspW/SyKikjau1WkGson/W6ORQGNKIo6vbs+Lof9aBC27wAtffqRA+JMgGHFSd3pXIjf87FYrPRiIE9jwEYwphInO04NEjldMmbiRT2PSE7GYSZJo0u1UcylyX/o/ZntV2SYOReeB2g6OMXjT+4o5oeVOhRRAAAAAElFTkSuQmCC'), 'report_bom': (331, 233, 'iVBORw0KGgoAAAANSUhEUgAAALYAAAASCAAAAADTFnsgAAAF9klEQVRIx7VWaYxUVRa+525vqeqmZwlE4tIRER1GneGHS0SjJqJRwC0y0cAPcYSROE0yE5fwwy0goqZDE3dFEYNKRAV1wqjBcQI/NI4JGjMDqESnlQFH7aW29+5yjvd1oyBU0e12U6lKVZ1z7ve+850F+tlPekQeWTGyGUmjLW/158j+/KdFjZnIOIwCdsZHZfdzwG7CioxYQjiyq4woHo3doWCPhp0CojgAcRM/XPJALRlFPFzyYD35sWxnJrZbLrqzlYkg53yekagAeVfCKkmIowpAG8sKgwUzzn2k+NSG1xosrlM4mkGqDDLHWW48UcOo3IbjM0HBrl7YDQX3GAnOEK2jGId/a0obcM+9tkXsgrGiJKPKZ/MvOubdG1r4RBuXomLPxRKjwi12jmnrFEMTDTGe06ZPFjDmUZC0NvEhK8ARw03KowdV08zw2Kjdd/fkQMIjZyLY4RBl3jOlMFMBmijityjJE3aBk3Lj7/ZmWYYHBqs6/2k3t5Ra7ZyzP15x/JapJdkQiNCfarBCOnSR4TLEwCjWwUxJTyhCbggYWgGcfCa5ZCFN4NJMe+edA+GV2GfHGoFqa4RGR8xBXasCVhPceut4uWPhEcrurY1wKzPhwSOXtoJty4OvXTi++yzHnn5q2uRH+sS8S92qNbOOW06Ds+cyAAFYREPVP3+3unBeGhDAnvs2jxu4bHt39PnL6wb89K5a7JdugnPATlrlZN+f9qgL5ieF0+f3bhk7tmuy/fAvrPvhrem10xk1lfyWMjUW3d35pf4WdlBBSIyJ3m4Fuz3r3TarY8KOk9gVv1o/sFKbf90/75ojnu9/ppytv38BZ5yLQnysmqxmm7ZrI63sXzbjToQN79Rk25mztH3yj6st3HDV4p7Q9HKopavZ69uCwnW27b5uoRprdk+b9Pyfuxbd9Z/bOycTb5b21KZzrpzc11EffScB9sHEEkxfJRXnbTfyqDz17a9qpu2vbaw8863dSIiefPE2XC4MXf70sdNyyy95LKbkyATk+aUiDBSv/aVbzdfPIab1zBeNYrbrDJxy3HDPalKTcOOkiw0b8PuxPcLpS9b0rUOnPjgG2MQ0sxEdtfO06PAw5modRw90Igop5L74jJfy5GjHRWAmblQXv9dWHaeGSw2+00E9wUfXhS4SjxnImPQnB95LrVikxyuL/dre68VwFHlACTRTVvt741diiitfuhphu5Fhwn02QeqdHjv6anvGD7YDBJUUXBJDACJeScyHZyiXZElF3TTj9kT0Lie+L/qQXbjellznRyfaOtXa0shFkkSQO0FTut/csDZq+FA1w2i/6dsM8piHdDM6OEv62dlqjJMzt0MZ8puNEBtOGRs0cZvxct2JvyxjrVLxzjLDnDWMo6pqM3Pzmwp2vXr5fx11Jnzno1+IWCTRp5+I/92ySDNrHUJIR9b4w8O7GBvsPg9taAyMBrhhcLC0ie+4Y0WSOZdKGs5G0bchquw6vQ5JlT9xiW2Spbm9MOUev+LlRnI97Tz1tn5ccKmNNm89bVmfvHq2aPzj1l//nws98dH635eUTFz3py4n6H3ojbI9e85h2ftLa+w3l/dUHxsHYmOPN9fM0vkrS8uGG5q6rJ70Ldmady78Pf27i6Dnt3M/bp+28KChD7ryznQkKdxNCwu18SHYXKBnYFjk2wadagKbMDwkkknrHX97/zqQRUd2b3x6ZQRgGh2YK26DKo3gxqnIe1lLycWB+lKucpQuAqO4sBkmvG6TmGXSeqXRC8NtSiCcl8bGqIlM6PCSuwNgB/l5Dz4m2+4aRVHDEHK0Wah6rTDKmpdxpoUGx0qs3MjCHMshKEJV+i1zxMNwLkMNSYfR6SKdOQyrnRdhCqLI0IRJmeQk8oFqowTMUklUqtpHuhFGZZi40pkqOlkf84sgLqlTqSvsILKpEARPLIksF3tXv0IkNJqdxokwkR5cizSlu/j6wAssmdAt6tF+3gfGoRZt4Vu7phfzQy2G39Qr9H+PJRWF8DofuovCZBdhuMIIPodkhH7wDvg184Um4nMab9EAAAAASUVORK5CYII='), 'plant': (143, 296, 'iVBORw0KGgoAAAANSUhEUgAAACoAAAAQCAAAAABFSbJMAAACMElEQVQoz0WSv2sUURDHZ+btu73dvR+QH41Jyij2dlYpxMJU6URBsBELTboU6n+gYJPKwiAIVsEihSBisLALsRGEkMBdiHeXaM6se3e7+36Ms4I4xQzM+zA/vvPwpMCGLTg2IGamMlNLk7KZJkHpSIEHJIM19TNCwpMiMg4anm3FWkXobGDqTpUNzmoAzilgCtgLqnOtMFNAQmLgWJwBG9NIU6EkhUaevJLywE59uLFBYVUUzfnKxe9FgYo2l+bvFZJhenNtfjXLx544PVg+uO+8RTEXvj2aVhB63oh2DtYeM0O5WXt3uv6knTCBvrx1twlYFYXg8NnzKuZmZ4mj+fPd0DXeL4fZhdFnJ2jNcYkp/mXzRzevVLHRWWgTcrM3Lg+nYw4bc10nE6NXMXelrMCvzx7IJgzjs73SFbr9BbGzP4HRxOxLS2DNhoG5XpjB083WD5GGIsyTCbGb0iYZ1bjOLekvaNVR3MSHH4crjvHqbrtcmCmTjHjOU6vt67ZIl0JP8M8Uudunx8f7i5/ahZ45HObe9S/5YLbXU+fmdI7xP5oHpnCe6hBjonjtRV7fmhKgtfoqa27DouwwONublZMAvez0fg2Pr1OQfO12+ulDFdzp9HuD/sl6GN76dtQd4MADsZjIb7QlncbWkVZKZZq85KE5DFz8O5ZfM0C0lagIPrDOa2alS86bNrSumosUOjCtsQgDho2Xm4KtcRIlZJLCoYtcMRr7SFBvJpZ1LsAfQj8ncVm5kVwAAAAASUVORK5CYII=')})

def mm02_find(frame,sap,key):
    import base64
    left,top=max(0,sap.left),max(0,sap.top)
    right,bottom=min(frame.width,sap.left+sap.width),min(frame.height,sap.top+sap.height)
    if key=="initial":
        top+=55
    if key in ("initial","tabs","data"):
        bottom=min(bottom,top+420)
    if right<=left or bottom<=top:
        return None
    region=np.asarray(frame.crop((left,top,right,bottom)).convert("L"))
    dx,dy,encoded=_MM02_IMAGES[key]
    source=cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)
    for scale in (1,1.25,1.5,1.1,.9,1.75,2):
        template=cv2.resize(source,None,fx=scale,fy=scale)
        h,w=template.shape
        if h>region.shape[0] or w>region.shape[1]:
            continue
        scores=cv2.matchTemplate(region,template,cv2.TM_CCOEFF_NORMED)
        _,score,_,(x,y)=cv2.minMaxLoc(scores)
        if score<.80:
            continue
        scores[max(0,y-8):y+9,max(0,x-12):x+13]=-1
        if scores.max()>score-.06:
            raise RuntimeError("MM02 ambiguous "+key+" controls.")
        return left+x-round(dx*scale),top+y-round(dy*scale),scale
    return None


def mm02_guard(sap,key):
    check_input_window()
    hwnd,title=foreground_title()
    if hwnd!=sap._hWnd:
        expected={"views":"select view","org":"organizational levels","overview":"production version overview","details":"production version details","report":"production version details"}.get(key)
        if not expected or expected not in normalize(title):
            raise RuntimeError("MM02 unexpected window "+title)


def _mm02_weight_ready(sap,data,original,material,frame,patch):
    """Act only on the same verified Basic Data screen and unchanged SAP warning."""
    mm02_guard(sap,"data")
    handle,title=foreground_title()
    if handle!=sap._hWnd or not re.search(r"\bchange\s+material\s+0*"+re.escape(material)+r"(?=\s*\(|$)",title,re.I):
        raise FieldVerificationError("MM02 weight warning belongs to an unverified material.")
    fresh=screenshot()
    if mm02_find(fresh,sap,"mrp4"):
        return False
    current=_status_patch(fresh,sap)
    if patch is None:
        # First acknowledgement can clear the status while Basic Data still has focus.
        left=max(0,sap.left)
        bottom=min(fresh.height,sap.top+sap.height)
        for im in (frame,fresh):
            strip=im.crop((left+18,bottom-37,left+560,bottom-13)).convert("L")
            if np.any(np.asarray(strip)<145):
                return False
        if current:
            return False
    elif (not current or current[0]!=patch[0] or current[1].size!=patch[1].size
            or current[1].tobytes()!=patch[1].tobytes()):
        return False
    if mm02_find(fresh,sap,"data")!=data:
        raise FieldVerificationError("MM02 data window moved before weight confirmation.")
    rect=cs01_rect(data,(140,238,409,25))
    if not np.array_equal(field_signature(original,rect),field_signature(fresh,rect)):
        raise FieldVerificationError("MM02 material changed before weight confirmation.")
    # The tab strip scrolls when MRP 4 is selected. Compare the fixed weight labels instead.
    labels=(38,642,125,54)
    def ink(im):
        return np.asarray(pv_crop(im,data,labels).convert("L"))<140
    base=ink(original)
    def same_labels(im):
        observed=ink(im)
        return (base & observed).sum()>=.80*(base | observed).sum()
    if base.sum()<60 or not same_labels(fresh) or not same_labels(frame):
        raise FieldVerificationError("MM02 Basic Data weight labels changed. No Enter sent.")
    return foreground_title()==(handle,title)


def _mm02_report_warning(sap,frame):
    """Read a foreground Warning or Error from this SAP session after Check."""
    handle,title=foreground_title()
    key=session_key(sap.title)
    if not key or handle==sap._hWnd or normalize(title) not in (normalize(key+" Warning"),normalize(key+" Error")):
        return
    window=gw.getActiveWindow()
    if not window or window._hWnd!=handle:
        return
    x,y,w,h=window.left,window.top,window.width,window.height
    if w<250 or h<95 or min(x,y)<0 or x+w>frame.width or y+h>frame.height:
        return
    # Exclude the title, icon, and action buttons, including New entry.
    area=(x+round(w*.086),y+round(h*.20),x+round(w*.96),y+round(h*.70))
    part=frame.crop(area).convert("L")
    try:
        raw=pytesseract.image_to_string(part.resize((part.width*2,part.height*2)),
                                         lang="eng",config="--psm 6",timeout=3)
    except RuntimeError:
        raw=""
    if foreground_title()!=(handle,title):
        return
    text=" ".join(raw.split())
    if normalize(text) in ("no bill of material exists","no bill of materials exists"):
        raise MaterialPopup(f"No bill of material exists for plant {SETTINGS.plant}, alternative 1, usage Z. "
                            "Check CS01 before retrying MM02. E001 was not saved.")
    kind="error" if normalize(title).endswith("error") else "warning"
    if not text:
        text="SAP dialog text unreadable. See the error screenshot"
    raise MaterialPopup(f"MM02 BOM check {kind}: {text[:220]}. E001 was not saved.")


def mm02_wait(sap,key,*,transition=None):
    end=CONTROL.now()+SETTINGS.screen_timeout
    previous=None
    presses=0
    max_enters=4
    retry_at=0
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        time.sleep(.2)
        frame=screenshot()
        if key=="report":
            _mm02_report_warning(sap,frame)
        anchor=mm02_find(frame,sap,key)
        if transition and not anchor and CONTROL.now()>=retry_at:
            data,original,material=transition
            patch=_status_patch(frame,sap)
            if patch and patch[0]=="red":
                raise RuntimeError("MM02 SAP error switching to MRP 4. No Enter sent.")
            if (patch and patch[0] in ("yellow","blue")) or (presses==1 and patch is None):
                if patch and not _weight_warning(frame,sap,switching=True):
                    raise RuntimeError("MM02 unexpected warning switching to MRP 4. No Enter sent.")
                if presses>=max_enters:
                    raise RuntimeError(f"MM02 weight warning persisted after {presses} Enter presses. Check C and D. No Save sent.")
                if CONTROL.now()>=end:
                    break
                if _mm02_weight_ready(sap,data,original,material,frame,patch):
                    if CONTROL.now()>=end:
                        break
                    presses+=1
                    logger.info("MM02 Basic Data verified, status=%s",patch[0] if patch else "cleared")
                    _flag("MM02","Net weight exceeds gross weight during MRP 4 selection. Weights unchanged.")
                    step(f"MM02 · Weight warning before MRP 4 · Enter {presses}/{max_enters}")
                    press("enter")
                    retry_at=CONTROL.now()+1.4
                    previous=None
                    continue
        if anchor and anchor==previous:
            mm02_guard(sap,key)
            logger.info("MM02 detected %s at %s",key,anchor)
            return frame,anchor
        previous=anchor
    raise SapScreenTimeout("MM02 could not confirm "+key+". Check SAP messages.")


def mm02_recheck(sap,key,anchor):
    mm02_guard(sap,key)
    image=screenshot()
    if mm02_find(image,sap,key)!=anchor:
        raise RuntimeError("MM02 screen moved or changed on "+key)
    return image


def mm02_value(sap,key,anchor,rect,value,name):
    box=cs01_rect(anchor,rect)
    mm02_recheck(sap,key,anchor)
    mm02_guard(sap,key)
    paste_sap_value(value,"MM02 "+name,rect=box)


def mm02_menu_point(before,after,sap,button):
    # Search only newly exposed menu text. Require the exact numbered
    # entry and a neighbouring MRP 3 entry, excluding underlying tabs.
    bx,by,scale=button
    x=max(0,sap.left,bx-round(500*scale))
    y=max(0,sap.top,by-round(480*scale))
    r=min(after.width,sap.left+sap.width,bx+round(480*scale))
    b=min(after.height,sap.top+sap.height,by+round(800*scale))
    old=np.asarray(before.crop((x,y,r,b)).convert("L"))
    new=np.asarray(after.crop((x,y,r,b)).convert("L"))
    delta=cv2.absdiff(old,new)
    changed=(delta>12).astype(np.uint8)
    contours=cv2.findContours(cv2.dilate(changed,np.ones((5,9),np.uint8)),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]
    points=set()
    for contour in contours:
        l,t,w,h=cv2.boundingRect(contour)
        if w<65*scale or h<60*scale or w>650*scale:
            continue
        roi=new[t:t+h,l:l+w]
        for mode in (6,11):
            data=pytesseract.image_to_data(cv2.resize(roi,None,fx=3,fy=3),lang="eng",
                    config=f"--psm {mode}",output_type=Output.DICT)
            groups={}
            for i,word in enumerate(data["text"]):
                if word.strip():
                    group=tuple(data[k][i] for k in ("block_num","par_num","line_num"))
                    groups.setdefault(group,[]).append(i)
            found={3:[],4:[]}
            for ids in groups.values():
                label="".join(data["text"][i] for i in ids).upper().strip(" |.>✓✔")
                if label not in ("MRP3","MRP4"):
                    continue
                a=min(data["left"][i] for i in ids)//3
                d=max(data["left"][i]+data["width"][i] for i in ids)//3
                u=min(data["top"][i] for i in ids)//3
                v=max(data["top"][i]+data["height"][i] for i in ids)//3
                if np.count_nonzero(delta[t+u:t+v,l+a:l+d]>35)<15:
                    continue
                found[int(label[-1])].append((x+l+(a+d)//2,y+t+(u+v)//2))
            if len(found[3])==len(found[4])==1:
                (a,u),(d,v)=found[3][0],found[4][0]
                if abs(a-d)<14*scale and 12*scale<v-u<45*scale:
                    points.add((d,v))
                    break
    if len(points)==1:
        return points.pop()
    return None


def process_mm02(sap,row,*,setup=None):
    material=cell(row,MATERIAL_COLUMN)
    step(f"{material}: opening MM02 for MRP 4")
    ensure_sap_active(sap)
    active=screenshot()
    if mm02_find(active,sap,"overview"):
        note=cell(row,STATUS_COLUMN)
        if note.startswith("Stopped MM02 - MM02 E001 not confirmed in overview.") or note.startswith("Stopped MM02 - MM02 resume"):
            return pv_resume_pending(sap,material,active)
        raise RuntimeError("MM02 overview already open. Resolve the unsaved version before restarting.")
    mm02_guard(sap,"initial")
    hotkey("ctrl","/")
    time.sleep(.15)
    paste_sap_value("/nMM02","transaction",command=True)
    _,base=mm02_wait(sap,"initial")
    rect=(190,211,409,25)
    mm02_value(sap,"initial",base,rect,material,"Material")
    frame=mm02_recheck(sap,"initial",base)
    sample=ca_material_sample(frame,base,rect,material)
    press("enter")
    if not setup:
        _,views=mm02_wait(sap,"views")
        mm02_recheck(sap,"views",views)
    continue_org(sap,"MM02",setup)
    frame,data=mm02_wait(sap,"data")
    box=cs01_rect(data,(140,238,409,25))
    current=ca_material_sample(frame,data,(140,238,409,25),material)
    if sample is None or current is None or not all(
            cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0]>=.97 for a,b in zip(sample,current)):
        if not exact_field(frame,box,material)[0]:
            raise FieldVerificationError("MM02 data screen material mismatch.")
    before,button=mm02_wait(sap,"tabs")
    if mm02_find(before,sap,"data")!=data or not np.array_equal(field_signature(frame,box),field_signature(before,box)):
        raise FieldVerificationError("MM02 material screen changed.")
    step("MM02 opening the tab list")
    click(*button[:2])
    time.sleep(.45)
    for attempt in range(2):
        mm02_guard(sap,"menu")
        menu=screenshot()
        point=mm02_menu_point(before,menu,sap,button)
        if point:
            break
        time.sleep(.35)
    if not point:
        raise RuntimeError("MM02 could not identify MRP 4 in the open tab list. No entry clicked.")
    px,py=point
    area=(px-25,py-7,px+25,py+7)
    mm02_guard(sap,"menu")
    if screenshot().crop(area).tobytes()!=menu.crop(area).tobytes():
        raise RuntimeError("MM02 menu changed before selection.")
    click(px,py)
    return pv_create(sap,material,data,frame)

def pv_crop(frame,anchor,rect):
    x,y,w,h=cs01_rect(anchor,rect)
    if x<0 or y<0 or x+w>frame.width or y+h>frame.height:
        raise RuntimeError("MM02 dialog extends outside the visible screen.")
    return frame.crop((x,y,x+w,y+h))


def pv_match(frame,anchor,key,limit=.88,offset=(0,0)):
    import base64
    x,y,encoded=_MM02_IMAGES[key]
    patch=cv2.imdecode(np.frombuffer(base64.b64decode(encoded),np.uint8),0)
    h,w=patch.shape
    area=pv_crop(frame,anchor,(x+offset[0]-2,y+offset[1]-2,w+4,h+4))
    patch=cv2.resize(patch,None,fx=anchor[2],fy=anchor[2])
    if key in ("version","description","until","report_version","report_plant","report_bom","plant"):
        limit=max(limit,.97)
    return cv2.matchTemplate(np.asarray(area.convert("L")),patch,cv2.TM_CCOEFF_NORMED).max()>=limit


def pv_require(frame,anchor,*keys):
    for key in keys:
        if not pv_match(frame,anchor,key):
            raise FieldVerificationError(f"MM02 cannot verify {key}. No save.")


def pv_green(frame,anchor):
    pixels=np.asarray(pv_crop(frame,anchor,(736,371,38,17)).convert("RGB"),dtype=int)
    r,g,b=pixels.transpose(2,0,1)
    ok=(g>130)&(g-r>60)&(g-b>55)
    bad=(r>155)&(r-b>80)&(r>=g-15)
    return (ok[:,round(22*anchor[2]):].sum()>=20*anchor[2]**2 and bad.sum()<6*anchor[2]**2)


def pv_date(frame,anchor,expected):
    field=pv_crop(frame,anchor,(228,181,103,19)).convert("L")
    for threshold in (155,195):
        ink=cv2.threshold(np.asarray(field),threshold,255,cv2.THRESH_BINARY)[1]
        large=cv2.resize(ink,None,fx=5,fy=5,interpolation=cv2.INTER_CUBIC)
        crop=cv2.copyMakeBorder(large,25,25,25,25,cv2.BORDER_CONSTANT,value=255)
        text=pytesseract.image_to_string(crop,lang="eng",config="--psm 7 -c tessedit_char_whitelist=0123456789.").strip()
        if text==expected:
            return True
    return False


def pv_verify(frame,anchor,today):
    pv_require(frame,anchor,"check","version","description","until","alt","usage")
    for rect in ((383,48,300,15),(240,372,10,15)):
        if (np.asarray(pv_crop(frame,anchor,rect).convert("L"))<115).sum()>3:
            raise RuntimeError("MM02 unexpected trailing field contents.")
    if not pv_date(frame,anchor,today):
        raise RuntimeError(f"MM02 could not verify Valid From {today}.")


def pv_click(sap,key,anchor,x,y):
    mm02_guard(sap,key)
    click(*cs01_rect(anchor,(x,y,1,1))[:2])


def pv_mrp(sap,data,original,material,*,switching=False):
    image,anchor=mm02_wait(sap,"mrp4",transition=(data,original,material) if switching else None)
    if anchor!=data or mm02_find(image,sap,"data")!=data:
        raise RuntimeError("MM02 MRP 4 window changed.")
    if SETTINGS.plant==PLANT:
        pv_require(image,data,"plant")
    elif not exact_field(image,cs01_rect(data,(140,292,49,25)),SETTINGS.plant)[0]:
        raise FieldVerificationError(f"MM02 MRP 4 Plant {SETTINGS.plant} not verified. No save.")
    field=cs01_rect(data,(140,238,409,25))
    if not np.array_equal(field_signature(original,field),field_signature(image,field)):
        if not exact_field(image,field,material)[0]:
            raise FieldVerificationError("MM02 MRP 4 material mismatch.")
    return image


def pv_confirmed(text,material):
    text=" ".join(text.casefold().split())
    if re.search(r"\b(?:not|no|failed|cannot|cancelled|canceled|error|already|unable|will|must|could|never|warning|to be|can be)\b",text):
        return False
    if "material" in text:
        return bool(re.search(r"\bmaterial\s+0*"+re.escape(material.casefold())+r"\s+(?:(?:has been|was|successfully)\s+)*(?:changed|saved)\b",text))
    return bool(re.search(r"\b(?:data|changes) (?:have been |was |successfully )?saved\b",text))


_MM02_IMAGES.update({'continue_button': (289, 524, 'iVBORw0KGgoAAAANSUhEUgAAAEsAAAAUCAAAAADg/Z8UAAAED0lEQVQ4EWXBa2iVdRwH8O/3/3+ec9nGUrq9603QKyEN0Z0z3Zpbnul28njm5sZKyCCxgnVxZ5ezG5IpdCPsjUR0odCwQNRMlMhe1AiKKCIISroQ4eNSd5jnOc/t/+scmdGpz4clCm4S1CPqCeoR/zBGWVwECCFqBPWIeoJ6xDKBGKV5DVAQokZQj6gnqEcsExjA5lWANCRACGoEBIwCQAgAQ0VBlUAAAhCAuIGoEYEINK8IxDLiNV4YhBeLHe30AqX8MIHElabQaNvn4sZdE6bccdtp01hK+FHSCtzmQLtJ4zaXLO2HzWUNBaMUF4AIOsLBI69u0fGvnj0LbWkDHZQtW+JYitkLmW0T8DbffcSCH2djJQJglxsrDWFg+ypmQtuAEJKXAQHM/ODhrO0hqQA/smwJoCVCzA6DyO3aMnJHRYdWJWFVCCvyLVHJcuJ6jIENo3QIDREqOgCSS/qJ706tQHlFxfKS74571u5DgdnQ+dOnyV3j8fZf3FjDuR35Ypje+utZu7DXKm3tmbSiVYNTgXpz1k1+fScAgaKDKrPQOVzQFDCKTj55as3vuYEC1156cWh++Ng6vzU7Y1XS+WJ477WXHv6878N1lZbtY8pL9c/Yx/YdXz/xxUdNupQA6aBKLncOF7QyFONu7B3XiXeK3za2DO1tKLf3jsdX981oL50vhquGZsuxlp5JpPIF5aUGRlR6cDRxsfu5viCKQdFBjdM5PGpRAPm5r5inNT/0VvuqhyaiKz0DT/tdD8xYlXS+GKZ6x3WwcfuopPJj9FIDE791z223Yqk9j6olC6SDKnG6hgsWBDQ/9BxfX4n92V3ob+ktMmrP7K9s2TSt/ZZ8MUpn5kzQ1vXKUjo/piqpnU993xvYKtKPFZKVOEgHgPH5+MVP4nJ95VVebT3U7zZ/2XfynnR/sRxuGhhb7M5MKrU2V4zSmdkoaM9NLWay+7S6b9vYQtvLeR25t7qhJQAdABKo4yOHd3nKKHE35GYTpRPPfHPL2uwBN+jITvttO8a9aEOuaNKZ2TC4Pzcla/onPNO2c0S1ZPe7kggVhQAdAIx47bXXDz4S6fmR02dm32j7o3N42mvted71O7rnohc+PtmgU7miSWfmQq8jNxUdOH/B6v9sz3T4weTRVOX87atX/tUE0AFAEYQ/9kSRVm+3Jt8fZbB7xlrsyRa9oGNrEWb9peZz+QenJL15zvjt26aMv26h4b09+TlePzNaarrrdIOOFEAHACEg/k8ZQwpE4QYBIaIACCEEIKIACAQgQAcA8R8CgAKiSogqCmBICIibaIQEIBCAAB0ABCiooYACGIAQEgAh+BeKEFUERAQKoAgEIEAHAFFDAQhBlQgIEDUUCLGMIiCWiZCoEghA4G9CxeG2voY2oQAAAABJRU5ErkJggg=='), 'detail_button': (372, 524, 'iVBORw0KGgoAAAANSUhEUgAAADsAAAAUCAAAAAAWtBqMAAADOklEQVQ4EY3Bb2jUdRwH8Pf78/vd726pSS2qhxJJEYS7ubTb3W0XI93WdtPdNTQieuYDs5i2ze22cov0oQ8iehCUwSLdUMMRBFaETyyiWRBFPkmo2M2Na6vd39/39/10aS6CIF8vrghujwRajeAfShYcAMRtsLqhjJsUdWRBAAj+F2EJKG5QQCEsgIAAVCqIOgVAMCABRR2h1oGW4+lXQfzFAgrhsqOAH8SWK+HAndke9owJ1LrwVmPPvWS1QcpmcylkWh6e1sRTOfGW79U/IgoQVS45Coh9dP+Iht8b2vpRY80ElJCRSqpr1PV8CALPL3VteVcT3WOCO373nMJmJVnjkiiAcnvf5GrE/WVXdLrqCsS4phbvH3arnlIco1bKYU10T9VcP9gUwFghfF4nAINY71CwEdUzr3yww5t+WcPfRHZfK4ZCnw8sohyZv9+2piaR7JrU+R7oQ2fvUkJ85gWAIpYeBaxzpevNfe8fPZ0Yu/Sx35bJFTGfqsnrpy43NvfnSsnMsV93TaTdk8/eB0B85gWAIpYeBay93n7wQEd62P6WOJlq7895axvKXvVqz9wDqYGhUiI79nXPXJPju6gTn3kBoIilR4HALrW90LNnan9QiR7d296fE9XThxnouW1P9uWKyczIT733fBIyd5YsKD7zAkBtPD0KWH7b+daWjJYbpHhosL0/51QfL8w88n3P2Why94lSIjseenskQOp8zRLiMy8AaOKdxxxb5anjlzV1PNtga7rSuefwxi+7L8Qr3/XONO3MTBST2QlZC1efvzTXbCHic5EAXBMdyLmmkk9npko7n3lxUyVUke37RoIrfeefqH7Rd2HbYwPjpUR2OMSgttTxWtaCjs9FAmhYi/UN3r3yw97Wd0LBh4Ozydrs1qYTn37m/Jw4cMRNXLsQbXl6vBzPHprzet3Zgz82WkAM8wLAMS0Fo+LNNvuOa84MBfrgRa8WW4p8dTUbuINvzEZ3ZMb81uyR1Y5lyrm2ooI0zBP/piAsBAEF66yAxsEtogAtF0isUwAEVFFHYp0VQIlbiDrlguAmJQBVkLhBCUCJ/0LUKRdIrFMqiDol/qbEOiUABUHU6Z9V93JmZy6BnAAAAABJRU5ErkJggg==')})

def pv_table_cells(image,anchor):
    """Read the version column without the grid lines or cell focus border."""
    cells={}
    for i in range(13):
        cell=pv_crop(image,anchor,(5,97+26*i,45,23)).convert("L")
        gray=np.array(cell)
        if np.median(gray)<115:
            gray=255-gray
        # Normalise highlighted rows and white cells independently.
        contrast=np.clip(float(np.percentile(gray,85))-gray,0,255).astype(np.uint8)
        mask=(contrast>65).astype(np.uint8)
        mask[mask.mean(axis=1)>.78,:]=0
        mask[:,mask.mean(axis=0)>.77]=0
        mask[:2,:]=0
        mask[-2:,:]=0
        if mask.sum()<18*anchor[2]**2:
            continue
        cells[i]=mask
    return cells


def pv_table_code(mask):
    # Read a complete code. Never translate a lookalike digit or letter.
    x,y,w,h=cv2.boundingRect(mask)
    crop=(1-mask[y:y+h,x:x+w])*255
    crop=cv2.resize(crop,None,fx=5,fy=5,interpolation=cv2.INTER_CUBIC)
    crop=cv2.copyMakeBorder(crop,24,24,24,24,cv2.BORDER_CONSTANT,value=255)
    readings=[]
    for mode in (7,8):
        text=pytesseract.image_to_string(crop,lang="eng",
            config=f"--psm {mode} -c tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789").strip()
        readings.append(text)
        if text=="E001":
            return text
    return next((v for v in readings if len(v)==4),readings[0])


def pv_table_row(image,anchor,i):
    return pv_crop(image,anchor,(52,98+26*i,614,20)).convert("L").tobytes()


def pv_wait_for_entry(sap,prior_count,today,reopened=False):
    image,overview=mm02_wait(sap,"overview")
    end=CONTROL.now()+min(SETTINGS.screen_timeout,8)
    previous=None
    reason="Waiting for the new row"
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        time.sleep(.25)
        image=mm02_recheck(sap,"overview",overview)
        pv_require(image,overview,"new")
        cells=pv_table_cells(image,overview)
        if len(cells)!=prior_count+1:
            reason=f"Expected {prior_count+1} visible versions, found {len(cells)}"
            previous=None
            continue
        stamp=tuple((i,pv_table_row(image,overview,i)) for i in cells)
        if previous!=stamp:
            previous=stamp
            continue
        matches=[]
        for i,mask in cells.items():
            if pv_match(image,overview,"version",.97,(-221,52+26*i)):
                code="E001"
            else:
                code=pv_table_code(mask)
            logger.info("MM02 overview row %d version read as %r",i+1,code)
            if code=="E001":
                matches.append(i)
        if len(matches)==1:
            row=matches[0]
            break
        if len(matches)>1:
            raise RuntimeError("MM02 multiple E001 rows. No save.")
        if prior_count==0:
            # Only one new entry and the ID is unclear. Reopen it read-only
            # for verification using the already tested Details field reader.
            row=next(iter(cells))
            if reopened:
                # Only one entry was present, and its underlying Details dialog
                # was just opened and validated against the report and green light.
                break
            step("MM02 checking the only new entry again in Details")
            fresh=mm02_recheck(sap,"overview",overview)
            if pv_table_row(fresh,overview,row)!=pv_table_row(image,overview,row):
                previous=None
                continue
            pv_require(fresh,overview,"detail_button")
            pv_click(sap,"overview",overview,118,108+26*row)
            time.sleep(.2)
            fresh=mm02_recheck(sap,"overview",overview)
            pv_require(fresh,overview,"detail_button")
            pv_click(sap,"overview",overview,402,534)
            detail,origin=mm02_wait(sap,"details")
            pv_verify(detail,origin,today)
            if not pv_green(detail,origin):
                raise RuntimeError("MM02 reopened E001 is not green. No save.")
            mm02_recheck(sap,"details",origin)
            press("enter")
            image,overview=mm02_wait(sap,"overview")
            if list(pv_table_cells(image,overview))!=[row]:
                raise RuntimeError("MM02 overview changed after checking E001. No save.")
            break
        reason="E001 not identified uniquely"
    else:
        raise RuntimeError("MM02 overview: "+reason+". No save.")
    fresh=mm02_recheck(sap,"overview",overview)
    pv_require(fresh,overview,"new","continue_button")
    if row not in pv_table_cells(fresh,overview) or pv_table_row(image,overview,row)!=pv_table_row(fresh,overview,row):
        raise RuntimeError("MM02 overview row changed. No save.")
    step("MM02 E001 verified. Pressing Enter to return to MRP 4")
    press("enter")
    # The underlying MRP 4 button may be visible behind the modal.
    # Do not act on it until the overview has actually closed.
    end=CONTROL.now()+SETTINGS.screen_timeout
    start=CONTROL.now()
    clicked=False
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        time.sleep(.25)
        fresh=screenshot()
        if not pv_match(fresh,overview,"overview"):
            return
        if not clicked and CONTROL.now()-start>=2:
            mm02_guard(sap,"overview")
            pv_require(fresh,overview,"continue_button","new")
            if row not in pv_table_cells(fresh,overview) or pv_table_row(fresh,overview,row)!=pv_table_row(image,overview,row):
                raise RuntimeError("MM02 overview changed after Enter. No save.")
            step("MM02 overview still open. Clicking Continue once")
            pv_click(sap,"overview",overview,326,534)
            clicked=True
    raise FieldVerificationError("MM02 overview still open. No save.")


def pv_create(sap,material,data,original):
    today=datetime.now().strftime("%d.%m.%Y")
    step(f"MM02 {material}: waiting for MRP 4, plant {SETTINGS.plant}")
    pv_mrp(sap,data,original,material,switching=True)
    step("MM02 MRP 4 verified. Opening Production Versions")
    pv_click(sap,"mrp4",data,157,439)
    image,overview=mm02_wait(sap,"overview")
    pv_require(image,overview,"new")
    # Never edit an existing entry. Check the visible version column.
    for i in range(13):
        if pv_match(image,overview,"version",.95,(-221,52+26*i)):
            raise RuntimeError("MM02 E001 already exists. Review in SAP. No save.")
        area=pv_crop(image,overview,(7,99+26*i,41,17))
        if (np.asarray(area.convert("L"))<125).sum()>6:
            read=pytesseract.image_to_string(area.resize((205,85)),config="--psm 7").strip()
            if not re.fullmatch(r"[A-Za-z0-9]{4}",read) or read.upper()=="E001":
                raise RuntimeError("MM02 existing or unreadable production version. Review before adding E001.")
    image=mm02_recheck(sap,"overview",overview)
    pv_require(image,overview,"new")
    prior_count=len(pv_table_cells(image,overview))
    if prior_count>=13:
        raise RuntimeError("MM02 overview full. Review before adding a version.")
    pv_click(sap,"overview",overview,590,534)
    image,details=mm02_wait(sap,"details")
    pv_require(image,details,"check")
    if pv_green(image,details):
        raise RuntimeError("MM02 unexpected check result on new details.")
    fields=[((225,43,49,25),"E001","Production Version"),
            ((285,43,409,25),"Lackieren LB","Description"),
            ((225,178,109,25),today,"Valid From"),
            ((635,178,109,25),"31.12.9999","Valid To"),
            ((225,367,29,25),"1","Alternative BOM"),
            ((545,367,19,25),"Z","BOM Usage")]
    for rect,value,label in fields:
        image=mm02_recheck(sap,"details",details)
        pv_require(image,details,"check")
        mm02_guard(sap,"details")
        paste_sap_value(value,"MM02 "+label,rect=cs01_rect(details,rect))
    mm02_recheck(sap,"details",details)
    return pv_check_and_save(sap,material,data,original,details,today,prior_count)


def pv_compare_report(original,data,material,target):
    source=np.asarray(pv_crop(original,data,(144,242,10*len(material),16)).convert("L"))
    if source.shape!=target.shape or any(
            cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0]<.93
            for a,b in zip(np.array_split(source,len(material),axis=1),
                           np.array_split(target,len(material),axis=1))):
        raise FieldVerificationError("MM02 BOM report material differs from MRP 4.")


def pv_resume_pending(sap,material,active):
    data=mm02_find(active,sap,"data")
    if not data:
        raise FieldVerificationError("MM02 resume could not identify material screen.")
    title=pv_crop(active,data,(96,95,940,37)).convert("L")
    for scale in (1,2,3):
        line=pytesseract.image_to_string(title.resize((940*scale,37*scale)),lang="eng",config="--psm 7")
        match=re.search(r"change\s+material\s+([^\s(]+)",line,re.I)
        if match and match.group(1).upper()==material.upper():
            break
    else:
        raise FieldVerificationError("MM02 resume cannot verify the material in the SAP title.")
    image,overview=mm02_wait(sap,"overview")
    cells=pv_table_cells(image,overview)
    if len(cells)!=1:
        raise RuntimeError("MM02 resume needs a single pending version. Review in SAP.")
    row=next(iter(cells))
    step(f"{material}: resuming the pending MM02 overview. Rechecking E001.")
    pv_require(image,overview,"detail_button")
    pv_click(sap,"overview",overview,118,108+26*row)
    time.sleep(.25)
    pv_require(mm02_recheck(sap,"overview",overview),overview,"detail_button")
    pv_click(sap,"overview",overview,402,534)
    image,details=mm02_wait(sap,"details")
    today=datetime.now().strftime("%d.%m.%Y")
    pv_verify(image,details,today)
    if not pv_green(image,details):
        raise RuntimeError("MM02 pending version has no green BOM check. No save.")
    return pv_check_and_save(sap,material,data,None,details,today,0)


def pv_check_and_save(sap,material,data,original,details,today,prior_count):
    step("MM02 E001 details entered. Checking BOM.")
    pv_click(sap,"details",details,759,55)
    report,anchor=mm02_wait(sap,"report")
    pv_require(report,anchor,"report_version","report_bom","bom","close")
    if SETTINGS.plant==PLANT:
        pv_require(report,anchor,"report_plant")
    elif not exact_field(report,cs01_rect(anchor,(593,78,49,24)),SETTINGS.plant)[0]:
        raise FieldVerificationError(f"MM02 BOM report Plant {SETTINGS.plant} not verified. No save.")
    # Confirm each report character from the already verified MRP 4 material.
    width=10*len(material)

    target=np.asarray(pv_crop(report,anchor,(106,82,width,16)).convert("L"))
    if original is not None:
        pv_compare_report(original,data,material,target)
    if (np.asarray(pv_crop(report,anchor,(106+width,82,10,16)).convert("L"))<135).sum()>4:
        raise FieldVerificationError("MM02 unexpected material suffix on BOM report.")
    # The result must contain only the positive message on the expected line.
    for area in [(428,323,45,24),(584,323,211,24)]:
        if (np.asarray(pv_crop(report,anchor,area).convert("L"))<110).sum()>5:
            raise RuntimeError("MM02 unexpected text in BOM check result.")
    step("MM02 BOM exists. Closing check report.")
    fresh=mm02_recheck(sap,"report",anchor)
    pv_require(fresh,anchor,"close","bom")
    pv_click(sap,"report",anchor,853,17)
    image,details=mm02_wait(sap,"details")
    if not pv_green(image,details):
        raise RuntimeError("MM02 BOM check status is not green. No save.")
    image=mm02_recheck(sap,"details",details)
    if not pv_green(image,details):
        raise RuntimeError("MM02 green check changed.")
    press("enter")
    pv_wait_for_entry(sap,prior_count,today,reopened=original is None)
    if original is None:
        original,origin=mm02_wait(sap,"mrp4")
        if origin!=data:
            raise RuntimeError("MM02 window moved while resuming. No save.")
        pv_compare_report(original,data,material,target)
    image=pv_mrp(sap,data,original,material)
    old=cs01_read_bar(image,sap)
    if pv_confirmed(old,material) or _save_wording("MM02",old):
        raise RuntimeError("MM02 prior save confirmation still visible.")
    image=mm02_recheck(sap,"mrp4",data)
    if mm02_find(image,sap,"overview") or mm02_find(image,sap,"details"):
        raise RuntimeError("MM02 production version dialog still open. No save.")
    point=cs01_save_button(image,data)
    before_sap_save()
    fresh=mm02_recheck(sap,"mrp4",data)
    if cs01_save_button(fresh,data)!=point:
        raise RuntimeError("MM02 toolbar changed before Save.")
    step(f"MM02 {material}: saving E001 once")
    click(*point)
    end=CONTROL.now()+SETTINGS.screen_timeout
    prior=" ".join(old.lower().split())
    while CONTROL.now()<end:
        time.sleep(.35)
        mm02_guard(sap,"initial")
        image=screenshot()
        bar=cs01_read_bar(image,sap)
        logger.info("MM02 SAP status %r",bar[:240])
        if prior==" ".join(bar.lower().split()):
            continue
        if re.search(r"\b(?:not saved|not changed|error|failed|cannot|no changes)\b",bar,re.I):
            raise RuntimeError("MM02 save rejected: "+bar[:180])
        if sap_green_status(image,sap) and pv_confirmed(bar,material):
            _confirmed_message(bar)
            return "ok"
        if sap_green_status(image,sap):
            recovered=_retry_save_read("MM02",sap,material,bar,image)
            if recovered:
                return recovered
    raise SaveUnconfirmed("MM02 save unconfirmed. Verify E001 in SAP before retrying.")


def setup_candidate(rows,settings):
    """Choose a setup row independently of the normal T-code switches."""
    start=max(FIRST_DATA_ROW,settings.first_row)
    end=settings.last_row
    if end and end<start:
        raise ValueError("End row must be at least the start row.")
    for number,row in enumerate(rows,1):
        if end and number>end:
            break
        if number<start or not cell(row,0) or material_completed(row) or cell(row,11).startswith("Material already maintained for this"):
            continue
        if settings.skip_done and cell(row,STATUS_COLUMN):
            continue
        if all(completed_flags(row)):
            continue
        if any(c in raw for raw in (row[0],row[7] if len(row)>7 else "") for c in "\r\n\t"):
            raise ValueError(f"Row {number} · Remove tabs or line breaks from A and H.")
        if not cell(row,REFERENCE_COLUMN):
            raise ValueError(f"Row {number} · {cell(row,0)} needs a Copy From material in column H.")
        if not completed_flags(row)[0]:
            validate_row_weights(number,row)
        return number,row
    raise ValueError("No unfinished material available for SAP setup in the selected rows. Check the row range and Skip rows with a comment in L.")


def _batch_plan(rows, settings):
    """Collect per-row validation failures without invalidating unrelated rows."""
    from dataclasses import replace
    first=max(FIRST_DATA_ROW,settings.first_row)
    last=min(len(rows),settings.last_row or len(rows))
    if settings.last_row and settings.last_row<first:
        raise ValueError("End row must be at least the start row.")
    plan=[]
    for number in range(first,last+1):
        if settings.selected_rows is not None and number not in settings.selected_rows:
            continue
        row=rows[number-1]
        if not cell(row,0) or material_completed(row) or (settings.skip_done and cell(row,11)):
            continue
        try:
            if not pending_materials(rows,replace(settings,first_row=number,last_row=number)):
                continue
            if plan and settings.run_mm01 and waiting_for_yes(review_notes(cell(row,11)).get("MM01")):
                raise RuntimeError("Resume the pending MM01 save separately.")
        except (ValueError,RuntimeError) as exc:
            plan.append((number,row,str(exc)))
        else:
            plan.append((number,row,None))
    return plan


def _row_error(rows,bom,number,name,reason,stopped=False,*,elapsed=None):
    """Never infer completion or destroy an unresolved save marker on failure."""
    row=rows[number-1]
    previous=cell(row,11)
    parts=[x for x in previous.split(" | ") if x.startswith("Review save ") or waiting_for_yes(x)]
    pending="Review save "+name+" - "
    prior=next((x for x in parts if x.startswith(pending)),None)
    prefix="Stopped " if stopped or not SETTINGS.continue_on_error else "Error "
    text=" ".join(str(reason).split()).replace(" | "," / ")[:420]
    if name=="CSV" and parts and "Verify" in text:
        message=parts.pop(0)
    elif prior and prior.endswith("awaiting SAP confirmation"):
        parts.remove(prior)
        message=pending+text
    else:
        message=prefix+name+" - "+text
    if name=="MM02" and text.startswith(("MM02 E001 not confirmed in overview","MM02 resume")):
        message="Stopped MM02 - "+text
    updated=row.copy()
    updated.extend([""]*max(0,12-len(updated)))
    updated[11]=" | ".join(dict.fromkeys([message]+parts))
    if name in STEP_NAMES and not stopped:
        i=STEP_NAMES.index(name)
        flags=completed_flags(row)
        # Preserve inferred legacy completions before replacing the old L comment.
        updated.extend([""]*max(0,17-len(updated)))
        for k,done in enumerate(flags):
            if done and not cell(row,12+k):
                updated[12+k]="Done"
        sap_text=ACTIVE_STATUS.text if ACTIVE_STATUS and ACTIVE_STATUS.kind in ("red","yellow") else ""
        if not flags[i] and (not cell(row,12+i) or cell(row,12+i).startswith(name+" ")):
            detail=sap_text or text
            updated[12+i]=detail if detail.startswith(name+" ") else name+" "+detail
        if sap_text and not message.startswith("Stopped MM02 - MM02 "):
            outstanding=[x for x in [message]+parts if x.startswith("Review save ") or waiting_for_yes(x)]
            updated[11]=" | ".join(dict.fromkeys([sap_text]+outstanding))
    if name=="MM01" and text==MAINTAINED_STATUS and not parts:
        updated[STATUS_COLUMN]=MAINTAINED_STATUS
        updated[12]="MM01 "+MAINTAINED_STATUS
    elif material_completed(updated):
        updated[STATUS_COLUMN]="Error "+name+" - "+text
    _apply_condition(row,updated,extra=_audit_note(name,text))
    _set_duration(updated,elapsed)
    pending_rows=rows.copy()
    pending_rows[number-1]=updated
    save_csv_rows(pending_rows,bom)
    row[:]=updated
    EVENTS.emit("row",row=number,status=row[11],condition=cell(row,17),duration=cell(row,TIME_COLUMN),marks=[cell(row,n) for n in range(12,17)])
    logger.error("CSV row %d: %s",number,row[11])


def _next_material_ready(sap,failed_step):
    """Dismiss only a recognized, non-saving dialog belonging to this session."""
    step("Checking SAP before the next material")
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    seen=set()
    title=""
    while CONTROL.now()<deadline:
        CONTROL.checkpoint()
        if not sap_in_front(sap):
            raise RuntimeError("SAP focus lost. Batch stopped before the next material.")
        handle,title=foreground_title()
        name=normalize(title)
        if handle==sap._hWnd:
            if any(x in name for x in ("last data screen reached","confirm exit","save changes")):
                break
            return
        if session_key(title)!=session_key(sap.title):
            break
        if not any(name.endswith(t) for t in (
            "select view(s", "select views", "organizational levels","select type",
            "production version details","production version overview",
            "select object to be copied","/200 error","/200 information","/200 warning")):
            break
        if foreground_title()!=(handle,title):
            continue
        current=(handle,title)
        if current not in seen:
            seen.add(current)
            logger.info("Leaving %s dialog after %s error",title,failed_step)
            _cancel_setup_popup(sap,current)
        time.sleep(.35)
    raise RuntimeError(f"Resolve SAP dialog '{title}' before continuing. No automatic confirmation sent.")


def run(settings=None, *, prepared=False, setup=None, defaults=None):
    global SAP_WINDOW, SETTINGS, CSV_SIGNATURE, SAVE_CHECKPOINT, ACTIVE_STATUS
    if settings is not None:
        SETTINGS=settings
    if not prepared:
        CONTROL.reset()
    SAP_WINDOW=None
    successful_seconds = 0.0
    summary=dict(processed=0,failed=0,visited=0,total=0,error_200=0,mm01=0,mmsc=0,
                 cs01=0,ca01=0,mm02=0,stopped=False)
    EVENTS.emit("state",state="running")
    logger.info("VW_FillFast · Material timing v48 · %s",Path(__file__).resolve())
    handlers=(process_material,process_storage_locations,process_cs01,process_ca01,process_mm02)
    try:
        CONTROL.checkpoint()
        if not setup and not any(getattr(SETTINGS,"run_"+code.lower()) for code in STEP_NAMES):
            raise RuntimeError("Select at least one transaction.")
        validate_sap_settings(SETTINGS)
        SETTINGS.plant=SETTINGS.plant.strip().upper()
        SETTINGS.ca01_status=SETTINGS.ca01_status.strip().upper()
        csv_path=Path(SETTINGS.csv_file)
        CSV_SIGNATURE=_csv_retry(csv_path,"read file information",lambda:csv_signature(csv_path))
        rows,has_bom=_csv_retry(csv_path,"read",load_csv_rows)
        _csv_retry(csv_path,"check file",lambda:_csv_unchanged(csv_path))
        if SETTINGS.selected_rows is not None:
            for n,expected in SETTINGS.selected_rows.items():
                if not FIRST_DATA_ROW<=n<=len(rows) or cell(rows[n-1],0)!=expected:
                    raise ValueError(f"Material changed at row {n}. Reload Materials and select again.")
        _condition_header(rows,has_bom)
        summary["corrected"]=_repair_conditions(rows,has_bom)
        normalize_csv_weights(rows,has_bom)
        items=_batch_plan(rows,SETTINGS)
        if setup:
            if not getattr(setup,"inline_org",False):
                raise ValueError("Install the matching defult.py for command positioning v25.")
            number,candidate=setup_candidate(rows,SETTINGS)
            if number!=setup.number:
                if 1<=setup.number<=len(rows) and material_completed(rows[setup.number-1]):
                    setup.use_pending(number,candidate)
                else:
                    raise ValueError("The pending setup row changed. Reload the CSV.")
            logger.info("SAP setup uses row %d, material %s. Normal step switches apply only to later rows.",
                        number,cell(candidate,0))
            first=setup.plan(rows,SETTINGS)
            later=[item for item in items if item[0]>setup.number]
            if any(cell(r,0).upper()==setup.inputs.create for _,r,_ in later):
                raise ValueError("Duplicate setup material in the selected range. Remove the duplicate before starting.")
            items=first+later
        summary["total"]=len(items)
        EVENTS.emit("progress",done=0,total=len(items),success=0,failed=0)
        if not items:
            step("No pending materials in this range")
            return summary
        _csv_retry(csv_path,"check write access",lambda:_csv_probe(csv_path))
        CONTROL.checkpoint()
        logger.info("CSV ready: %s.",csv_path.name)
        configure_tesseract()
        sap=find_sap_window()
        SAP_WINDOW=sap
        if sys.platform == "win32":
            _worker.reminders = _ReminderGuard(sap)
        maximize_sap(sap)
        bring_to_front(sap)
        CONTROL.checkpoint()
        need_reset=None
        uncertain=set()
        setup_pending=bool(setup)
        retry_setup=None
        for index,(number,row,invalid) in enumerate(items,1):
            CONTROL.checkpoint()
            first_setup=setup if setup_pending and (index==1 or number==retry_setup) else None
            material=cell(row,0)
            if material.upper() in uncertain:
                invalid="Earlier failure for the same material in this batch. Review before retrying."
            if not invalid and need_reset:
                _next_material_ready(sap,need_reset)
                need_reset=None
            logger.info("Row %d material %s, L-Q=%s",number,material,row[11:17])
            name="CSV"
            writing=False
            failed=False
            complete=False
            started = CONTROL.now()
            elapsed = 0.0
            _worker.ocr_cache = None
            try:
                EVENTS.emit("current",row=number,material=material,transaction=name,index=index,total=len(items))
                if invalid:
                    raise RuntimeError(invalid)
                if first_setup and number==retry_setup:
                    retry_setup=None
                elif setup_pending and index>1:
                    if all(getattr(SETTINGS,"run_"+c.lower()) for c in STEP_NAMES):
                        setup.use_pending(number,row)
                        from dataclasses import replace
                        setup.plan(rows,replace(SETTINGS,first_row=number))
                        first_setup=setup
                    elif setup and not {"MM01","MM02"}.issubset(setup.verified):
                        raise FieldVerificationError("Setup incomplete. Select all five T-codes to retry setup on a later row.")
                if first_setup:
                    plan=tuple(not flag for flag in completed_flags(row))
                    logger.info("First material %s · MM01 → MMSC → CS01 → CA01 → MM02",material)
                else:
                    plan=planned_steps(row)
                    logger.info("Row %d · %s · pending sequence %s · on error %s",number,material,
                                " -> ".join(code for code,on in zip(STEP_NAMES,plan) if on),
                                "continue after material errors, stop on uncertain field input" if SETTINGS.continue_on_error else "stop")
                result=None
                bom_review=False
                for i,enabled in enumerate(plan):
                    if not enabled:
                        continue
                    name=STEP_NAMES[i]
                    _worker.ocr_cache = None
                    _worker.field_read = None
                    EVENTS.emit("current",row=number,material=material,transaction=name,index=index,total=len(items))
                    EVENTS.emit("row",row=number,status="Running "+name)
                    step(f"{name} · {material}")
                    def status_update(text):
                        nonlocal writing
                        repaint=(name=="CS01" and ACTIVE_STATUS.kind=="yellow"
                                 and "Review save CS01 - awaiting SAP confirmation" in cell(row,11)
                                 and re.fullmatch(r"(?:Creati)?ng BOM for material .+",text,re.I))
                        if ACTIVE_STATUS.kind in ("yellow","red") and not repaint:
                            _flag(name,ACTIVE_STATUS.kind+" SAP message: "+text)
                        writing=True
                        write_progress(rows,has_bom,number,text)
                        writing=False
                    ACTIVE_STATUS=TransactionStatus(sap,status_update)
                    def checkpoint():
                        nonlocal writing
                        CONTROL.checkpoint()
                        ACTIVE_STATUS.text=ACTIVE_STATUS.kind=""
                        writing=True
                        write_progress(rows,has_bom,number,"Review save "+name+" - awaiting SAP confirmation")
                        writing=False
                    SAVE_CHECKPOINT=checkpoint
                    CONTROL.checkpoint()
                    _csv_retry(csv_path,"check file",lambda:_csv_unchanged(csv_path))
                    if i!=0 and "last data screen reached" in normalize(foreground_title()[1]):
                        raise RuntimeError("MM01 save dialog is still open. Resolve it in SAP before continuing.")
                    if i==3 and review_notes(cell(row,11)).get("CA01")==CA01_PENDING:
                        result=_recover_prior_routing(number,row)
                    elif i==2 and review_notes(cell(row,11)).get("CS01")==CS_WARNING:
                        result=_review_cs_warning(sap,number,row)
                    elif i==2 and review_notes(cell(row,11)).get("CS01")==CS_TIMEOUT:
                        result=recover_cs01(sap,number,material)
                    elif i==1 and mmsc_timed_out(review_notes(cell(row,11)).get("MMSC")):
                        result=recover_mmsc(number,row)
                    elif i==0 and waiting_for_yes(review_notes(cell(row,11)).get("MM01")):
                        result=resume_mm01_save(cell(row,0))
                    elif defaults is not None and i in (0,4) and name not in defaults.verified:
                        result=handlers[i](sap,row,setup=defaults)
                    elif first_setup and i in (0,4):
                        result=handlers[i](sap,row,setup=first_setup)
                    else:
                        result=handlers[i](sap,row)
                    if ACTIVE_STATUS.kind=="red":
                        raise RuntimeError("SAP error: "+ACTIVE_STATUS.text)
                    if i==2 and result=="review":
                        if "CS01" not in review_notes(cell(row,11)):
                            raise FieldVerificationError("CS01 review without a Save checkpoint.")
                        bom_review=True
                        writing=True
                        _row_error(rows,has_bom,number,name,"Initial screen returned. Verify BOM before marking complete.",elapsed=None if invalid else CONTROL.now()-started)
                        writing=False
                        step(f"Row {number} · CS01 unconfirmed. Skipping remaining steps.")
                        ACTIVE_STATUS=None
                        SAVE_CHECKPOINT=None
                        need_reset=name
                        uncertain.add(material.upper())
                        break
                    if result!="ok":
                        summary["error_200"]+=int(result=="error")
                        raise RuntimeError(f"SAP returned {result!r}. Check SAP and the log.")
                    if name not in review_notes(cell(row,11)):
                        raise RuntimeError("No save checkpoint recorded.")
                    writing=True
                    status=ACTIVE_STATUS.success(i,material)
                    elapsed = CONTROL.now() - started
                    write_progress(rows,has_bom,number,status,i,elapsed=elapsed if not any(plan[i+1:]) else None)
                    ACTIVE_STATUS=None
                    writing=False
                    summary[name.lower()]+=1
                    SAVE_CHECKPOINT=None
                if first_setup and not bom_review:
                    name="Setup"
                    for code in ("MM01","MM02"):
                        if code not in first_setup.verified:
                            first_setup.configure(sap,code,already_saved=True)
                    first_setup.finish(row)
                    setup_pending=False
                if bom_review:
                    # _row_error has already persisted the outstanding save and audit history.
                    summary["review"]=summary.get("review",0)+1
                    summary["failed"]+=1
                    EVENTS.emit("failure",row=number,material=material,transaction="CS01",
                                message="BOM save unconfirmed. Verify in SAP before retrying.",path="")
                    step(f"Row {number} · Check BOM for {material}. No repeat save.")
                else:
                    complete=True
            except AlreadyMaintained as exc:
                summary["failed"]+=1
                summary["duplicates"]=summary.get("duplicates",0)+1
                summary["error_200"]+=1
                shot=save_error_screenshot(number,"MM01")
                ACTIVE_STATUS=None
                SAVE_CHECKPOINT=None
                # Preserve any unrelated save checkpoints. This path is pre-save.
                if name!="MM01" or review_notes(cell(row,11)):
                    raise FieldVerificationError("Unresolved save on this row. Check SAP before resuming.") from exc
                _row_error(rows,has_bom,number,"MM01",MAINTAINED_STATUS,elapsed=None if invalid else CONTROL.now()-started)
                EVENTS.emit("failure",row=number,material=material,transaction="MM01",
                            message=MAINTAINED_STATUS,path=str(shot or ""))
                step(f"Row {number} · {MAINTAINED_STATUS} · skipping remaining steps")
                _leave_maintained(sap,exc.dialog)
                if first_setup:
                    from dataclasses import replace
                    candidate=_next_setup_row(rows,number,SETTINGS)
                    if candidate:
                        n,next_row=candidate
                        setup.use_pending(n,next_row)
                        next_plan=setup.plan(rows,replace(SETTINGS,first_row=n,last_row=n))
                        if len(next_plan)!=1 or next_plan[0][2]:
                            raise ValueError(f"Check CSV row {n} before continuing setup.")
                        retry_setup=n
                        items[index:]=next_plan+[it for it in items[index:] if it[0]>n]
                        summary["total"]=len(items)
                        step(f"Continuing MM01 setup on row {n} · {cell(next_row,0)}")
                    else:
                        del items[index:]
                        summary["total"]=index
                        step("No further new materials in the setup range.")
            except AutomationStopped:
                if not writing:
                    _row_error(rows,has_bom,number,name,"Stopped by user",True,elapsed=None if invalid else CONTROL.now()-started)
                raise
            except Exception as exc:
                failed=True
                summary["failed"]+=1
                logger.exception("Row %s · %s · %s failed",number,material,name)
                shot=None if invalid else save_error_screenshot(number,name)
                if ACTIVE_STATUS is not None and not writing and not isinstance(exc,OSError):
                    try:
                        ACTIVE_STATUS.observe(_capture_screen())
                    except Exception:
                        if writing:
                            raise
                        logger.debug("Final SAP message unavailable",exc_info=True)
                if shot and hasattr(exc,"__dict__"):
                    exc.screenshot_saved=True
                    exc.screenshot_path=str(shot)
                if hasattr(exc,"__dict__"):
                    exc.row_context=(number,material,name)
                EVENTS.emit("failure",row=number,material=material,transaction=name,
                            message=str(exc),path=str(shot or ""))
                if writing or isinstance(exc,OSError):
                    raise
                detail=str(exc)
                hwnd,title=foreground_title()
                popup=(not invalid and hwnd!=sap._hWnd and bool(session_key(title)) and session_key(title)==session_key(sap.title))
                if popup and title not in detail:
                    detail=f"{title} - {detail}"
                _row_error(rows,has_bom,number,name,detail,elapsed=None if invalid else CONTROL.now()-started)
                if isinstance(exc,FieldVerificationError) and not popup:
                    logger.error("Row %d held for verification. No next material will be started.",number)
                    raise
                if isinstance(exc,CS01Unverified):
                    if (first_setup or hwnd!=sap._hWnd or not sap_in_front(sap)
                            or not any(cs01_anchor(_capture_screen(),sap,page) for page in ("overview","initial"))):
                        raise
                    logger.warning("Row %d held at CS01. Completed steps preserved.",number)
                skip_popup=popup or isinstance(exc,MaterialPopup)
                if ((first_setup and name=="Setup") or (not SETTINGS.continue_on_error and not skip_popup)
                        or not isinstance(exc,(ValueError,RuntimeError,TimeoutError)) or type(exc).__name__=="FailSafeException"):
                    raise
                if not invalid and shot is None:
                    raise RuntimeError("Error screenshot could not be saved. Check the logs folder.") from exc
                if not invalid:
                    need_reset=name
                    uncertain.add(material.upper())
                step(f"Row {number} failed at {name}. Remaining steps skipped.")
            finally:
                ACTIVE_STATUS=None
                SAVE_CHECKPOINT=None
                summary["visited"]=index
                if complete:
                    summary["processed"]+=1
                    successful_seconds += elapsed
                    logger.info("Row %d time taken %s",number,duration_text(elapsed))
                average = successful_seconds / summary["processed"] if summary["processed"] else None
                EVENTS.emit("progress",done=index,total=len(items),success=summary["processed"],
                            failed=summary["failed"],average_seconds=average)
            CONTROL.checkpoint()
            if complete and SETTINGS.stop_after_success:
                break
    except AutomationStopped:
        summary["stopped"]=True
        logger.warning("Stopped by user. SAP left open.")
    except Exception:
        summary["stopped"]=True
        raise
    finally:
        _worker.reminders = None
        _worker.ocr_cache = None
        _worker.field_read = None
        EVENTS.emit("state",state="idle")
        logger.info("Summary: %s",summary)
        CSV_SIGNATURE=None
        ACTIVE_STATUS=None
        SAVE_CHECKPOINT=None
    return summary


def save_error_screenshot(number=None,name=""):
    label=f"row{number}_{name}_" if number else ""
    try:
        shot = LOG_DIR / f"error_{label}{datetime.now():%Y%m%d_%H%M%S_%f}.png"
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        image=pyautogui.screenshot()
        image.save(shot)
        EVENTS.emit("screen",image=image)
        logger.info(f"Screen saved to {shot} for diagnosis.")
        return shot
    except Exception:
        return None


def sap_window_status():
    """First open SAP session entry (or None) without raising; for monitoring."""
    try:
        entries = list_sap_windows()
    except Exception:
        return None
    return entries[0] if entries else None


def tesseract_status():
    """Tesseract version string, or None when it is not available."""
    try:
        configure_tesseract()
        return str(pytesseract.get_tesseract_version())
    except Exception:
        return None


if __name__ == "__main__":
    # Opening either filename should never start a batch automatically.
    sys.modules["main"] = sys.modules[__name__]
    from vw_fillfast import ControlPanel
    ControlPanel().mainloop()

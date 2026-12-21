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


def foreground_title():
    hwnd = user32.GetForegroundWindow()
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return hwnd, buffer.value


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


STEP_NAMES = ("MM01","MMSC","CS01","CA01","MM02")
STEP_MARKS = ("MM01 done","MMSC done","CS01 done","CA01 done","MM02 done")
STEP_COMMENTS = (MM01_DONE_STATUS,MMSC_DONE_STATUS,CS01_DONE_STATUS,CA01_DONE_STATUS,MM02_DONE_STATUS)
SAVE_CHECKPOINT = None
CSV_SIGNATURE = None


def csv_signature(path):
    st = path.stat()
    return st.st_size,st.st_mtime_ns,st.st_ino


def save_csv_rows(rows, has_bom):
    """Replace only a complete CSV and reject concurrent external changes."""
    import tempfile
    global CSV_SIGNATURE
    path = Path(SETTINGS.csv_file)
    tmp=None
    try:
        with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8-sig" if has_bom else "utf-8",
                newline="",dir=path.parent,delete=False) as stream:
            tmp=stream.name
            csv.writer(stream).writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        if CSV_SIGNATURE is not None and csv_signature(path)!=CSV_SIGNATURE:
            raise RuntimeError("CSV changed outside this run. Review SAP and the file before resuming.")
        os.replace(tmp,path)
        tmp=None
        CSV_SIGNATURE=csv_signature(path)
    except PermissionError as exc:
        raise RuntimeError("CSV cannot be updated. Close Excel and check SAP before retrying.") from exc
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def cell(row, column):
    return row[column].strip() if len(row)>column else ""


def completed_flags(row):
    marks=[cell(row,i) for i in (12,13,14,15,16)]
    if marks[4].casefold()!=STEP_MARKS[4].casefold():
        marks[4]=''
    for i,value in enumerate(marks):
        if value and value.casefold()!=STEP_MARKS[i].casefold():
            raise ValueError(f"Column {'MNOP'[i]} already contains unrelated data. Nothing overwritten.")
    if any(marks):
        return [bool(v) for v in marks]
    # Preserve the old sequential workflow when opening a legacy file.
    old = cell(row,11).casefold()
    count = {MM01_DONE_STATUS.casefold():1,"mm01 done":1,MMSC_DONE_STATUS.casefold():2,
             "mmsc done":2,CS01_DONE_STATUS.casefold():3,"cs01 done":3}.get(old,0)
    return [i<count for i in range(5)]


def planned_steps(row,settings=None):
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
        if plan[4] and cell(row,16):
            raise ValueError(f"Row {number} column Q already has unrelated data. No changes made.")
        if plan[3]:
            ref=settings.ca01_reference.strip().upper()
            if not re.fullmatch(r"[A-Z0-9_./-]+",ref) or ref==cell(row,0).upper():
                raise ValueError(f"Check CA01 reference for row {number}. It must differ from Material.")
        if plan[0] and not cell(row,REFERENCE_COLUMN):
            raise RuntimeError(f"CSV row {number} needs Copy From Material in H for MM01.")
        items.append((number,row))

    return items


def write_progress(rows,has_bom,number,comment,completed=None):
    row=rows[number-1]
    updated=row.copy()
    flags=completed_flags(row)
    if completed is not None:
        flags[completed]=True
    updated.extend([""]*max(0,(17 if flags[4] else 16)-len(updated)))
    updated[11]=progress_comment(cell(row,11),comment,flags)
    for i,flag in enumerate(flags):
        if flag:
            updated[12+i]=STEP_MARKS[i]
    pending=rows.copy()
    pending[number-1]=updated
    save_csv_rows(pending,has_bom)
    row[:]=updated
    logger.info("CSV row %d L-Q: %s",number,row[11:17])
    EVENTS.emit("row",row=number,status=row[11],marks=[cell(row,j) for j in range(12,17)])


def before_sap_save():
    check_input_window()
    EVENTS.emit("step",text="Saving and waiting for SAP confirmation")
    if SAVE_CHECKPOINT is None:
        raise RuntimeError("No active CSV row. Save cancelled.")
    SAVE_CHECKPOINT()


def screenshot():
    """Fast full-screen grab (no OCR) with pause/stop checkpoint and preview event."""
    CONTROL.checkpoint()
    if SAP_WINDOW is not None:
        ensure_sap_active(SAP_WINDOW)
    image = pyautogui.screenshot()
    EVENTS.emit("screen", image=image)
    if SETTINGS.save_screens:
        SETTINGS.screens_dir.mkdir(parents=True, exist_ok=True)
        image.save(SETTINGS.screens_dir / f"{datetime.now():%Y%m%d_%H%M%S_%f}.png")
    return image


def capture_ocr():
    image = screenshot()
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
    return best_text, best_score


def verify_threshold(kind):
    return 0.85 if kind == "text" else 0.9


def verify_rect(rect, value, kind):
    """Re-grab the screen (no full OCR) and check the box content."""
    image = screenshot()
    text, score = read_field_best(image, rect, kind, value)
    return text, score >= verify_threshold(kind)


def clear_field():
    """Empty the focused SAP field without relying on text selection."""
    press("end")
    press("backspace", presses=45, interval=0.01)
    time.sleep(0.1)


def read_selected_value():
    """Copy from the focused SAP field with an empty clipboard, never the paste source."""
    press("end")
    hotkey("shift", "home")
    pyperclip.copy("")
    if pyperclip.paste():
        raise RuntimeError("Clipboard could not be cleared for SAP verification.")
    hotkey("ctrl", "c")
    until = CONTROL.now() + .45
    while CONTROL.now() < until:
        CONTROL.checkpoint()
        copied = pyperclip.paste()
        if copied:
            return copied.strip()
        time.sleep(.035)
    return ""


def exact_field(frame, rect, value):
    text, _ = read_field_best(frame, rect, "identifier", value)
    if text.strip().upper() == value.upper():
        return True, text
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
        if alt.upper()==value.upper():
            return True,alt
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


def paste_sap_value(value, name, *, command=False, readback=False):
    """Replace the current field in one paste, without exposing partial prefixes."""
    if not value or any(c in value for c in "\r\n\t"):
        raise ValueError(f"{name}: expected one nonempty field value.")
    EVENTS.emit("step",text="Pasting "+name)
    def guard():
        CONTROL.checkpoint()
        if SAP_WINDOW is not None and not sap_in_front(SAP_WINDOW):
            raise RuntimeError(f"SAP lost focus while entering {name}.")
    guard()
    previous = pyperclip.paste()
    try:
        pyperclip.copy(value)
        guard()
        press("end")
        hotkey("shift", "home")
        guard()
        if pyperclip.paste() != value:
            raise RuntimeError(f"Clipboard changed before pasting {name}.")
        hotkey("ctrl", "v")
        time.sleep(.12)
        guard()
        if command:
            logger.info("Pasted transaction %s; pressing Enter.", value)
            press("enter")
        else:
            copied = read_selected_value() if readback else ""
            guard()
            if copied and copied.upper()!=value.upper():
                raise RuntimeError(f"{name}: SAP copied {copied!r}, expected {value!r}. No retry.")
            # Leave the field promptly so suggestions cannot cover the next field.
            press("tab")
            logger.debug("%s pasted; moved focus with Tab before OCR.", name)
        time.sleep(.23 if readback else .35)
        if readback and not command:
            return copied
    finally:
        pyperclip.copy(previous)


def set_text_field(labels, value, copy_from=False, kind="identifier", rect=None, name=None, paste=False):
    """Type a value into the box beside a label and verify it by OCR.

    kind: 'identifier' (codes/numbers), 'text' (free text such as the
    description) or 'short' (1-3 characters such as a unit, where OCR is
    unreliable so a mismatch is only reported, not fatal).
    rect: box already located on a previous screen OCR (saves a full pass)."""
    if rect is None:
        image, _, lines = capture_ocr()
        label, rect = locate_field(image, lines, labels, copy_from=copy_from)
        name = name or label["text"]
    name = name or labels[0]
    ocr_kind = "identifier" if kind == "short" else kind

    if paste:
        click_rect(rect,x_offset=min(20,rect[2]//2))
        copied=paste_sap_value(value,name,readback=True)
        frame=screenshot()
        stamp=field_signature(frame,rect)
        if not copied:
            ok,seen=exact_field(frame,rect,value)
            if not ok:
                raise RuntimeError(f"{name}: no clipboard readback. Expected {value!r}, OCR {seen!r}. Check SAP.")
        if stamp.sum()<4:
            raise RuntimeError(f"{name}: field appears blank after paste.")
        logger.info("%s verified by %s: %s",name,"SAP copy" if copied else "exact OCR",value)
        return stamp

    ocr_value = ""
    for attempt in range(1, 4):
        click_rect(rect, x_offset=min(20, rect[2] // 2))
        clear_field()
        type_text(value, interval=0.03)
        time.sleep(0.25)

        ocr_value, ok = verify_rect(rect, value, ocr_kind)
        if name in ("Material", "Copy from Material") and ocr_value.strip().upper() != value.upper():
            # A second OCR pass on the current field can resolve the leading 5/9 misread.
            ok, ocr_value = exact_field(screenshot(), rect, value)
        if ok:
            logger.info(f"{name}: entered {value} (verified by OCR as {ocr_value!r}).")
            return
        if kind == "short":
            logger.info(f"{name}: entered {value} (OCR read {ocr_value!r}; short value, not re-typed).")
            return
        logger.warning(f"{name}: attempt {attempt} not verified (OCR {ocr_value!r}); retrying.")

    raise RuntimeError(
        f"Verification failed for {name!r}: expected {value!r}, OCR read {ocr_value!r}."
    )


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
        raise RuntimeError(f"{name}: expected {target!r} but the field shows {actual!r}.")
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
    raise TimeoutError(f"MM01 fields were not ready; no fields were entered. Last check: {last_error}")


def wait_for_state(expected, description):
    """Wait until SAP shows one of the expected states; return (state, image, lines)."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    while CONTROL.now() < deadline:
        image, _, lines = capture_ocr()
        state = detect_state(lines)
        if state in expected:
            return state, image, lines
        time.sleep(0.3)
    raise TimeoutError(f"SAP did not show {description} within {SETTINGS.screen_timeout}s; stopping.")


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


def press_enter_until(expected, description, max_presses=4, focus_rect=None):
    """Press Enter; if SAP stays on the initial screen (e.g. a status-bar
    warning such as 'Material type ... copied from master record'), press
    Enter again until one of the expected states appears. If a press has no
    visible effect at all, click SAP's green check button instead."""
    if focus_rect:
        # Make sure the keyboard focus is inside the SAP form before Enter.
        click_rect(focus_rect, x_offset=min(20, focus_rect[2] // 2))
        press("end")
    previous_status = None
    for attempt in range(1, max_presses + 1):
        use_button = attempt > 1 and previous_status == ""
        if use_button:
            image = screenshot()
            button = find_enter_button(image)
            if button:
                logger.info("Enter key had no effect; clicking the green check button instead.")
                click(*button)
            else:
                press("enter")
        else:
            press("enter")
        deadline = CONTROL.now() + 6
        while CONTROL.now() < deadline:
            image, _, lines = capture_ocr()
            state = detect_state(lines)
            if state in expected:
                return state, image, lines
            time.sleep(0.2)
        if not find_line_containing(lines, SCREEN_TITLE):
            raise RuntimeError(f"Unexpected SAP screen while waiting for {description}.")
        status = status_bar_text(image, lines)
        previous_status = "" if similarity(status, "SAP") >= 0.6 or not status else status
        _, fg = foreground_title()
        logger.info(f"Still on the initial screen (status: {status!r}, foreground {fg!r}); trying again.")
    raise TimeoutError(f"SAP did not show {description} after {max_presses} Enter presses; stopping.")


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
    """Open MM01 and return the located initial-screen field boxes."""
    ensure_sap_active(sap)
    dismiss_popups()
    hotkey("ctrl", "/")
    time.sleep(0.2)
    paste_sap_value("/nMM01","transaction",command=True)
    time.sleep(0.6)
    # Keep the current stop-on-dialog behavior for unfinished work.
    dismiss_popups()
    return wait_for_initial_screen(sap)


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
    raise TimeoutError(f"Basic data 1 fields were not ready. Last check: {last_error}")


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
        set_text_field(["Gross Weight"], gross, rect=rects["gross"], name="Gross Weight")
    if net:
        set_text_field(["Net Weight"], net, rect=rects["net"], name="Net Weight")
    if unit:
        set_text_field(["Unit of Weight"], unit, kind="short", rect=rects["unit"], name="Unit of Weight")

    step("Basic data 1 filled, pressing Enter")
    press("enter")
    time.sleep(1.0)
    image, _, lines = capture_ocr()
    if detect_state(lines) == "error":
        logger.warning(f"SAP error after Basic data 1: {error_message(lines)}")
        return "basic data error"
    status = status_bar_text(image, lines)
    if status:
        logger.info(f"SAP status bar: {status}")
    return "ok"


def wait_for_classification_fields():
    """Wait for the Classification screen and return the two 'Grupperiung
    Level' value cells plus the OCR lines of that screen."""
    deadline = CONTROL.now() + SETTINGS.screen_timeout
    last_error = "Classification fields are not visible yet."
    while CONTROL.now() < deadline:
        image, _, lines = capture_ocr()
        try:
            if detect_state(lines) == "error":
                raise RuntimeError(f"SAP error: {error_message(lines)}")
            level3 = find_label_pattern(lines, LEVEL3_PATTERN, "Grupperiung Level 3")
            level4 = find_label_pattern(lines, LEVEL4_PATTERN, "Grupperiung Level 4")
            cells = {"level3": find_table_cell(image, level3), "level4": find_table_cell(image, level4)}
            missing = [name for name, rect in cells.items() if rect is None]
            if missing:
                raise RuntimeError(f"Value cell not found for {', '.join(missing)}.")
            return cells, lines
        except RuntimeError as error:
            last_error = str(error)
        time.sleep(0.3)
    raise TimeoutError(f"Classification fields were not ready. Last check: {last_error}")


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
    titles = [
        line for line in lines
        if normalize(line["text"]).startswith("classification") and line["left"] < 300 and line["top"] < 250
    ]
    if not titles:
        raise RuntimeError("'Classification' screen title not found; cannot locate the next icon.")
    title = min(titles, key=lambda line: line["top"])
    icons = find_toolbar_icons(screenshot(), title)
    if len(icons) < 2:
        raise RuntimeError(f"Expected two toolbar icons under 'Classification', found {len(icons)}.")
    logger.debug("classification toolbar icons: %s", icons)
    click(*icons[1])


def fill_classification(row):
    """Basic data 2 -> Enter -> Classification: fill 'Grupperiung Level 3'
    from column J and 'Grupperiung Level 4' from column I, then click the
    next-screen icon. Returns 'error' or 'ok'."""
    level3 = cell(row, LEVEL3_COLUMN)
    level4 = cell(row, LEVEL4_COLUMN)
    logger.info(f"Classification: Level 3={level3!r} (J)  Level 4={level4!r} (I)")

    step("Basic data 2 shown, pressing Enter for Classification")
    press("enter")
    time.sleep(0.8)
    cells, lines = wait_for_classification_fields()
    if level3:
        set_text_field(["Grupperiung Level 3"], level3, rect=cells["level3"], name="Grupperiung Level 3")
    if level4:
        set_text_field(["Grupperiung Level 4"], level4, rect=cells["level4"], name="Grupperiung Level 4")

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
    raise TimeoutError(f"MRP 1 fields were not ready. Last check: {last_error}")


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


def mm01_confirmation(image,lines,material):
    if detect_state(lines) is not None or not find_line_containing(lines,SCREEN_TITLE):
        return False
    bar=status_bar_text(image,lines)
    if not save_confirmed(bar,"MM01",material):
        bar=cs01_read_bar(image,SAP_WINDOW)
    if save_confirmed(bar,"MM01",material):
        logger.info("MM01 confirmed for %s: %s",material,bar)
        return True
    logger.debug("Awaiting MM01 confirmation: %r",bar)
    return False


def confirm_mm01_dialog(material, image, lines):
    sap=SAP_WINDOW
    if detect_state(lines) in ("error","confirm exit") or not sap_in_front(sap):
        raise RuntimeError("Unexpected SAP message. Save not sent.")
    if not mm01_material_visible(image,sap,material):
        raise RuntimeError(f"Unable to confirm the active MM01 material {material}. No save sent.")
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
    step(f"{material}: MM01 clicking Yes at {point}")
    click(*point)
    deadline=CONTROL.now()+SETTINGS.screen_timeout
    while CONTROL.now()<deadline:
        time.sleep(.25)
        frame,_,details=capture_ocr()
        if detect_state(details)=="error":
            raise RuntimeError("MM01 save rejected: "+error_message(details))
        if mm01_confirmation(frame,details,material):
            return "ok"
    raise TimeoutError("Yes clicked once. MM01 creation not confirmed. Check SAP before retrying.")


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
    raise TimeoutError("MM01 save question not detected.")


def ensure_plant(image, lines):
    """On the Organizational Levels popup make sure both plant boxes (Plant and
    the Copy From box on the same row) show the configured plant; type it where
    the box is empty or shows something else."""
    plant = (SETTINGS.plant or "").strip()
    if not plant:
        raise RuntimeError("Plant is required.")
    try:
        label, plant_rect = locate_field(image, lines, ["Plant"], anywhere=True)
    except RuntimeError as error:
        raise RuntimeError(f"Organizational Levels: Plant box not found ({error}).") from None

    # The Copy From box sits on the Plant row, under the "Copy From" header.
    copy_rect = None
    header = find_line_containing(lines, "copy from")
    candidates = [line for line in lines if normalize(line["text"]) == "copy from" and line["top"] < label["top"]]
    header = min(candidates, key=lambda line: label["top"] - line["top"]) if candidates else header
    anchors = []
    if header and header["top"] < label["top"]:
        anchors.append({"left": header["left"] - 24, "width": 0, "top": label["top"], "height": label["height"]})
    anchors.append({"left": plant_rect[0] + plant_rect[2] + 60, "width": 0, "top": label["top"], "height": label["height"]})
    for anchor in anchors:
        rect = find_field_rect_by_border(image, anchor)
        if rect and rect[0] > plant_rect[0] + plant_rect[2]:
            copy_rect = rect
            break
    if copy_rect is None:
        raise RuntimeError("Organizational Levels: 'Copy From' plant box not found.")

    for name, rect in (("Plant", plant_rect), ("Copy From plant", copy_rect)):
        current, score = read_field_best(image, rect, "identifier", plant)
        if score >= verify_threshold("identifier"):
            logger.info(f"{name}: already {plant}.")
            continue
        logger.info(f"{name}: shows {current!r}; entering {plant}.")
        set_text_field([name], plant, rect=rect, name=name)


def mm01_paste(rect,value,name):
    click_rect(rect,x_offset=20)
    paste_sap_value(value,name)
    frame=screenshot()
    stamp=field_signature(frame,rect)
    if stamp.sum()<4:
        raise RuntimeError(f"{name} is blank after paste.")
    # Tight crop first to avoid full-width OCR and repeated typing of underscores.
    gray=cv2.cvtColor(field_crop(frame,rect),cv2.COLOR_RGB2GRAY)
    bw=cv2.threshold(gray,150,255,cv2.THRESH_BINARY)[1]
    ink=cv2.findNonZero(255-bw)
    if ink is None:
        raise RuntimeError(f"Cannot read {name}.")
    x,y,w,h=cv2.boundingRect(ink)
    crop=cv2.resize(bw[y:y+h,x:x+w],None,fx=6,fy=6,interpolation=cv2.INTER_NEAREST)
    crop=cv2.copyMakeBorder(crop,24,24,24,24,cv2.BORDER_CONSTANT,value=255)
    chars="0123456789" if value.isdigit() else "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./"
    actual=pytesseract.image_to_string(crop,lang="eng",config=f"--psm 7 -c tessedit_char_whitelist={chars}").strip()
    if actual.upper()!=value.upper():
        ok,seen=exact_field(frame,rect,value)
        if not ok:
            raise RuntimeError(f"{name}: expected {value!r}, read {seen!r}. No Enter sent.")
    logger.info("MM01 %s verified after one paste: %s",name,value)
    return stamp


def process_material(sap, row):
    """Run one MM01 attempt. Returns 'error', 'basic data error' or 'ok'."""
    material = cell(row, MATERIAL_COLUMN)
    reference = cell(row, REFERENCE_COLUMN)
    step(f"{material}: opening MM01")
    rects = open_mm01(sap)

    step(f"{material}: entering initial screen fields")
    stamp=mm01_paste(rects["material"],material,"Material")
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
    if not verify_unchanged(screenshot(),rects["material"],material,stamp):
        raise RuntimeError("MM01 material changed before Enter.")
    step(f"{material}: fields verified, Enter for Select View(s)")
    state, image, lines = press_enter_until(
        ("select views", "error"), "the Select View(s) popup"
    )
    if state == "error":
        logger.warning(f"SAP error: {error_message(lines)}")
        return "error"

    step(f"{material}: Select View(s) shown, Enter for Organizational Levels")
    time.sleep(0.3)
    press("enter")
    state, image, lines = wait_for_state(("organizational levels", "error"), "the Organizational Levels popup")
    if state == "error":
        logger.warning(f"SAP error: {error_message(lines)}")
        return "error"

    step(f"{material}: Organizational Levels shown, checking Plant")
    ensure_plant(image, lines)
    step(f"{material}: Organizational Levels, Enter")
    press("enter")
    state, image, lines = wait_for_state(("data screen", "error"), "the Basic data screen or an error")
    if state == "error":
        logger.warning(f"SAP error: {error_message(lines)}")
        return "error"
    step(f"{material}: Basic data 1 screen reached, filling data")
    result = fill_basic_data(row)
    if result != "ok":
        return result
    step(f"{material}: Classification")
    result = fill_classification(row)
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
    raise TimeoutError(f"/n{tcode} did not show a screen containing {title_fragment!r}.")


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
    raise TimeoutError(f"{reason}. Check Page Down, existing values and SAP theme.")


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
    if len(rows) != len(chunk) or pyperclip.paste().splitlines() != chunk:
        raise RuntimeError("MMSC paste source or row count changed.")
    # Blank cells were checked immediately before paste. A caret alone is not text.
    for j, (x, y, w, h) in enumerate(rows, 1):
        cell_image = image.crop((x-1, y, x+w+5, y+h)).convert("RGB")
        pixels = np.asarray(cell_image.convert("L"))[2:-2, 2:-4]
        ink = pixels < 155
        if ink.any(axis=0).sum() < 8 or ink.any(axis=1).sum() < 5:
            raise RuntimeError(f"MMSC Stor row {j} appears empty or incomplete. Check SAP.")
    logger.info("MMSC confirmed paste source and %d populated Stor rows.", len(chunk))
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
    raise TimeoutError("MMSC could not confirm blank rows after Page Down. No further paste or save.")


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
    first=set_text_field(["Material"],material,rect=material_rect,name="MMSC Material",paste=True)
    second=set_text_field(["Plant"],plant,rect=plant_rect,name="MMSC Plant",paste=True)
    def inputs_match(frame):
        return (verify_unchanged(frame,material_rect,material,first) and
                verify_unchanged(frame,plant_rect,plant,second))

    mmsc_guard(sap)
    if not inputs_match(screenshot()):
        raise RuntimeError("MMSC Material or Plant changed or is covered. Check SAP suggestions.")
    mmsc_guard(sap)
    press("enter")
    started = CONTROL.now()
    retried = False
    while CONTROL.now() - started < SETTINGS.screen_timeout:
        image, _, lines = mmsc_screen()
        state = detect_state(lines)
        if state == "error":
            logger.warning(f"MMSC error: {error_message(lines)}")
            return "error"
        if not state and find_line_containing(lines, MMSC_LIST_TITLE):
            break
        # Retry only on the unchanged initial form, never on a list or a warning.
        if (not retried and CONTROL.now() - started >= 4 and not state
                and find_line_containing(lines, MMSC_INITIAL_TITLE)
                and normalize(status_bar_text(image, lines)) in ("", "sap")):
            retried = True
            mmsc_guard(sap)
            fresh = screenshot()
            button = find_enter_button(fresh)
            if button and inputs_match(fresh):
                logger.info("MMSC initial form still visible. Clicking green Enter once.")
                mmsc_guard(sap)
                click(*button)
        time.sleep(0.3)
    else:
        raise TimeoutError("MMSC list did not appear. Check suggestions and the SAP status bar.")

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
    old_success=mmsc_status_result(old_status,material)=="success"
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
        if outcome=="error":
            raise RuntimeError("MMSC reported a problem after Save: "+text[:200])
        if outcome=="success" and kind and not old_success:
            mmsc_guard(sap)
            logger.info("MMSC save confirmed for %s: %s",material,text[:200])
            return "ok"
        time.sleep(.25)
    raise TimeoutError("MMSC save unconfirmed. Verify SAP before retrying.")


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
        return mmsc_status_result(text,material)=="success"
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
            raise RuntimeError(f"Review save MMSC: verify {material} in SAP. If saved, enter MMSC done in N{number}. No repeat sent.")
    return "ok"


def cs01_guard(sap):
    CONTROL.checkpoint()
    handle, title = foreground_title()
    if handle != sap._hWnd:
        raise RuntimeError("CS01 lost focus or a dialog opened. Review SAP.")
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
        raise TimeoutError("CS01 initial fields not found.")
    mat, plant, usage = fields.values()
    if not (mat[1] < plant[1] < usage[1] and abs(plant[0]-usage[0]) <= 5
            and 12 <= usage[2] <= 45 and usage[2] < plant[2]):
        raise RuntimeError("Unexpected CS01 field layout.")
    # Tab after the material paste normally selects Plant. A selected value
    # may appear inverted, and a caret can look like an extra digit.
    cs01_guard(sap)
    set_text_field(["Material"], material, rect=mat, name="CS01 Material", paste=True)
    targets = {"Plant": SETTINGS.plant, "BOM Usage": "Z"}

    def read_defaults():
        cs01_guard(sap)
        # Tab past Plant and BOM Usage instead of clicking back into Material.
        press("tab",presses=2,interval=.09)
        time.sleep(.15)
        cs01_guard(sap)
        frame = screenshot()
        values = {}
        for label, expected in targets.items():
            rect = fields[label]
            actual, _ = read_field_best(frame, rect, "identifier", expected)
            actual = actual.strip().upper()
            if actual != expected:
                # Only accept an exact match. In particular numeric 2 is not usage Z.
                gray = cv2.cvtColor(field_crop(frame, rect), cv2.COLOR_RGB2GRAY)
                clean = cv2.threshold(gray, 155, 255, cv2.THRESH_BINARY)[1]
                clean = cv2.resize(clean, None, fx=6, fy=6, interpolation=cv2.INTER_NEAREST)
                clean = cv2.copyMakeBorder(clean,30,30,30,30,cv2.BORDER_CONSTANT,value=255)
                mode = 10 if label == "BOM Usage" else 7
                alt = pytesseract.image_to_string(clean, lang="eng",
                      config=f"--psm {mode} -c tessedit_char_whitelist=0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ").strip().upper()
                if alt == expected or not actual:
                    actual = alt
            values[label] = actual
            logger.info("CS01 %s: read %r, expected %s (%s)", label, actual, expected,
                        "verified" if actual == expected else "needs correction")
        return values

    for attempt in range(3):
        values = read_defaults()
        missing = [k for k in targets if values[k] != targets[k]]
        if not missing:
            break
        if attempt == 2:
            raise RuntimeError(f"CS01 values not confirmed after two corrections: {values!r}. No Enter or Save.")
        for label in missing:
            cs01_guard(sap)
            logger.info("CS01 %s: pasting %s (attempt %d)", label, targets[label], attempt+1)
            click_rect(fields[label])
            cs01_guard(sap)
            paste_sap_value(targets[label], "CS01 "+label)
    cs01_guard(sap)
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
            point = cs01_save_button(frame,anchor)
        except RuntimeError:
            time.sleep(.15)
            continue
        same,shown = exact_field(frame,cs01_rect(anchor,(180,184,409,26)),material)
        site,_ = read_field_best(frame,cs01_rect(anchor,(180,211,49,25)),"identifier",SETTINGS.plant)
        if not same or site.strip()!=SETTINGS.plant:
            raise RuntimeError("CS01 overview material or plant not verified. Save cancelled.")
        if cs01_success(cs01_read_bar(frame,sap)):
            raise RuntimeError("Existing BOM confirmation visible before Save. Check SAP.")
        if cs01_guard(sap)!=window:
            raise RuntimeError("CS01 changed before Save.")
        before_sap_save()
        cs01_guard(sap)
        step(f"{material}: CS01 General Item Overview - clicking Save at {point}")
        click(*point)
        break
    else:
        raise TimeoutError("CS01 General Item Overview or enabled Save not found.")
    deadline = CONTROL.now()+SETTINGS.screen_timeout
    time.sleep(.18)
    while CONTROL.now()<deadline:
        cs01_guard(sap)
        frame = screenshot()
        bar = cs01_read_bar(frame,sap)
        if re.search(r"not saved|not created|cannot be saved|already exists",bar,re.I):
            raise RuntimeError("CS01 save rejected: "+bar)
        # "Creating BOM" can be transient. Wait for the initial form or a green status icon.
        creating="creating bom for material" in " ".join(bar.lower().split())
        if creating and not re.search(r"\b(created|saved)\b",bar,re.I):
            if not (cs01_anchor(frame,sap,"initial") or sap_green_status(frame,sap)):
                time.sleep(.25)
                continue
        if save_confirmed(bar,"CS01",material):
            logger.info("CS01 saved in %.2fs: %s",CONTROL.now()-start,bar)
            return "ok"
        time.sleep(.2)
    raise TimeoutError("CS01 Save clicked but no BOM confirmation detected. Verify SAP before rerunning.")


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
    raise TimeoutError(f"CA01: {page} screen not detected. Check SAP. {cs01_read_bar(frame,sap)[:180]}")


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
        raise RuntimeError(f"CA01 {label}: expected {value!r}, read {actual!r}. No submission.")
    logger.info("CA01 verified %s = %s",label,value)


def ca_pair(sap,page,anchor,value):
    boxes=((240,184,409,25),(240,211,49,25)) if page=="initial" else ((225,43,409,25),(225,70,49,25))
    reference_stamp=None
    for rect,target,label in zip(boxes,(value,SETTINGS.plant),("Material","Plant")):
        ca_guard(sap,page)
        if ca_anchor(screenshot(),sap,page)!=anchor:
            raise RuntimeError(f"CA01 {page} moved before {label}.")
        click_rect(cs01_rect(anchor,rect),x_offset=15)
        ca_guard(sap,page)
        verify_copy = page=="copy" and label=="Material"
        copied=paste_sap_value(target,"CA01 "+page+" "+label,readback=verify_copy)
        if verify_copy and copied:
            if copied.upper()!=target.upper():
                raise RuntimeError(f"CA01 reference mismatch: SAP returned {copied!r}.")
            reference_stamp=field_signature(screenshot(),cs01_rect(anchor,rect))
            if reference_stamp.sum()<4:
                raise RuntimeError("CA01 copy material is blank after Tab.")
            logger.info("CA01 reference verified by SAP clipboard: %s",copied)
        elif verify_copy:
            logger.info("No SAP clipboard readback. Checking reference from the field image.")
    frame=screenshot()
    if ca_anchor(frame,sap,page)!=anchor:
        raise RuntimeError("CA01 fields changed unexpectedly.")
    if reference_stamp is None or not np.array_equal(
            reference_stamp,field_signature(frame,cs01_rect(anchor,boxes[0]))):
        ca_read(frame,anchor,boxes[0],value,page+" Material")
    ca_read(frame,anchor,boxes[1],SETTINGS.plant,page+" Plant")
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
            raise RuntimeError(f"CA01 {page} Material: character {int(np.argmin(scores))+1} differs from initial {material}. No submission.")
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
    raise TimeoutError(f"CA01 {page} fields did not settle. No submission.")


def ca_recheck_form(sap,page,anchor,stamp):
    ca_guard(sap,page)
    frame=screenshot()
    if ca_anchor(frame,sap,page)!=anchor or ca_body_stamp(frame,anchor,page)!=stamp:
        raise RuntimeError(f"CA01 {page} changed after verification. No submission.")
    return frame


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
            raise RuntimeError("CA01: Routing radio button not verified.")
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
    click_rect(cs01_rect(anchor,status))
    ca_guard(sap,"header")
    paste_sap_value(SETTINGS.ca01_status,"CA01 Overall Status")
    time.sleep(.2)
    frame=screenshot()
    if ca_anchor(frame,sap,"header")!=anchor:
        raise RuntimeError("CA01 header changed before status verification.")
    ca_check_status(frame,anchor,status)
    ca_recheck_form(sap,"header",anchor,stamp)
    press("enter")
    frame,anchor,stamp=ca_verified_form(sap,"operations",material,sample)
    old=cs01_read_bar(frame,sap)
    if ca_saved(old,material):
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
        if ca_saved(bar,material):
            return "ok"
    raise TimeoutError("CA01 Save clicked once. Verify routing in SAP before retrying.")


# MM02 production version creation.
_MM02_IMAGES = {'initial': (33, 99, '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'), 'views': (3, 3, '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'), 'org': (8, 42, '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'), 'data': (25, 139, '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'), 'tabs': (-57, -11, 'iVBORw0KGgoAAAANSUhEUgAAAEQAAAAXCAAAAACXYrY3AAAEYklEQVQ4EU3BS4ikVxXA8f85935V1VPTAZOYiYiLKKggaAiETFRCEggxIAiiSExWbrQyVV3Vj5lmCD4ILjRV3fV93aSdLLJLfIGIBNEs1DzABBJFV6IiuhhdZWa6erq6uuq79xwbRxx/P5nWLtwkLuJeQDgS5X8sRyn8qCBpxAxwccBpTJdU9v/25j6OcEM8bt6azn7I5v96613jpsb8rtn9d7n85XeX23Nuinekuz8m11568MMCzg11c/HPxatPIC999n3O/7vsv/686E8+/UETbtLL/OJxuVpeiCIIQspLVoPzbD+k3fMEgThrJk4I+HbXGH89hcX1o4YtNVtYow51HHXkankhqIuAmTTmCNiwr3l3QwrcKMju4MB21xlfrHXKpCW8x06Rs+Qw7Mm18rwGE3BRrwsy7qO++M6GREGoEU44sN11ys2ZpfPuzfzt7FbE23IYnZNr5UYQB8dePbuMAXmr77KzrhE40NfvuQPcgfE52F0/mn9jLsEN00Z+5tYchwPZL9dDVkvT4vWfj5sZxX2rj++sLyJQ+8UHHl0mBXHZ7jrPdUR7VcNDxrJtjkKOwzXZL9c1i0/elJd1O1pQPI/7zs5aCkBafio99vCs3XLxsuvsdZReVRAyZnlzK6Y4XJVJOVAXn73hv8ylugK57OdQraUA+HxTH72vrS0XL7vOXkfpVQVqkrNtboUch2syKQcCvPJyEedjRYFU9VOsVnMA2ocXD5Yfk7OnXLzqOnsdpVcVhIyZXdiKKQ7XZFIOBPjNT+NCS0GBVPVTrFZzACR+LdRPLh4SF6+6zl5H6e6G1HRy0t7zIcVRTyblQAB56+hnVrkokKp+itVqDsDilq80v/jJppmLV11nr6M++M4kFBm7LZBDjsMNmZQDAayQ1360YypAqvopVqs5cEJWP/fIYRN18arr7HXUVy0tS5b8zel3xyHH4brsVwMBwrx448c7RgBS1c+hWk0RmJ9+6gufOSJHoOo6ex31r7YW7ZyxZ4qnq5DDaEMmu52I47j/4Z4iNWe6dO3SOS12By6A+NtnsyPi2Z7rGaP1RghAPW+nlaxlXeS9czLdHiRBRNAYcyK7Uq4fHL+wsoQLrevNLOBZgo5WjPG3ZpIAbaYV5v69mI8urciV3UEU3CGEnGKQehbLXsNGT885YacXwUHEs41XjEsrCzvlQkqt1jyG6eyWensg179/7xnEOeHz4vRUj/cX7zwp/oP7b+c/ivYh0DrcP/xVF3/xU3fmICDNA2m6p/rq0mtPyOTF+97Pf2XR1Krfze98yfnhJ85EcAp3A+J8Nv/tl336ysc/UDfAETXBk1+d/vFxmfzp91dAcMBEOWrdrnd/VPzvb1+pBaPADbBGu3HvR471z3/9R63giJrgufHe4oEzMlskVW4wEQ2Wsqo3r7SaCZyIGyc8W0sXwZMGHBNREzyrSAoyzbUq4IALLjZbtnDQdncVnIgbCJZMQ5HCglYN7iomeA4Sjhv/BggNadPJc+mgAAAAAElFTkSuQmCC')}


_MM02_IMAGES.update({'mrp4': (42, 428, 'iVBORw0KGgoAAAANSUhEUgAAAOsAAAAXCAAAAADPMedrAAAJwklEQVRYw81YaZBdRRXu7S5vmRlmsm+MhEkFwRJEUAElaIiFkAQCVETQEBZDMCWRJAZJpSxDBaEIkTIoWyWAhipIZQFBYmTxh6IgKiaIREJYkplANsgs77279HI8fe97b94sLxP+WHbNTN+53X36fH2+PsulsXQJ4QFRHlGcuIYQStIGpPe5f4PKA603TvvMrSfnf9HS/YEYYSDC5wtc4VJl4qfIJ8RaBUz7vIfyOzhGrPSo8j/5ePIO0mmVuZ4gRGGfv6nAweTXKBxgx4gVanai/99Yk94XaFp8qSI/gEwgHU3pAKyDCDJ17GrSjpoKVkjxUlpVj0JlTd2LQK38dF55XVlsRVrN/gPk12LtoysIgOtyP6exc442yvuaKXGVASuZ9YECg2BFWdRkdCCcUlaW1TC0YkzKiaTM4EP5zHAGMMEkBy/kUVlFqGKx0oAIwiIQLuvMafQeFYB2ErOCKTiKpxgMpAArv30tDgNxU41Y+UOq2wP5uHBROZXv+abFVrYMqSVBDWnLWIkoCpaNmEwgImcMQsSeIWYV7bjwhdNMzXHh/EgKzoKY0+Q8k4NI6J6chUXb5XsaJMvInJQVg+IAakrtflSRiDIrzc5mCW/68AJSc8JgnBbWFD2UH1Gcn8AyINW7iSWgOp8O5GzvfT31A2HM1IcdkSgCiRplcxnHcdEVWNuSihENTLtoIfOmtD3aC98irozD8ke2j6Ra6blmQ2Lq5CTKTLE7nDbxCcdUzg9PFsqUSKVURfXHmog3zBihDNGNLMN9Y5SDN7jfSdmWCi+3GlH6pvfbd++YeAgSSpVXsZQzlCINIb0LBlJkcY8ivBgFxBiT+i+NLKDlCwdwGX8vJESG2y+GmCRA8JirN93SWYQaGy43+FejavZB4/74Y+xPb4NqsyAMYXYrSpw1vFPpkyed1DZpOhKsgo7QMoCkr67shW1b4+/8B6KivQ0ioCVJlS9RuBsVC4hExADK40QTaw5ucrrRz/7lsRjQ7SuG+imjdOhp7FBR3db0e65j/7nOC5APTlFnGEVEMqMdYDpU/LX1geBc5jlSHY2SEcidUCuhDR4qVExRa6WqypbyOEu4v34SMo5xlixevHjJoptuvNkegG2Veb3oBzY22ntPnrvyVy0T97qbW8eM+BnCJTvGjp88hwfynDXEVaffLki0Zfzxwy//6p4Hmofv+/LdOafwdOuJo+4Qvj7jzmvaGlcgM61l/cv+EOi8+e05TURtHNN24m5aOv3ux8e1fvT6+JHHz4iKn1/lKLnhhJZRK4hf+Mpt3xo+doXOwKsTJoycFvfh4GD3lVlmudnj8sQRvpQPP/LIukcf2+jTmvOoWLheWAxEBm22bm9pV/MT819s//PalXn6yoV3dby7Wee4DqHkdSkNmxZubT/obxs7/3D7eKUDsmXBb97759qVAXcenLnnpfXbwV55MOe9s52Sd165wo03Ln9mz3VXHDH5Ve3tO0szHvz4/UsLggQZ/9lbNu97df0tjlD3TevYtPZtOHDDqg8PfL0rofjRgjheJ7QrRy7FhdhDIliuRhU60GNIv4j/jw/PZ3T+D4ssuvt7n/HaVq7bo38x5XKfl7gJNbiNMtMgyeofnGHoWhFwKaRhXN4z78ye5tvXHdZi3mzyKW8b8+3Z8S/k/kRLf4/PlcHqq09hVx/aKoNbFjWRDj1S8xuaY90Udd0x/2w54bYN+3m88EpyRu5JtefIBHCWtBig9Y2aYEVoMbdzXP5WlGf4v8EAOJC3g4txQfCOKz83EyMXJ+ZQ8Fm8lpN79h/460xKtMu1p7kJDAmcwz2j8eYSzkFZT0H2FSbqrJgU7dWSB8zNahbj+TLtzXm+O//Ol5rNwc5PC2d4lnAau93mBPP9wxTV5IQdOXIShe5Jpb0Bp9whWeaPaVoWRoLTocySukngXdlLZs92NAxty74S7h016tSrtrqJkxRdQQvXzG96G8IG6x/tr5HWOcoPu/xqKmP9677SJKFYi9tOZG9YRLB86u5dPU/PAtoZLxrd2vrB7iSYkuH37D95xOVZP6TqoG5hTIxr2V3R1Jy4bOfkcVcNqbclre1MU74xl8+lkSGNZnBMYK//6OP2W4MGO5vppkyXZqbUM577BUo554ywtGXHNZvKpU+ystb8vzXXnWGrztSkidQrnTL8rR2HzqXQ6K45sKewaxk4iVu5uGPf+a++rD3qDuOdBnLvd4+ilRSWzzm4a+YLfyzHqPoZN0shRQbV0CUJlfB+VI/W20rZQlH4+dCu5qXjR7wZeeFbrHV0S7twBSYTjpu2aOxxb5SLhCSsFoc1HAw89aYcmzOEVn296RTujBe3nT2MBSjL6O7GKKkyMU8T7Hb3Xd8p8jbvP6Eq7ozbEnEoS8muGJb7+21QNEfTm6VJFjpe6gnmz73mqu/MvWZO7+6DtCRKl69zI4Z6pqJEG32cWbT6ddW5fMFIPv3ejmJxbqDJtKeKel57AWDRY9sdcy2f/ryK0D9wb+Haf5W67lwwukC0wgorDhOT+Nxctu3ebzikhS697zXNN78hHUu7zc90Rn8Lz1MiW4gX3/+6G666cQxnBiN4rMJNz0bsJXWWTRdIXb0xdRHllAj1NlT/lOMlY9XEiNZjQxK4rYEih9vMgRi0YBCRi355aZhZ8CMJi9SZsXf/dyVZuq1VbdnJQM4kl4R8Kv/xWRPFy8LlchaZFYobf1J0HUulbs/4xSSRUxMnfDwVdBedwaaDaH1Ougwzzy/OmEcy60d0hYK53268ImbX3qqU63rcUJaZMuVmT24enZQeUF9v9AFm4UNJNkuMdvT1bDXTNfXnYPUipNla4k5owI1n6x1FXB36+R5HCaJQOaAx95xisYFhgAkdFWQdQ2OUKInrYi+pU2jucTFFprg7xmfJEkeKKWuYdWMZuE0l9OKYQWNooOi8MdqUchRKwjDIl7AgwtRQMY/FXPAC8YijUmfTWzf3R+qKctqMershSoiJNAmxj3bLIT0KVFQ71LUcA1dTkYHIN/miw0jcUPR9U8zEw5REZQFrY6xessCljw4rYFjX6UhEfkSYF0cYC7DYSxP8yPMdHhKWIWGmUGhgBQeLIpvysAJx0KO7GOYQIwkdolwqBJY/6KlixaSm7Oh5AKWdwdLyPxjgkcqrkiVDfUuAaqCg/dgO5bqI1tRJA/MZqJkLhA7+3aFGiTrjdIjPXjX1NlYNtMMWXul8LhnjjEWEwFDrTb/x+t9IoJKeDToOvelbHfkwxPixY8X6tSQqdrVvJGjGBv+m00/XPqan0Ec5Cr2f7warf6EcCqGmPq6Vl5TgUPPGHPv+g36+tN8e9H8BqVKqvUSdrjIAAAAASUVORK5CYII='), 'overview': (9, 42, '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'), 'details': (10, 340, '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'), 'report': (425, 262, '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'), 'new': (543, 524, 'iVBORw0KGgoAAAANSUhEUgAAAF8AAAAUCAAAAADOuL6GAAAEmklEQVQ4y61VbWgcRRieeWd29+7y3cM0BqMlsTYmilErNSRCFEqrRUL0jw1BRKs2WjCVlloKwR+WCkX7I1CxolZtEWwx4hcIgSJWqNZqa9AaS9NaTZpcc7WXy+3t7nw5s3u5XKP+EFyYnd3Zd9+P533mGTyL/s/LJ2U5SyGEUTQAZ8J1XLRQC89qYRWpUpt/vbBSSMKCP4zpYpMSp//dvxCUECXV/K8KQIWXkPNlRO/RbLyap+hNyqIfWfwYhQ4n7RaClS95jGtvxqdeURDaiT9bq96fc5lcOShlWgiWZzLAAoRCgQwUYlz7zLYlqyvrkt/liatmiRKuFJnWl5UIGPf8HMvmb+4LTCYJy0OM5HVAyQXIMDWbwJtc5bgBsCpAUkpFApXhLJfN+Z7nc20s7WcyMxND93VNSisxy1VcBQpSXsBcFJRZMs5jgSulkLPcYdJLhM1QoNPXs8DdY59TiymsM6YcLMQCphJY2jXKQShm6SS4ZHkIek5PbXU8EVOKeRycaqFoIqhIA7Xixw44jHMGviQUfGbaiyACUlo3PbZ3tlJnpLF7t+G6xjl7zxpPqh33ziT8pzb4QpfJkEWJRWp3jvzE5dv19fVXxD3n9zSsONveVN10Q8rz735RUct20GhtXbLLy4UdhKhfNpnbND3iKYEk/mj74ekNa6ZWnfnZdUfGTrpw6gHLGMV9xbkGqomfoMMvfJjq78bHr3928kz97vHps313TkhOqcH69/6hS+m1mYShBY78I66Abh+c0OFofvCJ9mxf7qtry887o7H2dPyiWM6LBNcjUTXuDz7Znn0087FnalcdECfr8xOqQKZfJ5uD2MBSE0rzB4eLQkPZbb/lYIbSpG2O1FlyWfs4pFY//IH8vryxhPoYYUkuQ1sWllrMNgEd/0DNstXINpw3YN+YfM7LJeIyxJ/KkPNS508GdjzuC3V5ZiOmIM/R1m/g8NMtO1O/XFNR4Hh0n8s0z8z0Y4ujKWGWYFX605axB21DFGOxbNvm5bTzEI42WOEvjAH3Jt8BoJVlQ6npixe2OB1HT7u3JW/54lRvtMN87CAgEv0I99dUDqWmLlzcBtihZHTqkzaL8ayuDDR9GOk5N9Nx9Dg2lFYQwhRuXOFs2ZsGkqw66ylpKa++4jNSS9f+lm5QYeG28iV3xR+7NsWqK7UNIkLOBYAwyfiYxqVl25o9juPFSW5XYoyapDX+eF5ZYqq3XnM/tnnfDzly8Gux9K7dD13K37rPbcXEUMEiVlzRbzvv2E7Lnn/jpGvv/xIeGbkCSxJHnKA/53AWBDxgwfB+Ik646yKVocg0IKSRR8XA1hjjvdBDg9sPUdJ4pMuSK5Y0VoBunTZmr71a7ibe6xQSr4ceEjQPk4HhFnrsYPfrsY2vuAZqQ5eOddsoPVzOwqzxJbUgleYucYiWBlMVRRRUKGkAhS5LKNHjSBXNn4CAIyhqoKEPgkJ7Q4kMTwT9rPtSlEccyqXBEuNITNWCj0IqxSEBo9KtghDFi88V/PeDpuSDbhlefKTgqHxcNCq8mju9OtzVERZ5wiVqv2BiMML/dEiFi38B4m6ZfTe6RY0AAAAASUVORK5CYII='), 'check': (709, 45, 'iVBORw0KGgoAAAANSUhEUgAAAGMAAAAVCAAAAAB3Kw+VAAADZUlEQVRIx5VVTYgURxR+r6q6e3r/ZiUQXRIw7iUkmBxcSHLLYSUE1D0Eg5INCSFBwaAgQTSQkBwCOUQPIuhByMWIBxXdsKy3RASV/J0kPyDEgGSW/Ky6u5nZ7q56r1Ld87M909Ob+B2Gqeqq7/197xUuWwfIIbfAbJX+CugGdw64j9j6058EQFkQgOkWWigD2jU54L9syMxVW7yWgTx1fwgQKa40Y+k5ZWQsgj42u22Y/o51wlwK2X3zTSOwdtVf7gQo0GDxHucX8hATlyPSgdFExOL5xRfY2vZZ2wSzmZh/Md20nb10N7dwUJyFYKHojJGCfbi53eUI5541/1CfXKBSSOlt4VJpmyyFlIheWeXiJQjow6lT83d//mr/YhhHKgHPmQ08sBz5GAg7yHHdonImXNZSnpQMHWxXHE3/RdGElQLoxpmj26waHb0KixUPvYB0iDYWpmrIMSYP/EiFRnAgGj4hZuopaLAfefuL8zk5uXHKuUsGeMjbu27s40ZizLlNY0/NJ8hnHxsffwNQCzm3floxNpOOCL2ZKbdhlbDmh6lqYpENYuPEZO3SqVsj9vz7Xy68vVvHs4dnanel9kL+9sBnn5PklpaKqRfYp9rtUuE9EQsBLH0Gted1ObHh6wYde/NpmL4zm3y65xkhvhCIP+04thORAcoq6/q8rL/Jca8Qe9TuZCY0g7f/flLYsWp9YeVRPzFBoH88PfscxKKlzH7TQtjSEaJJeMrWKTdSALxl894TG8d//622NCpJhmCvLFxOGqVDZu16gFOOmpzj1aupLHXVO1q7/cedg4+vQ5LDSwB7r589N9CcjJDptmgDsaDnFlBSOFm7kBhOpCDpE8Wgo0eqv0pS0ttQ+cXzIykxGP/kyDcrwJ0Wf5g4XF/BK/s+OsPS+27rA82gg0RV1Lsnrvv3Z77X+45fC+O3llwAu96ZakiPSgurEMpnuivjkR0vfzBYhytVo2E4GSAOXxvYGcnNM2p64FXBL40YqeqHLm65NCFLBYp/ZbOqzI5XD5KAZUP6iZIajBhaHLk3zFoJuRxquRLaSkS+jYYiRarrLck/dX+uNdq7c8eQedMeFjbHlypbpoW32Lc/oDTIVUWmJwh7XjzbeiCbvGK1yXvyIuB/If8+ZeyZa+mwhTVbI8O/THL8cffTIBUAAAAASUVORK5CYII='), 'bom': (471, 327, 'iVBORw0KGgoAAAANSUhEUgAAAG8AAAAUCAAAAACmSzy+AAAEs0lEQVRIx71VbUhdZRx/Xs/LvXrVrbnKtppjRVHBqMFYo7lV24rsS0GKGGuy2DK8BhlYpFstKJuNVds+OCkNtKzobUOlgWPLkCE4KCioT4Wr+TLv9XruPc953nqO3mu63gaFz/lwznnOef6//+/3/J/fHybAfx5QX/2/CPwPAy4pnkHDYkn5yTTQS4enEWp5718k1X/C0xoobdaaBzNyU3+r4YL4AvK0+uvoGmafw/tsOGjqU6KJ2jGKvMInH0Uonen6VKyqKRMvj7gniuhUy8ANHdngM0WZ/Kk8DX1AoVZQWAjPEG4zjqM4MMEFwMjyKXczdjDZ0pSHAgylRgQGFg+REZzj5zgrOm/sOD3Q9OGIJXh87PO+uneO6YZl+Wd46pcfbj6ay9fSMBnjDDoZEnAMMZrxMaGBledm+KxWJgkmEzoNpfQChytOmVZKC5UwWBKHWCTk6APXcjnZUD4q/O6764XYcHzfltvQnufK8rseGiqUWXViaQcd+Uhbq5/NA7JyLOi2KlTR8QJVNYYe2RtqHBk9MgRKirc+rJuHRTnzSzsdaY++Fc7tvNfhxJAMMX3bsPZscuGTlZwMPqY9kF6945tpe83m9ycurQcstxu+45+aerf/s30nUgi1l20qWb490hbxdNvJp2f5uSJ+37neVkUJa+pa//GpwQ8AdGT9tnN9rQogZeSZ44cCAvwaDuwdd6mJ4pIgYiO5ZiSCyRNxWL5cIQXnjrQCpGf/NRpujBxowbix/fmSdAfHtsIE41ByHzk0FXEOcxbVSQajEiKEUSHOwJWHzHqGs3qGI/+wExWndx9bNjFZIBQCP7qU65s2fdGOBZZ6rmBi3s+/PTVNCObXIrNxFc1Db4IibvLRUhrNIdYvNly2V+yswtxW0agWROuZaLzhAC7dXI05Desgh4dkTIgHh3+6456eXTia/rV/f5pJ0EjwGOIoW5+BWFV8KF8qVwoA01Ovra2q7lAOksjQCHPXtLSLqPG3e7dHPcoCVynDcPqWLyPJiTeu3+L6JHv+wvSTUtK882cKeeXAQV+cj2+73cLYdpjHSSZXn54d1L2ShJb/VSMILr20de/GzrrvGc1gRIgRDjsnG8cjbgHB1JTGxVEp4vUAna2bTEVoPsDSBtnzB+DYnpS50VjzOhS52NMbXPf4A5efmbTvfF29MMKcV28tnHKzOnzXPYhVbYX8Nu5mWtfuGo823t9/0Mxjuq6N9Q2mhqmsqYYKqrNHE0FtpYB9X89csMXuqqwNGDyIlEShtyhqC2VOKKACc0gUszg1WyC4TXJbqCAKywYJER5AiASUVKlZU+OOFpgwEhAStihmc0QhN7WAMeQQ/4GnASLCoEBL8mgQmKIyfuDblgV8yrCG2uUKZr0NGWMBDlOYFWQg4dqddoSZMiG0xVyiAh04YWrmm7SJJ0xxKQGkPbtcz+1faBTKdl1HMZISbkRBGuVFwPGBBYhhyBMyJD3HzzORAosqSxj+rvKZpbFl1gpbUJH0kBdDs5YsAjQzTajyp9PQjyE8b7yJ0BhU1mbNheebWviabd2LOzhc0GPNT3Dekhe6uM4Z9uKWTBb1AXhlf9JXGP4/tnR4FVO/A16OTf2d3zvYAAAAAElFTkSuQmCC'), 'close': (844, 7, 'iVBORw0KGgoAAAANSUhEUgAAABIAAAATCAAAAAC4+QIuAAABH0lEQVQY0zWQO07DQBRF32/GseMEEURLRZ89sAqKVBSkhZ3QUiJBVsMekFhAfrYnnt8b3HCPdIpTXlwjFED4X8G53NU3i2KjzyqV8dAdvJjW5qQKSJg02KpVMRxdz8iEmjW3VoxY77s9GWMo+airJYgIAL242Ttrv431DhGpdMEO5J6P5QnAWX8GyjzOJDax2TeJTeUZcOPb8/hYnSqqzLCbLbua7wv46ud7XbP//IWMOQhkx0cb6wvUYw5XDklgbPrL1plSzKZ5o3ZoCRZJX0Nz+doN8/CqcQHUjezczKoRUSaCfKQM6Zbj6SPlnfJplQLgQ7iOZTHI2VSiEry3UsyBYQSI3epoImIy0nPk6UTI3OeIgLGQllJ0SpMmdAp/sRaioakw9xEAAAAASUVORK5CYII='), 'version': (228, 47, 'iVBORw0KGgoAAAANSUhEUgAAACoAAAAQCAAAAABFSbJMAAAB/UlEQVQoz0VSv2sUQRR+b96bu73LD0wTIYkoghY2VrFTC8FCtPEfUCGgjRYWgo0IYmVjqZVoBHtRsJQ0wR9dQEGDhYEkgnLn5Ux2d2be881eNMuyM/t+fPPm+z4U+P+gOPtqdLZgDK49mMD+vuBzTnN6r1RdU5XjiggCzl5IBFAxWUgU8B9qZNhpkVgAIXcZVELKsMlamyM1A0mGeHraX6wArH9xnheClExh+ew9IYNzsFS0mHzL35ekT/h9enDDCcZn/mO4fdWl8OXMp+vRGRi4eLJ/ZDNU9SMS3H51XuLhXysR45sLkA6Fd4U7unRtajLm+RwDtlEpUkXQm+s63jrwQXWz6GiU6a+1C7GmXsqobLdSGp56fTlx2nhrJ2Gxgbr+WaVd0nfS0PaDVVablQ24nMHOpN0e6g5sd5hS5kIYJIXkOyjFTsORM2J47eesZB6mx2HMGmYA57pesT08RrtE5iULA2V3ZYpMpdkffSNqbR5x/3oPAwwO0p5ADa+xZbyuXmHp3nqo7uXEca988zHyi/ETNlUec4Sty0hEzhXnfsda7hAulJKS1HcZLu2EMPw263P6+aDEqvVnzDQX1qx7Fs01ypSFaWbb2Pxh6c0uVZFdA7XXoEVgbEw0Mg2OHKV2YzKgwLtTJ1dDNlBK3kqSWtNWB5Rrn80XuPoLlQLvdLCQupoAAAAASUVORK5CYII='), 'description': (291, 47, 'iVBORw0KGgoAAAANSUhEUgAAAFkAAAARCAAAAACTa19yAAAD+ElEQVQ4y31UW4hWVRTea+99zvnP/P/onzXVNI7jDL5EPfVQdJEeeokKpDB8sIdIK0IIBMnJahyLUvRVeuhF6Td8iCCCMghKM0aMYB6CXvJSFlTmoON/OZe911qtfY7aTEiHw7msva7f+tYCcnEWA6ilF1HE4Q2q1wpvXnK2VJNvCMq4+iZDQVKJgAntMreiykFeG6H5H8//uq41kCUjrgSgtIJomaVoscrX7a5zJ6NucrGocHjUfgmpDmojAtAacid/etb3FRBcy6DWVmZQp5ZNPV2XB1WF1Ytv5A7XPrXmifdCInh5oq3F9VcYpMwJS0xSqDQ6PSgYFEXWK+UHAKRDuFyAJAgHCr2Ar7B0CK6OFEKiFn05T2E7+ezQpnnJx4Y0LaGRG8W0KQVgNDAGlGlyel5CK2gILlqAk9uURdwkCQwUIwfz4JqvwxhyhcfSLx8iLTgzI+STppncumC1P7wyTTYZa4gO6ceLsXegdAfTZNVC0Zt440MzdNF+rJP2ovLr3tpgk7fJ8w2X13oLcJUmKXSw4oI+nJWDLVML1Nl2LC/zbq7g25c//QzjguIj08f7zz3Ry6P957NueuSl7wfbHs20P7Cp/Gb/PP23u6iKj+yTAZ2Z3Hlids67U62TvbX7+uj84ppdJ9Kjpc/Hdpf98dcL/rXdycb3uYxxaob82XYnH9/DfnH1TI7CEcwmZpEQnVudmMQmc46IdVUAlfaDVroemxcujYauxPjni8efkY8o0r91747dLW1UsICR+/nSfazHxmrO0lI+BQqj3pHlg1fWf6L6wbP01PvR6bn+CWW7LoWK5Z1zx0A6muV4+erz0Lzt93PADW/oSr45NcM/ncWb8tygiRzN3vmFSqW5germ5KXv7rEa3MqkX/GUdrzw8LrNrIZSMzby7hZVeu2j0rJZ1Tq4kSNhZz2qy2dMuSQnoyPV9VZYrqzXmbXG5A3i0Tv+CH4HMDw1s3UeNed6ZPgMoWskkRrWqCZX/GJiFUGDjWKKSq7A8BHpQG7dM+z5Aj4S6pbxjak12f6c4CljGq/tPaXyjSBjsfXVB/8qCsDGmwd+VENHT0c+E1PYs+t0iZ0fBq1eQLJVrRW2BcomYHBpyibb7p8FknhGWRv//XWsWgfTecedRKkNxdqdnnoTq+bW7PRInaaGB6501+xFIUDxvszv/Xl/ZLrEwe3TBQkn/MW7TMh5xZm1Q0ms7l0kX6KsDNIZWItkFWJSUuIM66KhvEyTYCnVcQTGs5XtFJD1Oh8iZUvRksFkmVES4DGRfjlbJFItB9ZoIQCoflNsSDHGVO8cDmpaeqBEwFJmkGp20nAEfX0Dy4GpnuFYV4BDvUPFHv4Bn5oltP/Ku8UAAAAASUVORK5CYII='), 'until': (638, 182, 'iVBORw0KGgoAAAANSUhEUgAAAGcAAAAQCAAAAAAuDT5cAAAD2UlEQVQ4y61UzWtdRRSfM3Pvfa9J1Fis4FKwtuDCRRa6saEkERHTFl2Iim2q6ELcqaEiNm0DDWKWwZULk4bEEv8AFzYipBHsh2ixCU1LY9ModVNj8t69M3PmHM+8m9e8dCkOzP34nZnz8TsfkFdANRYaUKzuW8Cs45sVgyoPxjObV1TQm1gTEC1NYQuWKNaZYmZSygNEtdC65AqAd1ExaIC8tBEFTVVAArEXQHTIJxKUnjSw6J5gskHrqFq+UlP63xIMxz9Ik00sVMSj7dEqG6NFXcYofCRi2MZrGB/xeokprTQtv59mXQti2/O5nlOthmR7+q7nZEO/+X1/pXp6O68VHoTK4Q2MHr6X6XcLrTGjDwWrYYxmEwOlmW/s6yb31rNriu90Lw4S3zOhFClcfm7hA4wAFy+9XVudH25xgnUYXNrIxz6noPiT4h/87JQNaRi8vl4IJhQK5iMWVTnCjRDyV+cth4JnPyaOiyjuwN5bnh0m+axNDgWk291RwsQUiNDlT922uf1qusD63j+Y/fhZH9a7VgPaqWnH9T2rxG7ibB444ZSojcwXK3t1gEow1Sb1ZbpAOZ16BaSyN5AML3dCKRYEwPhiB2BS3KRQ6WhnsOEaVrhoI23DDcEe6CBj8RYmJHnU9uau6tezDxrSQsSl1jTH4uowfjHmx9Slzv4cPSYUUPyXAgRd7T9q0jPjVx1g72trPD52kaHSP4AweXrJMfa+vs4TYxdAJ5IfbHv8TvF8999kpEhiPFtFJfpAhcyKQYmazfV3jj0TjZcuKFiHod3VzvMnCqOzE3sezn4dTrieDO1uS+dHNyL25M70imCN6kYKzt796Ew95IHOHwqhkR+hXxIgIrLnXi6YrWAr3VdDrZEfG1wur5CzI+8nP90gshiwmDyeeyuItRMn19g6Ueamhmoo3Y4GveF2XNSoJbO20YWkSLoHNEEq+TGZE07Vt0dnntBpDLNIpVatClhV0v9upCcjSIRGHOoznCljtBvpq6ok0aL/eK+R7AT68sgv7EZ33q1HB+desSEQsvvhkWw+esuB5w7mwVJt5MhfHJb3x0LE+YeyCx4dFbl1116cloPsAt7qnfEUoygWXpj0wQcha6XvGxSGlOzvu5TZt4SWrjyWZEL8TGRsrrP9R8eefns0MSqtTjEeMCpR8HQkNb+0q/qTiw4drFYHLnsmT/0Ahy9b9IyHdmRvXhQsuANKD/ws5jAAxdrl5tAEaLZpnF3SxUJXCUE5W1iBaqkUKMUl1pCWw2pz2DaxWEdb01fxvQEH3BDD/eNb/de1zc6WtVaf/xc7/wIcHKAVt4OPyAAAAABJRU5ErkJggg=='), 'alt': (228, 371, 'iVBORw0KGgoAAAANSUhEUgAAABYAAAAQCAAAAAA3htD6AAAAm0lEQVQY011QwQ3CMBCzL2mRkDoEg/BlLVinA/DnwwC8+MIUlSpSk2sVaGNF0TnxOecwQQECwHmfQVgmP1ogRcC4iH0VmEnD7XjxphUMfJ2e59onIhyu3Z3VsQnsqKZWU0rGh1irszSNtUmey99TbVLybGzM+TbKEnR47zKw76cVmKaxRfCOtT0T+fEPM45sVMyiTV7lu9DiP9EXiypNIgHeHskAAAAASUVORK5CYII='), 'usage': (548, 371, 'iVBORw0KGgoAAAANSUhEUgAAAA0AAAAQCAAAAADoyKrlAAAArUlEQVQI1y2PMQ7CYAiFgZ/GONhD6O45HD2HJzCd3LyE7kbP0cTNyd14BAfb2sKTv0oChLwX+GBjAjERAcJCv2Dkqvwfxi4Ey7ZIZxIA82lRpPLqCI0we36ax3IhYXAfBlizujlCdHStv9cXWOdgz+cq7M1JhcLnx433h6o3aOytT2dCmeCiSPftuQS/gozIrE6adMK73pxhwkMQUluYMlrVwLKEYBUUOr7jGfsLIhhgYWVmMuUAAAAASUVORK5CYII='), 'report_version': (204, 139, 'iVBORw0KGgoAAAANSUhEUgAAACwAAAAQCAAAAABIV8ILAAAB9klEQVQoz22SMWgUQRSG583szOyul5gQD847MWAgWFlpIcLZWoidlZ0g2qgpRNDGSsHeQsTCQhBEa0ExoI2g2JpIuIhCgsZc3M3e3e7M7pvnXu44c+rPGxhmPn7+GX6I2LgI+vN/8TGOGIOd+VuDIw6cC0mTCKIgBuj5uYCAA/lGCMMEUGlAQ0tOmBcWI5VbXxgpHx2tXuhFxjD3vDl9pV1S6C+euU3DGPBuutaoTR7YfycT2RP9fvPGNQgU3J95tXrzlq9N1FxagFHmZtxYbrd/3g2YKp6d6mB946Og7PVxL2z03vSC2stLUzSCdSdwuUboefR9X2gDcXgNaWNvQNo7uIrcAlo7gL0yvrbUOfniYld3tlZcBSVrGfj2mQMwaMmcsQqsj+CMsSOEJpGF6qZC2zIgOWWEcw77/4nabY9i8DT8sDJvNfGiMUGGEOY0zs8CIuFcrgDTwh/BVqOovK0r1/XrScKC/MusAliOfJStQ2HmgCsDHi9j9eHCkpDJp+tB6p+/V3QeV04YWV14APxp9ViuGBBHI60praNoUXqwB8A7vd5O06uKnVv7sRWnvy4zcfbrdhQvzYAOGH+4GccQMWJhj3FnKLAhcsr4VAJkJhKPnKdYOhGHKPzUFiGDeNChnUUAf7o3fJPbVSb+b7fGdm73/W+5MuskzfSyUQAAAABJRU5ErkJggg=='), 'report_plant': (595, 82, 'iVBORw0KGgoAAAANSUhEUgAAACsAAAAQCAAAAACqi9lyAAAB5klEQVQoz6VSv2sUQRSe92bfzt4vj0OFnCJEbALGVtJYSAqLFGJlJwSxUExlYUT/ANHSdEpIYResAxaCStIoEixiZVQwcuvt4d3t/didmZ3n7iF6doJfNcx88973vvdBV/wzUPwnF36f+C9uogPz+uL94t6zQsLlmdAHgGDz/OFrI83s9NOFoyuxldJiXXxYen+jKM+J5GzjoEFDluKxet66vSrRyk3a/n5rlYAlGpp9uVJ1RWdP0+cHD6voMOu/WhTBXPyOIH1xieKT0Y5Bg0lqEs+WJ+KUvndlXnHg2065BGQaByz2q84cglMdf1xFVVKg1ZtcIkje+HLTz4zsivBtTJmt7IlaskuELtvTznhTc6b7a+uVsXVDLxsdqUkrCUfQV5pJlpShYNoztf31QqP58Vxk/DnBILx41lWOl320Oj7GqKe4bJfD1uDbmZ0ZMs1oaD3XPl3GZthXHLdOUNYr/BWQBkIyoABIYZDmJe3VNdDPGvMwhuuPsspW/SyKikjau1WkGson/W6ORQGNKIo6vbs+Lof9aBC27wAtffqRA+JMgGHFSd3pXIjf87FYrPRiIE9jwEYwphInO04NEjldMmbiRT2PSE7GYSZJo0u1UcylyX/o/ZntV2SYOReeB2g6OMXjT+4o5oeVOhRRAAAAAElFTkSuQmCC'), 'report_bom': (331, 233, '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'), 'plant': (143, 296, 'iVBORw0KGgoAAAANSUhEUgAAACoAAAAQCAAAAABFSbJMAAACMElEQVQoz0WSv2sUURDHZ+btu73dvR+QH41Jyij2dlYpxMJU6URBsBELTboU6n+gYJPKwiAIVsEihSBisLALsRGEkMBdiHeXaM6se3e7+36Ms4I4xQzM+zA/vvPwpMCGLTg2IGamMlNLk7KZJkHpSIEHJIM19TNCwpMiMg4anm3FWkXobGDqTpUNzmoAzilgCtgLqnOtMFNAQmLgWJwBG9NIU6EkhUaevJLywE59uLFBYVUUzfnKxe9FgYo2l+bvFZJhenNtfjXLx544PVg+uO+8RTEXvj2aVhB63oh2DtYeM0O5WXt3uv6knTCBvrx1twlYFYXg8NnzKuZmZ4mj+fPd0DXeL4fZhdFnJ2jNcYkp/mXzRzevVLHRWWgTcrM3Lg+nYw4bc10nE6NXMXelrMCvzx7IJgzjs73SFbr9BbGzP4HRxOxLS2DNhoG5XpjB083WD5GGIsyTCbGb0iYZ1bjOLekvaNVR3MSHH4crjvHqbrtcmCmTjHjOU6vt67ZIl0JP8M8Uudunx8f7i5/ahZ45HObe9S/5YLbXU+fmdI7xP5oHpnCe6hBjonjtRV7fmhKgtfoqa27DouwwONublZMAvez0fg2Pr1OQfO12+ulDFdzp9HuD/sl6GN76dtQd4MADsZjIb7QlncbWkVZKZZq85KE5DFz8O5ZfM0C0lagIPrDOa2alS86bNrSumosUOjCtsQgDho2Xm4KtcRIlZJLCoYtcMRr7SFBvJpZ1LsAfQj8ncVm5kVwAAAAASUVORK5CYII=')})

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


def mm02_wait(sap,key):
    end=CONTROL.now()+SETTINGS.screen_timeout
    previous=None
    while CONTROL.now()<end:
        CONTROL.checkpoint()
        time.sleep(.2)
        frame=screenshot()
        anchor=mm02_find(frame,sap,key)
        if anchor and anchor==previous:
            mm02_guard(sap,key)
            logger.info("MM02 detected %s at %s",key,anchor)
            return frame,anchor
        previous=anchor
    raise TimeoutError("MM02 could not confirm "+key+". Check SAP messages.")


def mm02_recheck(sap,key,anchor):
    mm02_guard(sap,key)
    image=screenshot()
    if mm02_find(image,sap,key)!=anchor:
        raise RuntimeError("MM02 screen moved or changed on "+key)
    return image


def mm02_value(sap,key,anchor,rect,value,name):
    box=cs01_rect(anchor,rect)
    mm02_recheck(sap,key,anchor)
    click_rect(box,x_offset=15)
    mm02_guard(sap,key)
    copied=paste_sap_value(value,"MM02 "+name,readback=True)
    time.sleep(.2)
    frame=mm02_recheck(sap,key,anchor)
    if copied and copied.strip().upper()!=value.upper():
        raise RuntimeError("MM02 "+name+" clipboard mismatch.")
    if not copied and not exact_field(frame,box,value)[0]:
        raise RuntimeError("MM02 "+name+" could not be verified.")
    stamp=field_signature(frame,box)
    if stamp.sum()<4:
        raise RuntimeError("MM02 empty "+name)
    return frame,stamp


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


def process_mm02(sap,row):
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
    frame,stamp=mm02_value(sap,"initial",base,rect,material,"Material")
    sample=ca_material_sample(frame,base,rect,material)
    fresh=mm02_recheck(sap,"initial",base)
    if not np.array_equal(stamp,field_signature(fresh,cs01_rect(base,rect))):
        raise RuntimeError("MM02 Material changed before Enter.")
    press("enter")
    _,views=mm02_wait(sap,"views")
    mm02_recheck(sap,"views",views)
    press("enter")
    frame,org=mm02_wait(sap,"org")
    rect=(225,70,49,25)
    box=cs01_rect(org,rect)
    if exact_field(frame,box,SETTINGS.plant)[0]:
        step(f"MM02 Plant already {SETTINGS.plant}")
        stamp=field_signature(frame,box)
    else:
        frame,stamp=mm02_value(sap,"org",org,rect,SETTINGS.plant,"Plant")
    if not np.array_equal(stamp,field_signature(mm02_recheck(sap,"org",org),box)):
        raise RuntimeError("MM02 Plant changed before Enter.")
    press("enter")
    frame,data=mm02_wait(sap,"data")
    box=cs01_rect(data,(140,238,409,25))
    current=ca_material_sample(frame,data,(140,238,409,25),material)
    if sample is None or current is None or not all(
            cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0]>=.97 for a,b in zip(sample,current)):
        if not exact_field(frame,box,material)[0]:
            raise RuntimeError("MM02 data screen material mismatch.")
    before,button=mm02_wait(sap,"tabs")
    if mm02_find(before,sap,"data")!=data or not np.array_equal(field_signature(frame,box),field_signature(before,box)):
        raise RuntimeError("MM02 material screen changed.")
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
            raise RuntimeError(f"MM02 cannot verify {key}. No save.")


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


def pv_mrp(sap,data,original,material):
    image,anchor=mm02_wait(sap,"mrp4")
    if anchor!=data or mm02_find(image,sap,"data")!=data:
        raise RuntimeError("MM02 MRP 4 window changed.")
    if SETTINGS.plant==PLANT:
        pv_require(image,data,"plant")
    elif not exact_field(image,cs01_rect(data,(140,292,49,25)),SETTINGS.plant)[0]:
        raise RuntimeError(f"MM02 MRP 4 Plant {SETTINGS.plant} not verified. No save.")
    field=cs01_rect(data,(140,238,409,25))
    if not np.array_equal(field_signature(original,field),field_signature(image,field)):
        if not exact_field(image,field,material)[0]:
            raise RuntimeError("MM02 MRP 4 material mismatch.")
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
    raise TimeoutError("MM02 overview still open. No save.")


def pv_create(sap,material,data,original):
    today=datetime.now().strftime("%d.%m.%Y")
    step(f"MM02 {material}: MRP 4, Production Versions, plant {SETTINGS.plant}")
    pv_mrp(sap,data,original,material)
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
    fields=[(234,55,"E001","Production Version"),(300,55,"Lackieren LB","Description"),
            (240,190,today,"Valid From"),(650,190,"31.12.9999","Valid To"),
            (235,379,"1","Alternative BOM"),(554,379,"Z","BOM Usage")]
    for x,y,value,label in fields:
        image=mm02_recheck(sap,"details",details)
        pv_require(image,details,"check")
        pv_click(sap,"details",details,x,y)
        mm02_guard(sap,"details")
        paste_sap_value(value,"MM02 "+label)
    image=mm02_recheck(sap,"details",details)
    pv_verify(image,details,today)
    return pv_check_and_save(sap,material,data,original,details,today,prior_count)


def pv_compare_report(original,data,material,target):
    source=np.asarray(pv_crop(original,data,(144,242,10*len(material),16)).convert("L"))
    if source.shape!=target.shape or any(
            cv2.matchTemplate(a,b,cv2.TM_CCOEFF_NORMED)[0,0]<.93
            for a,b in zip(np.array_split(source,len(material),axis=1),
                           np.array_split(target,len(material),axis=1))):
        raise RuntimeError("MM02 BOM report material differs from MRP 4.")


def pv_resume_pending(sap,material,active):
    data=mm02_find(active,sap,"data")
    if not data:
        raise RuntimeError("MM02 resume could not identify material screen.")
    title=pv_crop(active,data,(96,95,940,37)).convert("L")
    for scale in (1,2,3):
        line=pytesseract.image_to_string(title.resize((940*scale,37*scale)),lang="eng",config="--psm 7")
        match=re.search(r"change\s+material\s+([^\s(]+)",line,re.I)
        if match and match.group(1).upper()==material.upper():
            break
    else:
        raise RuntimeError("MM02 resume cannot verify the material in the SAP title.")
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
    step("MM02 E001 details verified. Checking BOM.")
    pv_click(sap,"details",details,759,55)
    report,anchor=mm02_wait(sap,"report")
    pv_require(report,anchor,"report_version","report_bom","bom","close")
    if SETTINGS.plant==PLANT:
        pv_require(report,anchor,"report_plant")
    elif not exact_field(report,cs01_rect(anchor,(593,78,49,24)),SETTINGS.plant)[0]:
        raise RuntimeError(f"MM02 BOM report Plant {SETTINGS.plant} not verified. No save.")
    # Confirm each report character from the already verified MRP 4 material.
    width=10*len(material)

    target=np.asarray(pv_crop(report,anchor,(106,82,width,16)).convert("L"))
    if original is not None:
        pv_compare_report(original,data,material,target)
    if (np.asarray(pv_crop(report,anchor,(106+width,82,10,16)).convert("L"))<135).sum()>4:
        raise RuntimeError("MM02 unexpected material suffix on BOM report.")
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
    pv_verify(image,details,today)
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
    if pv_confirmed(old,material):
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
            return "ok"
    raise TimeoutError("MM02 save unconfirmed. Verify E001 in SAP before retrying.")


def _batch_plan(rows, settings):
    """Collect per-row validation failures without invalidating unrelated rows."""
    from dataclasses import replace
    first=max(FIRST_DATA_ROW,settings.first_row)
    last=min(len(rows),settings.last_row or len(rows))
    if settings.last_row and settings.last_row<first:
        raise ValueError("End row must be at least the start row.")
    plan=[]
    for number in range(first,last+1):
        row=rows[number-1]
        if not cell(row,0) or (settings.skip_done and cell(row,11)):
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


def _row_error(rows,bom,number,name,reason,stopped=False):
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
    pending_rows=rows.copy()
    pending_rows[number-1]=updated
    save_csv_rows(pending_rows,bom)
    row[:]=updated
    EVENTS.emit("row",row=number,status=row[11],marks=[cell(row,n) for n in range(12,17)])
    logger.error("CSV row %d: %s",number,row[11])


def _next_material_ready(sap,failed_step):
    """Dismiss only a recognized, non-saving dialog belonging to this session."""
    step("Checking SAP before the next material")
    for attempt in range(6):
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
            "select object to be copied","/200 error","/200 information")):
            break
        if foreground_title()!=(handle,title):
            continue
        logger.info("Leaving %s dialog after %s error",title,failed_step)
        press("esc")
        time.sleep(.45)
    raise RuntimeError(f"Resolve SAP dialog '{title}' before continuing. No automatic confirmation sent.")


def run(settings=None, *, prepared=False):
    global SAP_WINDOW, SETTINGS, CSV_SIGNATURE, SAVE_CHECKPOINT
    if settings is not None:
        SETTINGS=settings
    if not prepared:
        CONTROL.reset()
    SAP_WINDOW=None
    summary=dict(processed=0,failed=0,visited=0,total=0,error_200=0,mm01=0,mmsc=0,
                 cs01=0,ca01=0,mm02=0,stopped=False)
    EVENTS.emit("state",state="running")
    handlers=(process_material,process_storage_locations,process_cs01,process_ca01,process_mm02)
    try:
        CONTROL.checkpoint()
        if not any(getattr(SETTINGS,"run_"+code.lower()) for code in STEP_NAMES):
            raise RuntimeError("Select at least one transaction.")
        validate_sap_settings(SETTINGS)
        SETTINGS.plant=SETTINGS.plant.strip().upper()
        SETTINGS.ca01_status=SETTINGS.ca01_status.strip().upper()
        CSV_SIGNATURE=csv_signature(Path(SETTINGS.csv_file))
        rows,has_bom=load_csv_rows()
        items=_batch_plan(rows,SETTINGS)
        summary["total"]=len(items)
        EVENTS.emit("progress",done=0,total=len(items),success=0,failed=0)
        if not items:
            step("No pending materials in this range")
            return summary
        configure_tesseract()
        sap=find_sap_window()
        SAP_WINDOW=sap
        maximize_sap(sap)
        bring_to_front(sap)
        CONTROL.checkpoint()
        save_csv_rows(rows,has_bom)
        need_reset=None
        uncertain=set()
        for index,(number,row,invalid) in enumerate(items,1):
            CONTROL.checkpoint()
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
            try:
                EVENTS.emit("current",row=number,material=material,transaction=name,index=index,total=len(items))
                if invalid:
                    raise RuntimeError(invalid)
                for i,enabled in enumerate(planned_steps(row)):
                    if not enabled:
                        continue
                    name=STEP_NAMES[i]
                    EVENTS.emit("current",row=number,material=material,transaction=name,index=index,total=len(items))
                    EVENTS.emit("row",row=number,status="Running "+name)
                    step(f"{name} · {material}")
                    def checkpoint():
                        nonlocal writing
                        CONTROL.checkpoint()
                        writing=True
                        write_progress(rows,has_bom,number,"Review save "+name+" - awaiting SAP confirmation")
                        writing=False
                    SAVE_CHECKPOINT=checkpoint
                    CONTROL.checkpoint()
                    if csv_signature(Path(SETTINGS.csv_file))!=CSV_SIGNATURE:
                        raise OSError("CSV changed outside this batch.")
                    if i!=0 and "last data screen reached" in normalize(foreground_title()[1]):
                        raise RuntimeError("MM01 save dialog is still open. Resolve it in SAP before continuing.")
                    if i==1 and mmsc_timed_out(review_notes(cell(row,11)).get("MMSC")):
                        result=recover_mmsc(number,row)
                    elif i==0 and waiting_for_yes(review_notes(cell(row,11)).get("MM01")):
                        result=resume_mm01_save(cell(row,0))
                    else:
                        result=handlers[i](sap,row)
                    if result!="ok":
                        summary["error_200"]+=int(result=="error")
                        raise RuntimeError(f"SAP returned {result!r}. Check SAP and the log.")
                    if name not in review_notes(cell(row,11)):
                        raise RuntimeError("No save checkpoint recorded.")
                    writing=True
                    write_progress(rows,has_bom,number,STEP_COMMENTS[i],i)
                    writing=False
                    summary[name.lower()]+=1
                    SAVE_CHECKPOINT=None
                complete=True
            except AutomationStopped:
                _row_error(rows,has_bom,number,name,"Stopped by user",True)
                raise
            except Exception as exc:
                failed=True
                summary["failed"]+=1
                logger.exception("Row %s · %s · %s failed",number,material,name)
                shot=save_error_screenshot(number,name)
                if shot and hasattr(exc,"__dict__"):
                    exc.screenshot_saved=True
                    exc.screenshot_path=str(shot)
                if hasattr(exc,"__dict__"):
                    exc.row_context=(number,material,name)
                EVENTS.emit("failure",row=number,material=material,transaction=name,
                            message=str(exc),path=str(shot or ""))
                if writing or isinstance(exc,(PermissionError,FileNotFoundError)):
                    raise
                _row_error(rows,has_bom,number,name,str(exc))
                if not SETTINGS.continue_on_error or not isinstance(exc,(ValueError,RuntimeError,TimeoutError)) or type(exc).__name__=="FailSafeException":
                    raise
                if shot is None:
                    raise RuntimeError("Error screenshot could not be saved. Check the logs folder.") from exc
                if not invalid:
                    need_reset=name
                    uncertain.add(material.upper())
                step(f"Row {number} failed at {name}. Remaining steps skipped.")
            finally:
                SAVE_CHECKPOINT=None
                summary["visited"]=index
                if complete:
                    summary["processed"]+=1
                EVENTS.emit("progress",done=index,total=len(items),success=summary["processed"],failed=summary["failed"])
            CONTROL.checkpoint()
            if not failed and SETTINGS.stop_after_success:
                break
    except AutomationStopped:
        summary["stopped"]=True
        logger.warning("Stopped by user. SAP left open.")
    except Exception:
        summary["stopped"]=True
        raise
    finally:
        EVENTS.emit("state",state="idle")
        logger.info("Summary: %s",summary)
        CSV_SIGNATURE=None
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

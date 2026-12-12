"""FPGA-board designs: list them, load one into the FPGA, keep a visitor's upload.

Nothing here writes to the demo board's filesystem (Tim, 2026-10-05: nothing at all may write to the Tiny
Tapeout boards). Every design is a file on the Pi: the demos in the package's demos directory, the VGA
library's entries the site pushed (library.py), and uploads in the daemon's own uploads directory. A name is a
demo first, then a library entry, then an upload. Loading one sends its bytes over the REPL into a buffer in
the RP2350's memory and has the SDK's own loader clock that buffer into the iCE40, so the board's state
afterwards is what the SDK's ``tt.shuttle.<design>.enable()`` leaves (``tt.shuttle.enabled`` names the
design), and no file is involved. The files an older daemon copied to the board's /bitstreams are left
alone: not read, not removed.

Clocks. A load ends in the SDK applying the design's clock: the one the load gave, or BitStream's default of 100 Hz
when it gave none. A design whose name has a section of its own in the board's config.ini gets that section's
clock_frequency instead (``tt_um_factory_test`` has 10 Hz there), so what runs after a load without a clock_hz is
100 Hz or that. A demo or library design gets the clock of the request and nothing else. An upload keeps the clock
it was last loaded with successfully, in the uploads directory on the Pi (``<name>.clock``, beside ``<name>.bin``
and naming that upload file; never on the board): ``GET /designs`` gives it as ``clock_hz`` (null: none was given),
an enable without one uses it, an enable with one uses that and stores it once the load has succeeded, and only
if the upload is still the file that was loaded. The answer says ``clock_kept`` then, false when it could not be
written (the design runs all the same). A new upload under the name, or an upload removed to make room, loses it,
and a clock file that could not be removed is never read for the new upload. A file that is damaged or hostile is
no clock, and is logged. A clock is at most CLOCK_HZ_MAX (125 MHz, what the SDK's PWM clock can make). After the
SDK's clock call the board says what clock the SDK reports (``tt.auto_clocking_freq``): that is the answer's
``clock_hz_actual``, and the daemon compares it with the one asked for (CLOCK_TOLERANCE_REL): a mismatch, or a
clock call that raised, is ClockNotSet (502 "clock not set"). The design is loaded then and `tt.shuttle.enabled`
names it, the ui_in pins are driven as for any load, and nothing is stored, so the next load needs no power
cycle. Below 3 Hz the SDK's PIO clock gives no read-back, so nothing is compared there and
``clock_hz_actual`` is null.

Board-side facts (TT SDK 3.1.0; the boards run 3.1.1, whose demoboard.py is the same; FPGA breakout):
``tt.shuttle.enable(design)`` resets the pins, records
``tt.shuttle.enabled`` and calls ``ttboard.fpga.fabricfoxv2.spi_transferPIO(design.file)``, which opens that
path with the module's ``open`` and reads 128 bytes at a time; ``tt.clock_project_PWM(hz)`` sets the clock. The
SDK's ``tt`` object exists only after the board's own main.py has run: a raw-REPL soft reset (mpremote, the
boot check) leaves the board without it. Loading then does what the Commander does when the SDK does not
answer: it soft-resets the board from the friendly REPL, which runs main.py.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path

from fpgas_tt import library
from fpgas_tt.repl import ReplBusy, ReplError, ReplRunner
from fpgas_tt.rpregs import GPIO_OE_EXPR

log = logging.getLogger(__name__)

DEMOS_DIR_DEFAULT = Path("/usr/share/fpgas-tt/demos")
# Uploads live on the Pi, in the service's StateDirectory (debian/fpgas-tt.service).
UPLOADS_DIR_DEFAULT = Path("/var/lib/fpgas-tt/uploads")
MAX_BITSTREAM_BYTES = 256 * 1024
MAX_UPLOADS = 16
NAME_RE = re.compile(r"^[a-z0-9_]{1,40}\Z")  # \Z, not $: a trailing newline is not part of a name
ICE40_PREAMBLE = b"\x7e\xaa\x99\x7e"
PREAMBLE_WINDOW = 64
CHUNK = 1024  # raw bytes per REPL step (1368 base64 chars on the wire)
META_FIELDS = ("title", "author", "description", "docs_url", "repo_url")
# enable_design's overall REPL-session deadline: the site proxy in front of this daemon has its own read
# timeouts (30s/45s), so the whole load (sending the bitstream, the SPI transfer, the clock) has to fail
# cleanly before the shorter of those would reset the connection.
ENABLE_OVERALL_TIMEOUT = 25.0
# A Run that had to wait for the board (the idle display had it) with less than this left of its deadline is
# told the board is busy at once, instead of starting a load it cannot finish.
ENABLE_LEAST = 8.0
# The name the SDK is given for the design the daemon itself streams into a board nobody is using (idle.py).
# It is not a design of the Pi's gallery, so no upload may take it: a page marks as running the listed design
# whose name the SDK gives.
IDLE_NAME = "idle_display"
# Ruling BA: ui_in pins are tied to uio on the Welland HAT, so only a library entry, whose mask the harness
# published, may have them driven.
UI_IN_LIBRARY_ONLY = "ui_in is only for VGA library designs"
# A clock is read back after the SDK has set it, and must be what was asked for within this tolerance: the larger
# of 1 Hz (the SDK's own threshold for logging "requested" and "actual" apart) and 1.5 % of the clock. The
# SDK cannot make every clock exactly (SDK 3.1.0; the boards run 3.1.1, whose demoboard.py is the same). It picks
# the RP system clock in steps of 1 MHz, and of 2 MHz above 136 MHz (`_get_best_rp2040_freq`), and for a clock
# above 68 MHz the only divisor is 2, so the system clock is twice the clock rounded down to a 2 MHz step: the
# clock made is lower by up to 1 MHz, which is (f - 68 MHz) / f for f between 68 and 69 MHz and at most 1/69 =
# 1.449 % (68.9 MHz runs at 68 MHz). Below 68 MHz the SDK's search finds a divisor within 0.8 % (25.175 MHz runs
# at 25.25 MHz, 0.30 % off). tests/test_designs.py runs the SDK's arithmetic (copied into tests/fakerepl.py) over
# 20 000 clocks and every clock from 68 to 70 MHz and checks both bounds. 1.5 % is above the worst case. It is
# far below what a clock that was not set shows (the old clock, or none, differs by orders of magnitude), except
# for an old clock within 1.5 % of the new one, which cannot be told apart and is not claimed to be.
CLOCK_TOLERANCE_REL = 0.015
CLOCK_TOLERANCE_ABS_HZ = 1
# Below this the SDK clocks with a PIO state machine and not with the PWM. `tt.auto_clocking_freq` then only
# gives back the value the PIO clock was started with: it is not a measurement, so nothing is compared and
# no check is claimed (a clock call that raises is still an error).
PIO_CLOCK_BELOW_HZ = 3
# The clocks a load may ask for, in Hz. The most is what the board can make, not what looks round: the SDK's
# `clock_project_PWM` (SDK 3.1.0) runs the RP system clock at twice the asked frequency (it needs a divider of at
# least 2) and that clock stops at 250 MHz, so 125 MHz is the most. Above it the SDK logs an error and goes on
# with whatever clock it had (or none): it neither raises nor says so, so the daemon refuses such a clock
# before it touches the board. Nothing in this repository checks a demo's or a library entry's own clock (the
# demo index's `clock_hz` is only listed, the library's metadata is the site's); the clock of a load is checked
# here, whoever asked for it. The demos' own clocks come from their packages, not from this repository.
CLOCK_HZ_MIN, CLOCK_HZ_MAX = 1, 125_000_000
# An upload's clock is kept beside it, in the uploads directory, as `<name>.clock`: a name never has a dot, so
# this is never an upload's name (an upload is `<name>.bin`), and it is never read as a design.
CLOCK_SUFFIX = ".clock"
CLOCK_FILE_MAX_BYTES = 256  # `{"clock_hz": 125000000}` is 23; a bigger file is not one of ours

class ValidationError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class DesignNotFound(Exception):
    pass


class ClockNotSet(ReplError):
    """The design is loaded (the SDK names it as enabled) but the clock the board runs is not the one asked for.
    A ReplError, so the server answers 502 with the detail, which says what was asked and what runs."""


# -- board output parsing (a stray print, interference, or a corrupt board
# reply must surface as a REPL failure, never an unhandled ValueError) --
def _parse_json(out: str):
    try:
        return json.loads(out)
    except (ValueError, TypeError) as exc:
        raise ReplError("board returned unparseable output", out) from exc


# -- demo index --
def load_demo_index(demos_dir: Path) -> dict[str, dict]:
    path = Path(demos_dir) / "index.json"
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as exc:
        log.warning("demos: %s is unreadable (%s); treating the demo index as empty", path, exc)
        return {}
    out: dict[str, dict] = {}
    for d in doc.get("demos", []) if isinstance(doc, dict) else []:
        if not isinstance(d, dict):
            continue
        name = d.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            log.warning("demos: %s: dropping entry with an invalid name %r", path, name)
            continue
        out[name] = d
    return out


def _meta(
    name: str, demos: dict[str, dict], library_sizes: dict[str, int], upload_clocks: dict[str, int | None]
) -> dict:  # fmt: skip
    """A listed design. `name` is a demo when the demo is really here (design_names), else a library entry,
    else an upload, whose `clock_hz` is the one it was last loaded with (None: none was given). A library entry
    has an upload's "unknown" placeholders, plus its size: its real metadata
    is in the site's copy of the library index, never here."""
    d = demos.get(name)
    if d is not None:
        return {"name": name, **{k: d.get(k, "") for k in META_FIELDS}, "clock_hz": d.get("clock_hz"),
                "pinout": d.get("pinout") or {}, "source": "demo"}
    unknown = {"name": name, "title": "", "author": "", "description": "", "docs_url": "", "repo_url": "",
               "clock_hz": None, "pinout": {}}
    if name in library_sizes:
        return {**unknown, "source": "library", "size": library_sizes[name]}
    return {**unknown, "source": "upload", "clock_hz": upload_clocks.get(name)}


# -- validation --
def check_name_free(name: str, demo_names: set[str]) -> None:
    """Refuse a name no upload or library entry may take: a demo's, or the idle display's."""
    if name in demo_names:
        raise ValidationError(f"{name} is a demo name; pick another", 409)
    if name == IDLE_NAME:
        raise ValidationError(f"{name} is the daemon's own name for its idle display; pick another", 409)


def validate_bitstream(
    name: str, data: bytes, demo_names: set[str], library_names: set[str] | frozenset[str] = frozenset()
) -> None:
    """Refuse a bitstream the Pi must not keep under `name`. `library_names` are the library entries kept
    here: an upload may not take one (a library push may, since it is the entry itself)."""
    if not NAME_RE.match(name or ""):
        raise ValidationError("name must match ^[a-z0-9_]{1,40}$")
    check_name_free(name, demo_names)
    if name in library_names:
        raise ValidationError(f"{name} is a VGA library design; pick another", 409)
    if len(data) > MAX_BITSTREAM_BYTES:
        raise ValidationError(f"bitstream too large ({len(data)} bytes, limit {MAX_BITSTREAM_BYTES})")
    if ICE40_PREAMBLE not in data[:PREAMBLE_WINDOW + len(ICE40_PREAMBLE)]:
        raise ValidationError("not an iCE40 bitstream (preamble 7E AA 99 7E missing in the first 64 bytes)")


# -- the Pi's own store --
_STORE_LOCK = threading.Lock()


def _demo_file(demos_dir: Path, name: str) -> Path:
    return Path(demos_dir) / f"{name}.bin"


def _upload_file(uploads_dir: Path, name: str) -> Path:
    return Path(uploads_dir) / f"{name}.bin"


def _clock_file(uploads_dir: Path, name: str) -> Path:
    return Path(uploads_dir) / f"{name}{CLOCK_SUFFIX}"


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def read_clock(uploads_dir: Path, name: str) -> int | None:
    """The clock upload `name` was last loaded with, in Hz, or None when none was kept. A file that is not a
    plain file of ours (a link, a directory, too big, not JSON, no integer `clock_hz` from 0 to CLOCK_HZ_MAX) is
    no clock, and is logged."""
    if not NAME_RE.match(name or ""):
        return None
    path = _clock_file(uploads_dir, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("uploads: %s cannot be read (%s); no clock", path, exc)
        return None
    if not stat.S_ISREG(st.st_mode):
        log.warning("uploads: %s is not a plain file; no clock", path)
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as f:
            raw = f.read(CLOCK_FILE_MAX_BYTES + 1)
        if len(raw) > CLOCK_FILE_MAX_BYTES:
            raise ValueError("too big")
        doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
        hz = doc.get("clock_hz") if isinstance(doc, dict) else None
        if isinstance(hz, bool) or not isinstance(hz, int) or not 0 <= hz <= CLOCK_HZ_MAX:
            raise ValueError(f"clock_hz is {hz!r}")
    except (OSError, ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
        log.warning("uploads: %s is damaged (%s); no clock", path, exc)
        return None
    # The clock names the file it was kept for. One that could not be removed when its upload was replaced (or
    # was put back) is not given to the new upload: the clock of a new design is forgotten, whatever happened
    # to the file.
    now = _stamp(_upload_file(uploads_dir, name))
    if now is None or doc.get("upload") != list(now):
        log.warning("uploads: %s is the clock of an earlier upload; no clock", path)
        return None
    return hz


def _stamp(path: Path) -> tuple[int, int, int] | None:
    """Which file `path` is, so that a clock is kept only for the very file that was loaded: a new upload under
    the same name is a new file."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _forget_clock(uploads_dir: Path, name: str) -> bool:
    """Remove the clock of `name`; whether it is gone. A link is removed, never followed. What cannot be removed (a
    directory, a file that may not be removed) is logged and left: it must not fail an upload that is stored, and
    `read_clock` does not give it to a new upload."""
    path = _clock_file(uploads_dir, name)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("uploads: %s cannot be removed (%s); it is never read for another upload", path, exc)
        return False
    return True


def _write_clock_locked(uploads_dir: Path, name: str, hz: int, stamp: tuple[int, int, int]) -> None:
    fd, tmp = tempfile.mkstemp(dir=uploads_dir, prefix=f".{name}{CLOCK_SUFFIX}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"clock_hz": int(hz), "upload": list(stamp)}, f)
        os.replace(tmp, _clock_file(uploads_dir, name))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_clock(uploads_dir: Path, name: str, hz: int, *, stamp: tuple[int, int, int] | None = None) -> bool:
    """Keep `hz` as the clock of upload `name`, whole or not at all, naming the upload file it is for. With `stamp`
    (from `_read_design`) only if the upload is still the file that was loaded; without an upload there is
    nothing to keep it for. Returns whether it was kept; raises OSError when it could not be written."""
    uploads_dir = Path(uploads_dir)
    with _STORE_LOCK:
        now = _stamp(_upload_file(uploads_dir, name))
        if now is None or (stamp is not None and now != stamp):
            return False
        _write_clock_locked(uploads_dir, name, hz, now)
        return True


def _upload_names(uploads_dir: Path) -> list[str]:
    try:
        files = os.listdir(uploads_dir)
    except FileNotFoundError:
        return []
    return sorted(f[:-4] for f in files if f.endswith(".bin") and NAME_RE.match(f[:-4]))


def has_upload(uploads_dir: Path, name: str) -> bool:
    return NAME_RE.match(name or "") is not None and _upload_file(uploads_dir, name).is_file()


def _demos_here(demos_dir: Path) -> set[str]:
    demos = load_demo_index(demos_dir)
    here = {n for n in demos if _demo_file(demos_dir, n).is_file()}
    missing = sorted(set(demos) - here)
    if missing:
        log.warning("demos: listed in index.json but the bitstream is missing: %s", ", ".join(missing))
    return here


def design_names(demos_dir: Path, uploads_dir: Path, *, library_dir: Path | None = None) -> list[str]:
    """Every design this Pi can load: a demo whose bitstream is here, every library entry kept here, and
    every upload."""
    lib = library.names(library_dir) if library_dir is not None else set()
    # the same rule as design_file: a name is hidden only by a demo that is really here, or by a library entry
    # that is really here; each name is listed once, as the source a load would read
    return sorted(_demos_here(demos_dir) | lib | set(_upload_names(uploads_dir)))


def design_file(demos_dir: Path, uploads_dir: Path, name: str, *, library_dir: Path | None = None) -> Path:
    """The file of design `name` on this Pi: a demo first, then a library entry, then an upload. Uploads are
    refused a demo's name and a cached library id, and a push is refused a demo's name, so a name taken twice
    is a file put there by hand, or an upload made before the library entry was pushed."""
    if not NAME_RE.match(name or ""):
        raise DesignNotFound(name)
    if name in load_demo_index(demos_dir) and _demo_file(demos_dir, name).is_file():
        return _demo_file(demos_dir, name)
    if library_dir is not None and name in library.names(library_dir):
        return library.bin_path(library_dir, name)
    if _upload_file(uploads_dir, name).is_file():
        return _upload_file(uploads_dir, name)
    raise DesignNotFound(name)


def store_upload(uploads_dir: Path, name: str, data: bytes, keep: int = MAX_UPLOADS) -> list[str]:
    """Keep upload `name` on the Pi, and at most `keep` uploads in all: the names of the oldest ones removed
    to make room. The file appears under its name whole or not at all."""
    uploads_dir = Path(uploads_dir)
    with _STORE_LOCK:  # one upload at a time: two making room at once would remove each other's files
        uploads_dir.mkdir(parents=True, exist_ok=True)
        _forget_clock(uploads_dir, name)  # a new upload is a new design: before it appears, never after
        fd, tmp = tempfile.mkstemp(dir=uploads_dir, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, _upload_file(uploads_dir, name))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        others = [n for n in _upload_names(uploads_dir) if n != name]
        others.sort(key=lambda n: (_upload_file(uploads_dir, n).stat().st_mtime, n))
        evicted = others[: max(0, len(others) - (keep - 1))]
        for n in evicted:
            _forget_clock(uploads_dir, n)
            _upload_file(uploads_dir, n).unlink(missing_ok=True)
        _drop_orphan_clocks(uploads_dir)
        return evicted


def _drop_orphan_clocks(uploads_dir: Path) -> None:
    """Under the lock: a clock whose upload is not here (a store cut short) is removed."""
    files = set(os.listdir(uploads_dir))
    for f in files:
        base = f[: -len(CLOCK_SUFFIX)]
        if f.endswith(CLOCK_SUFFIX) and NAME_RE.match(base) and f"{base}.bin" not in files:
            _forget_clock(uploads_dir, base)


# -- snippets --
# What the board's SDK has loaded. None of this touches a file. `tt` is missing after a raw-REPL soft reset
# until the board's main.py has run again, and is None when a start of the SDK was cut short (its main.py sets
# `tt = None` before it builds the board): both read as "nothing loaded", not as a failure.
ENABLED_CODE = (
    "import json\n"
    "_fo_tt = globals().get('tt')\n"
    "_fo_en = _fo_tt.shuttle.enabled if _fo_tt is not None else None\n"
    "print(json.dumps({'enabled': _fo_en.name if _fo_en else None}))\n"
)

# Asked first when loading: is the SDK's `tt` object there?
SDK_CODE = "print('sdk' if globals().get('tt') is not None else 'nosdk')\n"
# The SDK's last boot line (its main.py prints it once the board object is built).
SDK_STARTED = "tt.sdk_version="
# Starting the SDK: the board's own main.py takes about 2 s on a v3 demo board.
SDK_START_TIMEOUT = 10.0

# Before the buffer is made: whatever an earlier load that was cut short left behind is let go first, so two
# buffers never have to fit in the board's memory at once.
BUFFER_CODE = """\
_fo_buf = None
_fo_reader = None
_fo_d = None
import gc, binascii
gc.collect()
_fo_buf = bytearray(__SIZE__)
_fo_n = 0
print('buffer')
"""

# The SDK's loader reads its bitstream with `open(path, 'rb')` and `.read(128)`. For the one load, the loader
# module's own `open` is this reader over the buffer in memory; it is taken away again whatever happens
# (deleting a module attribute that is not there is a KeyError on MicroPython, an AttributeError on CPython). The
# buffer is checked against the Pi's SHA-256 before anything is loaded. The SDK names the design as enabled
# before it has transferred it, and its loader prints an OSError instead of raising it: so a load that failed
# once the FPGA was touched, or did not read every byte, leaves `tt.shuttle.enabled` as None, never the design's
# name. A load refused before that (an incomplete or damaged buffer) leaves the running design, and its name,
# as they were. Once the buffer is known good, and before the FPGA is touched, the ui_in pins are released
# (RELEASE_CODE); only after the load and its clock, and only when it succeeded, are the ui_in_mask bits driven
# (DRIVE_CODE). Nothing here sets `tt.mode` or stops the project clock (spec Ruling AD).
LOAD_CODE = """\
import gc, binascii, hashlib
import ttboard.fpga.fabricfoxv2 as _fo_loader
from ttboard.fpga.fpga_mux import BitStream as _fo_BitStream
class _fo_Reader:
    def __init__(self, buf):
        self.buf = memoryview(buf)
        self.at = 0
    def read(self, n):
        data = bytes(self.buf[self.at:self.at + n])
        self.at += len(data)
        return data
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
try:
    del _fo_loader.open
except (AttributeError, KeyError):
    pass
_fo_ok = False
_fo_touched = False
try:
    if _fo_n != __SIZE__:
        raise ValueError('bitstream incomplete: %d of __SIZE__ bytes' % _fo_n)
    if binascii.hexlify(hashlib.sha256(_fo_buf).digest()).decode() != __SHA256__:
        raise ValueError('the bitstream did not arrive as it was sent')
__RELEASE__    _fo_reader = _fo_Reader(_fo_buf)
    _fo_loader.open = lambda path, mode='rb': _fo_reader
    _fo_touched = True
    tt.shuttle.enable(_fo_BitStream(tt.shuttle, __PATH__, __NAME__, -1))
    if _fo_reader.at != __SIZE__:
        raise ValueError('the loader read %d of __SIZE__ bytes' % _fo_reader.at)
    _fo_ok = True
finally:
    try:
        del _fo_loader.open
    except (AttributeError, KeyError):
        pass
    _fo_buf = None
    _fo_reader = None
    gc.collect()
    if _fo_touched and not _fo_ok:
        tt.shuttle.enabled = None
__CLOCK____DRIVE__print('enabled')
"""


# After the load, when a clock was asked for: the SDK's own call, then what the board says runs (`tt.is_auto_clocking`
# and `tt.auto_clocking_freq`: the PWM's own frequency, read from the PWM object) as a `clock=` line, with the
# call's exception if it raised. The design is loaded by then (`tt.shuttle.enabled` names it), so none of this
# raises: the daemon decides what a clock that was not set means. Below 3 Hz the clock is a PIO clock that gives
# no measurement, so only the call is made (`actual` null).
CLOCK_CODE = (
    "import json\n"
    "_fo_clock_err = None\n"
    "try:\n"
    "    tt.clock_project_PWM(__HZ__)\n"
    "except Exception as _fo_e:\n"
    "    _fo_clock_err = type(_fo_e).__name__ + ': ' + str(_fo_e)\n"
)
CLOCK_READ_CODE = (
    "_fo_clock_now = None\n"
    "try:\n"
    "    _fo_clock_now = int(tt.auto_clocking_freq) if tt.is_auto_clocking else 0\n"
    "except Exception as _fo_e:\n"
    "    _fo_clock_err = _fo_clock_err or 'read-back: ' + type(_fo_e).__name__ + ': ' + str(_fo_e)\n"
)
CLOCK_SAY_CODE = "print('clock=' + json.dumps({'error': _fo_clock_err, 'actual': _fo_clock_now}))\n"


def clock_code(clock_hz: int | None) -> str:
    """The board-side steps for the clock of a load, or nothing when none was asked for."""
    if clock_hz is None:
        return ""
    code = CLOCK_CODE.replace("__HZ__", str(int(clock_hz)))
    if clock_hz >= PIO_CLOCK_BELOW_HZ:
        return code + CLOCK_READ_CODE + CLOCK_SAY_CODE
    return code + "_fo_clock_now = None\n" + CLOCK_SAY_CODE


def clock_matches(asked: int, actual: int) -> bool:
    return abs(actual - asked) <= max(CLOCK_TOLERANCE_ABS_HZ, asked * CLOCK_TOLERANCE_REL)


def ui_in_guard(indent: int, held: str) -> str:
    """The SDK's contention guard for one ui_in pin, each line indented by `indent` spaces: the pin is made an
    input with the pull-down, and a pin that still reads high is added to the list `held` and skipped. The caller
    has bound `_fo_p` and `_fo_i`, imported `Pin` and `time`, and is inside a `for` loop. SAFE_CODE and DRIVE_CODE
    both use it."""
    lines = (
        "_fo_p.mode = Pin.IN",
        "_fo_p.pull = Pin.PULL_DOWN",
        "time.sleep_ms(5)",
        "if _fo_p():",
        f"    {held}.append(_fo_i)",
        "    continue",
    )
    return "".join(" " * indent + line + "\n" for line in lines)


# Inside LOAD_CODE's `try`, after the hash check and before the FPGA is touched (spec Ruling AF). `_fo_ui_driven`
# is the board-side list of the ui_in bits the daemon drove for the previous load. Such a pin that the chip's
# GPIO_OE says it still drives is first set low for 1 ms, which discharges the pad (RP2350-E9); then it is an
# input with the pull-down. The other pins released (__EXTRA__: on a library load, the bits outside its
# ui_in_mask) go straight to an input with the pull-down and are never made an output.
RELEASE_CODE = (
    "    import machine, time, json\n"
    "    from machine import Pin\n"
    # only ints 0..7: a list damaged by hand cannot wedge every later load
    "    _fo_prev = [i for i in (globals().get('_fo_ui_driven') or []) if isinstance(i, int) and 0 <= i < 8]\n"
    "    _fo_oe = machine.mem32[" + GPIO_OE_EXPR + "]\n"
    "    for _fo_i in _fo_prev:\n"
    "        _fo_p = getattr(tt.pins, 'ui_in%d' % _fo_i)\n"
    "        if _fo_oe >> _fo_p.gpio_num & 1:\n"
    "            _fo_p.raw_pin.value(0)\n"
    "            time.sleep_ms(1)\n"
    "        _fo_p.mode = Pin.IN\n"
    "        _fo_p.pull = Pin.PULL_DOWN\n"
    "    _fo_inputs = [_fo_i for _fo_i in __EXTRA__ if _fo_i not in _fo_prev]\n"
    "    for _fo_i in _fo_inputs:\n"
    "        _fo_p = getattr(tt.pins, 'ui_in%d' % _fo_i)\n"
    "        _fo_p.mode = Pin.IN\n"
    "        _fo_p.pull = Pin.PULL_DOWN\n"
    "    _fo_ui_driven = []\n"
    "    print('released=' + json.dumps({'released': _fo_prev, 'inputs': _fo_inputs}))\n"
)

# After the load and its clock, reached only when the load succeeded: each bit of __MASK__ that does not read
# high with the pull-down gets its latch set to its bit of __UI_IN__ and only then becomes an output. Only these
# bits are recorded in `_fo_ui_driven`.
DRIVE_CODE = (
    "from machine import Pin\n"
    "import time, json\n"
    "_fo_tt = tt\n"
    "_fo_held = []\n"
    "_fo_ui_driven = []\n"
    "for _fo_i in range(8):\n"
    "    if not (__MASK__ >> _fo_i) & 1:\n"
    "        continue\n"
    "    _fo_p = getattr(_fo_tt.pins, 'ui_in%d' % _fo_i)\n"
    + ui_in_guard(4, "_fo_held")
    + "    _fo_p.raw_pin.value((__UI_IN__ >> _fo_i) & 1)\n"
    "    _fo_p.mode = Pin.OUT\n"
    "    _fo_ui_driven.append(_fo_i)\n"
    "print('ui_in=' + json.dumps({'driven': _fo_ui_driven, 'held': _fo_held}))\n"
)


def _load_steps(
    name: str, data: bytes, clock_hz: int | None, *, ui_in: int | None = None, ui_in_mask: int = 0,
    library: bool = False,
) -> list[str]:  # fmt: skip
    """The REPL steps that put `data` into a buffer in the board's memory and have the SDK load it. Every load
    releases the ui_in bits the daemon drove before; a `library` load also releases every bit outside
    `ui_in_mask`. With a `ui_in` and a mask other than 0, the mask's bits are driven to `ui_in` once loaded."""
    extra = [i for i in range(8) if not (ui_in_mask >> i) & 1] if library else []
    release = RELEASE_CODE.replace("__EXTRA__", repr(extra))
    drive = ""
    if ui_in is not None and ui_in_mask:
        drive = DRIVE_CODE.replace("__MASK__", str(int(ui_in_mask))).replace("__UI_IN__", str(int(ui_in)))
    steps = [BUFFER_CODE.replace("__SIZE__", str(len(data)))]
    for i in range(0, len(data), CHUNK):
        b64 = base64.b64encode(data[i : i + CHUNK]).decode("ascii")
        steps.append(
            f"_fo_d = binascii.a2b_base64({b64!r})\n_fo_buf[_fo_n:_fo_n + len(_fo_d)] = _fo_d\n_fo_n += len(_fo_d)\n"
        )
    clock = clock_code(clock_hz)
    steps.append(
        LOAD_CODE.replace("__SIZE__", str(len(data)))
        .replace("__SHA256__", repr(hashlib.sha256(data).hexdigest()))
        .replace("__PATH__", repr(f"pi:{name}.bin"))  # not a path on the board: the reader never looks at it
        .replace("__NAME__", repr(name))
        .replace("__CLOCK__", clock)
        .replace("__DRIVE__", drive)
        .replace("__RELEASE__", release)
    )
    return steps


def _listing(demos_dir: Path, uploads_dir: Path, library_dir: Path | None) -> tuple[list[dict], int]:
    """The listed designs, and the library's used bytes from the same read of it."""
    demos = load_demo_index(demos_dir)
    # the library is read once, for its names, sizes and total; its .bin files are never hashed here
    sizes = {e["id"]: e["bin_bytes"] for e in library.entries(library_dir)} if library_dir is not None else {}
    uploads = _upload_names(uploads_dir)
    names = _demos_here(demos_dir) | set(sizes) | set(uploads)
    clocks = {n: read_clock(uploads_dir, n) for n in uploads if n not in demos and n not in sizes}
    return [_meta(n, demos, sizes, clocks) for n in sorted(names)], sum(sizes.values())


def _read_design(
    demos_dir: Path, uploads_dir: Path, name: str, library_dir: Path | None = None
) -> tuple[bytes, bool, tuple[int, int, int] | None, int | None]:  # fmt: skip
    """The bytes of design `name`, whether they are a library entry's, and for an upload only: which file it
    was (`_stamp`) and the clock it was last loaded with. Reading a library entry counts as using it: its LRU
    time is refreshed. An upload and its clock are read under the store's lock, so that they are one upload's."""
    path = design_file(demos_dir, uploads_dir, name, library_dir=library_dir)
    stamp = clock = None
    try:
        if path == _upload_file(uploads_dir, name):
            with _STORE_LOCK:
                data, stamp, clock = path.read_bytes(), _stamp(path), read_clock(uploads_dir, name)
        else:
            data = path.read_bytes()
    except FileNotFoundError as exc:  # removed to make room, between finding it and reading it
        raise DesignNotFound(name) from exc
    is_library = library_dir is not None and path == library.bin_path(library_dir, name)
    if is_library:
        library.touch(library_dir, name)
    return data, is_library, stamp, clock


async def ensure_sdk(runner: ReplRunner) -> None:
    """Have the board's SDK running, the way the Commander does it (Tim, 2026-10-05, answer tt-07: "DO the same
    thing the commander app does"): ask whether the SDK is there, and only if it is not, soft-reset the board
    from the friendly REPL (Ctrl-C twice, Ctrl-B, Ctrl-D), which runs the board's own boot.py and main.py.
    Raises ReplError when main.py does not start the SDK."""
    if (await runner.exec(SDK_CODE)).strip() == "sdk":
        return
    said = await runner.soft_reset(timeout=SDK_START_TIMEOUT)
    if SDK_STARTED not in said or (await runner.exec(SDK_CODE)).strip() != "sdk":
        raise ReplError("the board's main.py did not start the Tiny Tapeout SDK", said)


async def list_designs(
    runner: ReplRunner, demos_dir: Path, uploads_dir: Path, *, library_dir: Path | None = None
) -> dict:
    """What the board has loaded, and the designs on this Pi. `enabled` is what the board's SDK says, so it
    can name a library entry that has since been evicted. With `library_dir`, `library.used_bytes` is the
    total of the entries listed, from the same read."""
    out = _parse_json(await runner.exec(ENABLED_CODE))
    # The Pi's root is on NFS: its files are read off the event loop, which also serves the serial bridge.
    listing, used = await asyncio.to_thread(_listing, demos_dir, uploads_dir, library_dir)
    if library_dir is None:
        return {"enabled": out["enabled"], "designs": listing}
    return {"enabled": out["enabled"], "library": {"used_bytes": used}, "designs": listing}


async def enable_design(
    runner: ReplRunner,
    name: str,
    clock_hz: int | None,
    demos_dir: Path,
    uploads_dir: Path,
    *,
    library_dir: Path | None = None,
    ui_in: int | None = None,
    ui_in_mask: int = 0,
    ui_in_given: bool = False,
    waited: float = 0.0,
) -> dict:
    """Load design `name`. `waited` is what the caller already spent waiting for the board: it comes out of
    the deadline, which is the caller's whole request's, the start of the SDK included. `ui_in` and
    `ui_in_mask` are the caller's (the server has checked them): a library entry gets the release of every bit
    outside its mask. They are only for a library entry (Ruling BA): for a demo or an upload, any value, or
    `ui_in_given` (the request carried either key, even as null or 0), is a ValidationError before the board
    is touched."""
    if clock_hz is not None and not 0 <= clock_hz <= CLOCK_HZ_MAX:  # the board cannot make it: do not ask
        raise ValidationError(f"clock_hz must be at most {CLOCK_HZ_MAX} Hz")
    # design_file refuses a name the Pi could never have before anything goes near the board.
    data, is_library, stamp, stored = await asyncio.to_thread(_read_design, demos_dir, uploads_dir, name, library_dir)
    given = clock_hz
    if clock_hz is None:
        clock_hz = stored  # an upload without a clock of this request runs at the one it was last loaded with
    if not is_library and (ui_in_given or ui_in is not None or ui_in_mask):
        raise ValidationError(UI_IN_LIBRARY_ONLY)
    started = time.monotonic() - waited
    if ENABLE_OVERALL_TIMEOUT - waited < ENABLE_LEAST:
        raise ReplBusy("the board was busy for too long; try again")
    try:
        async with asyncio.timeout(ENABLE_OVERALL_TIMEOUT - waited):
            await ensure_sdk(runner)
            # What starting the SDK took comes out of the load's deadline.
            left = ENABLE_OVERALL_TIMEOUT - (time.monotonic() - started)
            pins = await load_design(runner, name, data, clock_hz, ui_in=ui_in, ui_in_mask=ui_in_mask,
                                     library=is_library, overall=left)  # fmt: skip
    except TimeoutError as exc:
        raise ReplError("the load did not finish in time") from exc
    answer = {"enabled": name, "clock_hz": clock_hz, "clock_hz_actual": pins["clock_actual"], "ui_in": ui_in,
              "ui_in_mask": ui_in_mask, "ui_in_driven": pins["ui_in_driven"], "ui_in_held": pins["ui_in_held"],
              "ui_in_inputs": pins["ui_in_inputs"], "released": pins["released"]}  # fmt: skip
    if stamp is not None and given is not None:
        # Only a load that succeeded, with the clock it was given, is kept; and only for the file that was loaded.
        # The design runs whether or not the clock could be kept (a full disk): that is `clock_kept`, not an error.
        try:
            answer["clock_kept"] = await asyncio.to_thread(write_clock, uploads_dir, name, given, stamp=stamp)
        except OSError:
            log.exception("uploads: the clock of %s could not be kept; the design is loaded", name)
            answer["clock_kept"] = False
    return answer


def _bits(value, what: str, out: str) -> list[int]:
    if not (isinstance(value, list) and all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 8
                                            for i in value)):  # fmt: skip
        raise ReplError(f"the board did not say which ui_in pins it {what}", out)
    return value


def _line(lines: list[str], prefix: str, out: str) -> dict | None:
    found = [line[len(prefix) :] for line in lines if line.startswith(prefix)]
    if not found:
        return None
    reply = _parse_json(found[-1])
    if not isinstance(reply, dict):
        raise ReplError(f"the board's {prefix} line is not an object", out)
    return reply


def _check_clock(name: str, asked: int, reply: dict | None, out: str) -> int | None:
    """Raise ClockNotSet when the board's `clock=` line says the SDK did not set `asked`, ReplError when it does
    not say. The design is loaded in both cases: the message says so. Returns the clock the SDK reports (None
    below 3 Hz, where it gives none)."""
    if reply is None:
        raise ReplError("the board did not say which clock runs", out)
    error, actual = reply.get("error"), reply.get("actual")
    if not (error is None or isinstance(error, str)) or not (
        actual is None or (isinstance(actual, int) and not isinstance(actual, bool) and actual >= 0)
    ):  # fmt: skip
        raise ReplError("the board's clock line is not what the daemon asked for", out)
    if actual is None and error is None and asked >= PIO_CLOCK_BELOW_HZ:
        raise ReplError("the board did not say which clock runs", out)
    # What the SDK reports is what is read from its own PWM object: after a failed clock call that can be the
    # object of an earlier clock, so it is not claimed to be what the pin does.
    reports = "the SDK reports no clock" if actual == 0 else (
        f"the SDK reports {actual} Hz" if actual is not None else "what the SDK reports could not be read"
    )  # fmt: skip
    if error is not None:
        raise ClockNotSet(
            "the clock was not set", f"asked for {asked} Hz and the SDK failed ({error}); {reports}. {name} is loaded"
        )
    if actual is not None and not clock_matches(asked, actual):
        raise ClockNotSet(
            "the clock was not set", f"asked for {asked} Hz, the SDK did not set it: {reports}. {name} is loaded"
        )
    return actual


async def load_design(
    runner: ReplRunner,
    name: str,
    data: bytes,
    clock_hz: int | None,
    *,
    ui_in: int | None = None,
    ui_in_mask: int = 0,
    library: bool = False,
    overall: float = ENABLE_OVERALL_TIMEOUT,
) -> dict:
    """Stream `data` into the FPGA through the SDK that is running on the board, under the name `name`. The
    SDK is not started here: a board without it fails the load. The answer says which ui_in bits were released
    (`released`: driven by the daemon before; `ui_in_inputs`: the others a library load made inputs) and which
    are now driven (`ui_in_driven`) or were left inputs because something held them high (`ui_in_held`)."""
    # timeout (per-read) stays 30s -- the SPI load takes a few seconds and any single read waiting on it is
    # normal; overall is intentionally tighter (see ENABLE_OVERALL_TIMEOUT).
    steps = _load_steps(name, data, clock_hz, ui_in=ui_in, ui_in_mask=ui_in_mask, library=library)
    outs = await runner.exec_steps(steps, timeout=30.0, overall=max(5.0, overall))
    lines = [line.strip() for line in outs[-1].strip().splitlines()]
    if lines[-1:] != ["enabled"]:
        raise ReplError("the board did not confirm the load", outs[-1])
    released = _line(lines, "released=", outs[-1])
    if released is None:
        raise ReplError("the board did not say which ui_in pins it released", outs[-1])
    actual = None
    if clock_hz is not None:
        actual = _check_clock(name, clock_hz, _line(lines, "clock=", outs[-1]), outs[-1])
    driven = _line(lines, "ui_in=", outs[-1])
    if driven is None:
        if ui_in is not None and ui_in_mask:  # a drive block was sent: it must have answered
            raise ReplError("the board did not say which ui_in pins it drives", outs[-1])
        driven = {"driven": [], "held": []}
    return {"clock_actual": actual, "released": _bits(released.get("released"), "released", outs[-1]),
            "ui_in_driven": _bits(driven.get("driven"), "drives", outs[-1]),
            "ui_in_held": _bits(driven.get("held"), "left as inputs", outs[-1]),
            "ui_in_inputs": _bits(released.get("inputs"), "made inputs", outs[-1])}  # fmt: skip

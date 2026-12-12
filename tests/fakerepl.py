"""A fake MicroPython raw REPL on the FakeBoard pty: enough protocol for the daemon's tasks.

It runs *real* Python for the submitted code, with a sandboxed `os` whose
filesystem root is a tmp dir (so '/bitstreams/x.bin' maps to tmp/bitstreams/x.bin)
and a fake `tt` object exposing the FPGA shuttle API the daemon relies on:
`tt.shuttle.enable(design)` hands `design.file` to the fake of the SDK's loader
module (`ttboard.fpga.fabricfoxv2`), which reads it with that module's `open`,
128 bytes at a time, as the SDK's does. What it read is in `FakeRepl.loaded`.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import io
import os
import sys
import time
import types
from dataclasses import dataclass, field
from pathlib import Path

RAW_BANNER = b"raw REPL; CTRL-B to exit\r\n>"
FRIENDLY_BANNER = b"\r\nMicroPython v1.25 fake; FPGA\r\nType \"help()\" for more information.\r\n>>> "
# What a real board echoes for \r\x01 (CTRL_A) *before* the raw-REPL banner:
# readline's echo of the \r, a re-issued friendly prompt, and pyexec's own
# newline -- present on every real entry, not just an "interference" case.
DEFAULT_RAW_PREAMBLE = b"\r\n>>> \r\n"


class BoardWrite(AssertionError):
    """Something the daemon sent tried to change the board's filesystem. Nothing may (Tim, 2026-10-05)."""


class _FakeOs:
    """os.listdir/stat rooted under `root`, path strings as MicroPython sees them. Everything that would change
    the board's filesystem raises BoardWrite: no snippet of the daemon's may do it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.writes: list[str] = []  # every attempt, kept: a snippet could catch the exception

    def _refuse(self, what: str):
        self.writes.append(what)
        raise BoardWrite(what)

    def _p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def listdir(self, path: str = "/"):
        return sorted(os.listdir(self._p(path)))

    def stat(self, path: str):
        st = os.stat(self._p(path))
        # MicroPython returns a 10-tuple; index 6 = size, 8 = mtime
        return (st.st_mode, 0, 0, 0, 0, 0, st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime))

    def remove(self, path: str):
        self._refuse(f"os.remove({path!r})")

    def rename(self, src: str, dst: str):
        self._refuse(f"os.rename({src!r}, {dst!r})")

    def mkdir(self, path: str):
        self._refuse(f"os.mkdir({path!r})")

    unlink = remove
    rmdir = remove


@dataclass
class FakeBitStream:
    name: str
    file: str
    project_index: int
    clock_hz: int = 100

    def enable(self, force: bool = False):
        return self._mux.enable(self, force)  # _mux is set by FakeShuttle


class FakeShuttle:
    """tt.shuttle: BitStreamIndex-like over the fake /bitstreams dir."""

    def __init__(self, fos: _FakeOs, loader=None, tt=None) -> None:
        self._fos = fos
        self._loader = loader
        self._tt = tt
        self._design_index = None
        self.enabled = None
        self.enable_log: list[str] = []

    def enable(self, design, force: bool = False):  # FPGAMux.enable in the real SDK
        self.enabled = design
        self.enable_log.append(design.name)
        if self._loader is not None:
            self._loader.spi_transferPIO(design.file)
        if self._tt is not None:
            # The SDK's apply_user_config, in the usual modes: the design's clock (BitStream's default is 100)
            # is applied after the transfer, so a load without a clock_hz leaves 100 Hz (a design with a section of
            # its own name in the board's config.ini gets that section's clock_frequency, or none: not modelled).
            self._tt.apply_clock(design.clock_hz)
        return True

    @property
    def projects(self):
        if self._design_index is None:
            self._design_index = self._build()
        return self._design_index

    def _build(self):
        items = []
        try:
            names = [f for f in self._fos.listdir("/bitstreams") if f.endswith(".bin")]
        except OSError:
            names = []
        for i, f in enumerate(names):
            bs = FakeBitStream(f[:-4], f"/bitstreams/{f}", i)
            bs._mux = self
            items.append(bs)
        return items

    @property
    def all(self):  # mirrors BitStreamIndex.all via tt.shuttle.projects.all in the real SDK
        return self.projects

    def has(self, name: str) -> bool:
        return any(b.name == name for b in self.projects)

    def get(self, name):
        if isinstance(name, int) or (isinstance(name, str) and name.isdigit()):
            idx = int(name)
            for b in self.projects:
                if b.project_index == idx:
                    return b
            raise ValueError(f"Do not have a project {idx}")
        for b in self.projects:
            if b.name == name:
                return b
        raise ValueError(f'Do not have a project "{name}"')


# The SDK's loader, as far as the daemon relies on it: it opens the path with the name `open` as its own module
# sees it, reads 128 bytes at a time until an empty read, and (like the SDK's) prints an OSError rather than
# raising it.
FAKE_LOADER = """
def spi_transferPIO(filepath, freq=1_000_000):
    try:
        with open(filepath, 'rb') as f:
            data = b''
            while True:
                chunk = f.read(128)
                if not chunk:
                    break
                data += chunk
        _loaded.append((filepath, data))
    except OSError as e:
        print(f"Error accessing file: {e}")
"""


class _MicroPythonModule(types.ModuleType):
    """A module as MicroPython has it in one respect that matters here: deleting an attribute that is not
    there raises KeyError (seen on a demo board, 2026-10-05), where CPython raises AttributeError."""

    def __delattr__(self, name):
        if name not in self.__dict__:
            raise KeyError(name)
        super().__delattr__(name)


class FakeMuxBitStream:
    """ttboard.fpga.fpga_mux.BitStream."""

    def __init__(self, loader, filepath, name, project_index=0, clock_hz=100):
        self._loader, self.file, self.name = loader, filepath, name
        self.project_index, self.clock_hz = project_index, clock_hz

    def enable(self, force: bool = False):
        self._loader.enable(self, force)


class FakePort:
    """One of the SDK's 8-bit ports (`tt.uio_oe_pico`): its `value`."""

    def __init__(self, value: int = 0) -> None:
        self.value = value


def sdk_best_rp2040_freq(freq: int, max_rp2040_freq: int = 133_000_000) -> int:
    """`DemoBoard._get_best_rp2040_freq` of SDK 3.1.0 (the boards run 3.1.1, whose demoboard.py is the same),
    line by line: the RP system clock the SDK picks for a PWM clock of `freq`. Python floats are doubles where
    MicroPython's are singles: over the whole range 470 of 125 million clocks differ between the two, and none
    changes the verdict of the tolerance."""
    if freq > max_rp2040_freq // 2:
        raise ValueError("Requested frequency too high")
    if freq <= 48_000_000 // (2**24 - 1):
        raise ValueError("Requested frequency too low")
    best_freq, best_fracdiv = 0, 2000000000
    rp2040_freq = min(max_rp2040_freq, freq * (2**24 - 1))
    if rp2040_freq > 136_000_000:
        rp2040_freq = (rp2040_freq // 2_000_000) * 2_000_000
    else:
        rp2040_freq = (rp2040_freq // 1_000_000) * 1_000_000
    while rp2040_freq >= 48_000_000 and rp2040_freq >= 1.9 * freq:
        next_rp2040_freq = rp2040_freq - 1_000_000
        if next_rp2040_freq > 136_000_000:
            next_rp2040_freq = rp2040_freq - 2_000_000
        pwm_divisor = max((rp2040_freq // (2 * freq)) * 2, 2)
        if abs(int(rp2040_freq / pwm_divisor + 0.5) - freq) > abs(int(rp2040_freq / (pwm_divisor + 2) + 0.5) - freq):
            pwm_divisor += 2
        fracdiv = abs(rp2040_freq / freq - pwm_divisor)
        if freq == rp2040_freq // pwm_divisor:
            return rp2040_freq
        elif fracdiv < best_fracdiv:
            best_fracdiv, best_freq = fracdiv, rp2040_freq
        rp2040_freq = next_rp2040_freq
    return best_freq


def sdk_pwm_clock(hz: int) -> int:
    """The clock `tt.auto_clocking_freq` reads after `clock_project_PWM(hz)` on the RP2350 with SDK 3.1.0: the system
    clock `_get_best_rp2040_freq` picks (twice `hz` when that is above 133 MHz), and MicroPython's `machine.PWM`
    (machine_pwm.c, 16 steps of divider, an integer `top`) rounding `hz` to what that clock can make. Raises
    ValueError where the SDK would only log "Could not set project clock PWM"."""
    top_sys = 133_000_000
    if hz * 2 > top_sys and hz * 2 <= 250_000_000:
        top_sys = hz * 2
    src = sdk_best_rp2040_freq(hz, top_sys)
    if (src + hz // 2) // hz < 65534:
        div, top = 16, (src + hz // 2) // hz - 1
    else:
        x = 65534 * hz
        div = (16 * src + x - 1) // x
        y = div * hz
        top = (16 * src + y // 2) // y - 1
    if div < 16 or div >= 4096:
        raise ValueError("PWM cannot make this frequency")
    z = div * (top + 1)
    return (16 * src + z // 2) // z


# The most the SDK's PWM clock makes: it needs twice the frequency as the RP system clock, which stops at 250 MHz.
PWM_MAX_HZ = 125_000_000
PIN_IN, PIN_OUT, PULL_DOWN = 0, 1, 2  # machine.Pin's constants, as far as the daemon uses them


RP2040_UI_IN_GPIOS = [9, 10, 11, 12, 17, 18, 19, 20]  # TT06+ demo board (SDK 2.0.4's platform.py mask 0x1E1E00)


class FakeRawPin:
    """`StandardPin.raw_pin`, the machine.Pin behind a ui_in pin, as far as the daemon uses it: `value(v)` sets the
    pin's output latch (the GPIO's bit of the output register), whatever its direction."""

    def __init__(self, tt: FakeTT, bit: int) -> None:
        self._tt, self._bit = tt, bit

    def value(self, v=None):
        if v is None:
            return self._tt.ui_level(self._bit)
        self._tt.latch_writes.append((self._bit, int(bool(v))))
        self._tt.ui_out = (self._tt.ui_out & ~(1 << self._bit)) | (int(bool(v)) << self._bit)
        return None


class FakeUiPin:
    """One of the SDK's ui_in pins (`tt.pins.ui_in<k>`, a StandardPin) and the GPIO behind it. Like the SDK's, it
    keeps the mode and pull it last set (`mode`, `pull`, `is_input`): code that changes the GPIO itself, as the boot
    check's wiring test does, changes `hw_mode` and `hw_pull` only, and the level follows those."""

    def __init__(self, tt: FakeTT, bit: int) -> None:
        self._tt, self._bit = tt, bit
        self.gpio_num = RP2040_UI_IN_GPIOS[bit]
        self.raw_pin = FakeRawPin(tt, bit)
        self._mode = self.hw_mode = PIN_OUT  # as the SDK leaves it at its start, in ASIC_RP_CONTROL
        self._pull = self.hw_pull = PULL_DOWN

    @property
    def mode(self) -> int:
        return self._mode

    @mode.setter
    def mode(self, mode: int) -> None:  # StandardPin: raw_pin.init(mode, pull=self._pull)
        if mode == PIN_OUT and self.hw_mode != PIN_OUT:
            self._tt.made_outputs.append(self._bit)
            if self._tt.ui_out >> self._bit & 1:
                self._tt.high_pulses.append(self._bit)  # driven high, if only until the register is written
        self._mode = self.hw_mode = mode
        self.hw_pull = self._pull

    @property
    def pull(self):
        return self._pull

    @pull.setter
    def pull(self, pull) -> None:  # StandardPin: raw_pin.init(pull=pull)
        self._pull = self.hw_pull = pull

    @property
    def is_input(self) -> bool:
        return self._mode == PIN_IN

    def __call__(self) -> int:
        return self._tt.ui_level(self._bit)


class FakeUiPort:
    """`tt.ui_in`, as SDK 2.0.4 has it in ASIC_RP_CONTROL: a write sets the RP2040's output register only, a read
    is the pins' levels (platform.py write_ui_in_byte / read_ui_in_byte)."""

    def __init__(self, tt: FakeTT) -> None:
        self._tt = tt

    @property
    def value(self) -> int:
        return sum(self._tt.ui_level(k) << k for k in range(8))

    @value.setter
    def value(self, v: int) -> None:
        self._tt.ui_out = v & 0xFF


class FakeProjectConfig:
    """`UserProjectConfig` of the SDK (ttboard/config/user_config.py, the same in 2.0.4 and 3.1.1): the keys of a
    config.ini section, `has(key)` and one attribute per key, None when the section has none."""

    opts = ("mode", "start_in_reset", "ui_in", "uio_oe_pico", "uio_in", "clock_frequency", "rp_clock_frequency")

    def __init__(self, section: dict) -> None:
        for opt in self.opts:
            setattr(self, opt, section.get(opt))

    def has(self, name: str) -> bool:
        return getattr(self, name, None) is not None


class FakeUserConfig:
    """`tt.user_config`: the sections of the board's config.ini, as the SDK parsed them at its start. The
    factory test's has `clock_frequency = 10` and `ui_in = 1` (the SDK's default config.ini)."""

    def __init__(self) -> None:
        self.sections: dict[str, dict] = {"tt_um_factory_test": {"clock_frequency": 10, "ui_in": 1}}

    def has_project(self, name: str) -> bool:
        return name in self.sections

    def project(self, name: str) -> FakeProjectConfig:
        return FakeProjectConfig(self.sections[name])


class FakeTT:
    def __init__(self, fos: _FakeOs, loader=None) -> None:
        self.shuttle = FakeShuttle(fos, loader, self)
        self.user_config = FakeUserConfig()
        self.clock_log: list[int] = []  # every clock_project_PWM call the daemon's code made
        # How the SDK's clock_project_PWM can go wrong (SDK 3.1.0, demoboard.py). `clock_ignored`: the call logs
        # an error and goes on, leaving the old clock (above 125 MHz it does this by itself, see PWM_MAX_HZ).
        # `clock_raises`: the daemon's own call raises (the SDK's `_clock_pwm` is None after a failure,
        # and `.freq()` is then an AttributeError).
        # `clock_rounding`: the clock the divider really makes of the one asked for.
        self.clock_ignored = False
        self.clock_raises: Exception | None = None
        self.clock_rounding = sdk_pwm_clock  # the clock the SDK really makes of the one asked for
        # What a chip board's SDK has besides (DemoBoard in SDK 2.0.4): its mode, its ports, its project clock.
        self.mode_str = "ASIC_RP_CONTROL"
        self.ui_out = 0  # the RP2040's output register for the ui_in pins
        self.ui_in = FakeUiPort(self)
        self.pins = types.SimpleNamespace(**{f"ui_in{k}": FakeUiPin(self, k) for k in range(8)})
        self.uio_oe_pico = FakePort()
        self.clock_hz = 0
        # The board around the pins: ui_in bits a DIP switch that is on holds high (through its resistor, which an
        # output beats); the bits whose input, with no pull, floats high (on board de641070db746f27, 8 Oct 2026:
        # ui_in[0]); the chip's counter on uio, which the factory
        # test drives while ui_in[0] is high and the HAT joins to ui_in[1:3].
        self.dip_on: set[int] = set()
        self.made_outputs: list[int] = []  # the ui_in pins made outputs, in order
        self.latch_writes: list[tuple[int, int]] = []  # (bit, value) set through a pin's raw_pin
        self.high_pulses: list[int] = []  # ui_in pins made outputs while their register bit was 1
        self.floats_high = {0}
        self.counter = 0b0110

    def ui_pin(self, k: int) -> FakeUiPin:
        return getattr(self.pins, f"ui_in{k}")

    def ui_level(self, k: int) -> int:
        pin = self.ui_pin(k)
        if pin.hw_mode == PIN_OUT:
            return self.ui_out >> k & 1
        if k in self.dip_on:
            return 1
        if k in (1, 2, 3) and self.ui_level(0) and self.counter >> k & 1:
            return 1
        return 0 if pin.hw_pull == PULL_DOWN else int(k in self.floats_high)

    def released_by_the_boot_check(self) -> None:
        """The ui_in pins as the boot check's wiring test leaves them (fpgas.online-test-designs issue #196):
        plain inputs, no pull, set on the GPIOs behind the SDK's back: its pins still say output."""
        for k in range(8):
            self.ui_pin(k).hw_mode, self.ui_pin(k).hw_pull = PIN_IN, None

    def gpio_oe(self) -> int:
        """SIO GPIO_OE, as far as the ui_in GPIOs go."""
        return sum(1 << self.ui_pin(k).gpio_num for k in range(8) if self.ui_pin(k).hw_mode == PIN_OUT)

    def apply_clock(self, hz: int) -> None:
        """What the SDK does for a clock: a PIO clock below 3 Hz, else the PWM, which leaves the old clock when it
        cannot make this one."""
        if self.clock_ignored or hz > PWM_MAX_HZ:
            return
        if hz <= 0:  # the SDK stops the clock
            self.clock_hz = 0
        elif hz < 3:  # a PIO clock
            self.clock_hz = hz
        else:
            try:
                self.clock_hz = self.clock_rounding(hz)
            except ValueError:  # the SDK logs "Could not set project clock PWM" and goes on
                pass

    def clock_project_PWM(self, hz: int):
        self.clock_log.append(hz)
        if self.clock_raises is not None:
            raise self.clock_raises
        self.apply_clock(hz)

    def clock_project_stop(self):
        self.clock_hz = 0

    @property
    def is_auto_clocking(self) -> bool:
        return self.clock_hz != 0

    @property
    def auto_clocking_freq(self) -> int:
        return self.clock_hz


CHIP_PART = {"rp2040": 2, "rp2350": 4}
GPIO_OE_ADDRESS = {"rp2040": 0xD0000020, "rp2350": 0xD0000030}


@dataclass
class FakeRepl:
    """Drive the pty master like a MicroPython board in raw-REPL mode."""

    master_fd: int
    root: Path
    echo_junk: bytes = b""  # bytes "someone else" injects after the banner (interference tests)
    raw_preamble: bytes = DEFAULT_RAW_PREAMBLE  # pre-banner echo a real board sends; tests may override/blow it up
    transcript: bytearray = field(default_factory=bytearray)
    # The Commander's monitor of uo_out is a timer on the board that prints `tt.uo_out=N` lines, at any moment,
    # also while a snippet's reply is being written. `monitor`: {where: runs left}, where in "before_ok" (a line
    # ahead of the raw REPL's OK), "in_stdout" (inside the snippet's output), "in_stderr" (between its two ends).
    monitor: dict = field(default_factory=dict)
    chip: str = "rp2350"  # "rp2040" or "rp2350": which SIO and SYSINFO registers the board has

    def __post_init__(self) -> None:
        self.fos = _FakeOs(self.root)
        (self.root / "bitstreams").mkdir(exist_ok=True)
        self._task: asyncio.Task | None = None
        self.soft_resets = 0

        def _open(path, mode="r", *a, **k):  # MicroPython's open() is relative to its own FS root
            if mode not in ("r", "rb", "rt"):
                self.fos._refuse(f"open({path!r}, {mode!r})")
            return builtins.open(self.fos._p(path), mode, *a, **k)

        self.board_writes = self.fos.writes

        # The SDK's modules a snippet may import. The loader module has no `open` of its own: it finds the
        # board's through its builtins, as on the board.
        self.loaded: list[tuple[str, bytes]] = []
        loader = _MicroPythonModule("ttboard.fpga.fabricfoxv2")
        loader.__dict__.update({"__builtins__": {**vars(builtins), "open": _open}, "_loaded": self.loaded})
        exec(FAKE_LOADER, loader.__dict__)  # noqa: S102 - test double
        fpga_mux = types.ModuleType("ttboard.fpga.fpga_mux")
        fpga_mux.BitStream = FakeMuxBitStream
        fpga = types.ModuleType("ttboard.fpga")
        fpga.fabricfoxv2, fpga.fpga_mux = loader, fpga_mux
        ttboard = types.ModuleType("ttboard")
        ttboard.fpga = fpga
        self.loader = loader
        machine = types.ModuleType("machine")
        machine.Pin = types.SimpleNamespace(IN=PIN_IN, OUT=PIN_OUT, PULL_DOWN=PULL_DOWN)
        repl = self

        class Mem32:  # machine.mem32, as far as the daemon reads it
            def __getitem__(self, addr):
                if addr == 0x40000000:  # SYSINFO CHIP_ID: PART in bits 27:12
                    return (CHIP_PART[repl.chip] << 12) | 0x927
                if addr == GPIO_OE_ADDRESS[repl.chip]:  # the other chip's address is not read
                    return repl.tt.gpio_oe()
                raise AssertionError(f"the daemon read mem32[{addr:#x}], which the fake board does not have")

        machine.mem32 = Mem32()
        mp_time = types.ModuleType("time")  # MicroPython's: the host's, with sleep_ms
        mp_time.__dict__.update({k: v for k, v in vars(time).items() if not k.startswith("__")})
        mp_time.sleep_ms = lambda ms: None
        self._modules = {"ttboard": ttboard, "ttboard.fpga": fpga, "ttboard.fpga.fabricfoxv2": loader,
                         "ttboard.fpga.fpga_mux": fpga_mux, "machine": machine, "time": mp_time}  # fmt: skip
        self.tt = FakeTT(self.fos, loader)

        self._globals: dict = {
            "os": self.fos,
            "tt": self.tt,
            "open": _open,
            "__builtins__": builtins,
            "__name__": "__main__",
        }

    # -- lifecycle --
    def start(self) -> None:
        self._task = asyncio.create_task(self._serve(), name="fake-repl")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    # -- protocol --
    async def _read(self, n: int = 4096) -> bytes:
        # A plain `run_in_executor(os.read, ...)` blocks a real OS thread
        # until data arrives; cancelling the awaiting task (as ``stop()``
        # does) detaches from that thread without stopping it, and it is
        # then never reclaimed until more data (or EOF) shows up on the fd
        # -- which can deadlock a test runner that waits for the executor to
        # drain before it lets other fixtures close that fd. `add_reader`
        # is cooperatively cancellable: cancellation just deregisters it.
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bytes] = loop.create_future()

        def _on_readable() -> None:
            if fut.done():
                return
            try:
                fut.set_result(os.read(self.master_fd, n))
            except OSError as exc:
                fut.set_exception(exc)

        loop.add_reader(self.master_fd, _on_readable)
        try:
            return await fut
        finally:
            loop.remove_reader(self.master_fd)

    async def _write(self, data: bytes) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, os.write, self.master_fd, data)

    async def _serve(self) -> None:
        buf = b""
        raw = False
        while True:
            data = await self._read()
            if not data:
                return
            self.transcript += data
            buf += data
            while buf:
                if not raw:
                    if b"\x01" in buf:
                        buf = buf.split(b"\x01", 1)[1]
                        raw = True
                        await self._write(self.raw_preamble + RAW_BANNER + self.echo_junk)
                        continue
                    if b"\x04" in buf:
                        # Ctrl-D at the friendly prompt: a soft reset. The interpreter starts afresh (its
                        # globals are gone) and runs the board's main.py, whose output goes to the port.
                        buf = buf.split(b"\x04", 1)[1]
                        self.soft_resets += 1
                        out, err = self.soft_reset()
                        await self._write(b"\r\nMPY: soft reboot\r\n" + out.encode() + err.encode() + FRIENDLY_BANNER)
                        continue
                    buf = b""  # friendly mode: swallow (Ctrl-C, newlines, ...)
                    break
                # raw mode
                if buf.startswith(b"\r\x02") or buf.startswith(b"\x02"):
                    # ReplRunner always sends CTRL_B as b"\r\x02" (the leading
                    # \r is a defensive "clear any partial line" byte, as with
                    # ENTER_RAW); a bare \x02 is also accepted.
                    n = 2 if buf.startswith(b"\r\x02") else 1
                    raw = False
                    buf = buf[n:]
                    await self._write(FRIENDLY_BANNER)
                    continue
                if b"\x04" not in buf:
                    break  # wait for the rest of the snippet
                code, buf = buf.split(b"\x04", 1)
                code = code.replace(b"\r", b"")
                out, err = self._run(code.decode("utf-8", "replace"))
                noise = {}
                for where in ("before_ok", "in_stdout", "in_stderr"):
                    if self.monitor.get(where, 0) > 0:
                        self.monitor[where] -= 1
                        noise[where] = b"tt.uo_out=12\r\n"
                await self._write(
                    noise.get("before_ok", b"") + b"OK" + noise.get("in_stdout", b"") + out.encode()
                    + noise.get("in_stdout", b"") + b"\x04"
                    + noise.get("in_stderr", b"") + err.encode() + b"\x04>"
                )  # fmt: skip

    def soft_reset(self) -> tuple[str, str]:
        """A fresh interpreter: only what the firmware provides survives (here: the sandboxed os and open, and
        `_the_sdk`, a test's stand-in for what the SDK's main.py builds). Then main.py, if the board has one."""
        kept = {k: v for k, v in self._globals.items() if k in ("os", "open", "__builtins__", "__name__", "_the_sdk")}
        self._globals.clear()
        self._globals.update(kept)
        main = self.root / "main.py"
        return self._run(main.read_text()) if main.exists() else ("", "")

    def _run(self, code: str) -> tuple[str, str]:
        # A real board keeps one running interpreter: globals set by one
        # Ctrl-D execution are still there for the next one in the same (or
        # a later) raw-REPL session, so `self._globals` persists across
        # calls rather than being rebuilt each time.
        stdout, stderr = io.StringIO(), io.StringIO()
        # The daemon's snippets do `import os` (real board behaviour); make
        # that resolve to the sandboxed `self.fos` rather than the host's
        # real `os` module, which would otherwise shadow our `os` global
        # and let the snippet see (and touch) the real filesystem.
        sentinel = object()
        mine = {"os": self.fos, **self._modules}
        prior = {name: sys.modules.get(name, sentinel) for name in mine}
        sys.modules.update(mine)
        try:
            with contextlib.redirect_stdout(stdout):
                exec(code, self._globals)  # noqa: S102 - test double
        except Exception as exc:  # noqa: BLE001
            stderr.write(
                f'Traceback (most recent call last):\r\n  File "<stdin>", line 1, in <module>\r\n'
                f"{type(exc).__name__}: {exc}\r\n"
            )
        finally:
            for name, was in prior.items():
                if was is sentinel:
                    del sys.modules[name]
                else:
                    sys.modules[name] = was
        return stdout.getvalue().replace("\n", "\r\n"), stderr.getvalue()

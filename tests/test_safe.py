"""The safe state of a chip board (issue #181 of fpgas.online-test-designs): set once in RAM, nothing written."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from fpgas_tt import designs, idle, rpregs, safe
from fpgas_tt.bridge import Bridge
from fpgas_tt.repl import ReplBusy, ReplError
from fpgas_tt.server import create_app
from tests.fakerepl import PIN_IN, PIN_OUT, PULL_DOWN
from tests.test_designs import board_tree, wait_for
from tests.test_server import DEMOS, IS_FPGA, IS_OTHER, NOT_NAMED

SET = (
    "set: clock stopped (was 10 Hz; its pin released), ui_in driven to 0 (read {read}), "
    "uio released (uio_oe_pico was {oe})"
)


CHIPS = ["rp2040", "rp2350"]


@pytest.fixture(params=CHIPS)
def chip(request) -> str:
    return request.param


@pytest.fixture
async def fake_repl(fake_repl, chip):
    """Every test here that has a board runs with it as each chip. Only this file does: the shared fixture is
    an RP2350, and the other files do not look at the chip."""
    fake_repl.chip = chip
    return fake_repl


@pytest.fixture
async def bridge(fake_board):
    b = Bridge(str(fake_board.path), reopen_interval=0.05)
    await b.start()
    await wait_for(lambda: b.present)
    yield b
    await b.stop()


@pytest.fixture
def settled(monkeypatch):
    """No quiet time after the board is opened: most tests are about what happens once it has passed."""
    monkeypatch.setattr(safe, "SETTLE", 0.0)


def an_app(bridge, tmp_path, who):
    return create_app(bridge, identify=who, demos_dir=DEMOS, uploads_dir=tmp_path / "pi-uploads")


def chip_sdk_started(fake_repl) -> None:
    """A chip board as SDK 2.0.4 leaves it at every start, with its default config.ini: the factory test, ui_in = 1,
    clocked at 10 Hz, in ASIC_RP_CONTROL, the RP2040 driving ui_in."""
    tt = fake_repl.tt
    tt.shuttle.enabled = type("Design", (), {"name": idle.SDK_START_DESIGN})()
    tt.ui_in.value = 1
    tt.clock_hz = 10


def driven(tt) -> list[int]:
    return [k for k in range(8) if tt.ui_pin(k).hw_mode == PIN_OUT]


async def test_a_chip_board_in_the_sdks_start_state_is_made_safe_once_and_nothing_is_written(
    bridge, fake_repl, tmp_path, settled
):
    chip_sdk_started(fake_repl)
    fake_repl.tt.uio_oe_pico.value = 0x0F
    before = board_tree(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    state = await start.step()
    assert state == SET.format(read=1, oe=15)
    tt = fake_repl.tt
    assert (tt.clock_hz, tt.ui_in.value, tt.uio_oe_pico.value, driven(tt)) == (0, 0, 0, list(range(8)))
    assert tt.shuttle.enabled.name == idle.SDK_START_DESIGN and tt.mode_str == "ASIC_RP_CONTROL"
    assert fake_repl.fos.writes == [] and board_tree(fake_repl) == before  # RAM only
    said = bytes(fake_repl.transcript)
    tt.ui_in.value = 1  # a visitor sets it again: the daemon does not undo it for this opening of the board
    assert await start.step() == state and bytes(fake_repl.transcript) == said and tt.ui_in.value == 1


async def test_after_the_boot_check_the_ui_in_pins_are_driven_again(bridge, fake_repl, tmp_path, settled):
    """fpgas.online-test-designs issue #196: the wiring test leaves ui_in as inputs with no pull, ui_in[0] floating
    high, so the factory test drives its counter onto uio, and so onto ui_in[1:3] through the HAT. It does that
    behind the SDK's back: the SDK's pins still say they are outputs (live run 4, 8 Oct 2026, 21:15)."""
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    assert tt.ui_in.value == 0b0111  # as read on board de641070db746f27 on 8 Oct 2026
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert await start.step() == SET.format(read=7, oe=0)
    assert (tt.ui_in.value, driven(tt)) == (0, list(range(8)))
    assert all(tt.ui_pin(k).hw_pull == PULL_DOWN for k in range(8))


async def test_a_dip_switch_that_is_on_is_not_driven_against_and_is_said(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    tt.dip_on = {4}
    state = await safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER)).step()
    assert state.endswith("; ui_in[4] held high on the demo board (a DIP switch that is on?), left an input")
    assert tt.ui_pin(4).hw_mode == PIN_IN and driven(tt) == [0, 1, 2, 3, 5, 6, 7]


async def test_ui_in0_held_high_is_not_a_safe_state(bridge, fake_repl, tmp_path, settled):
    """With ui_in[0] high the chip still drives uio: a failure, said loudly, not a "set"."""
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    tt.dip_on = {0}
    assert (await safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER)).step()).startswith(
        "failed: the board did not take the safe state"
    )


async def test_the_board_is_asked_only_after_it_has_been_quiet_since_it_was_opened(bridge, fake_repl, tmp_path):
    chip_sdk_started(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert await start.step() == "waiting" and fake_repl.transcript == b""  # its SDK may still be starting
    start._seen = (start._seen[0], start._seen[1] - safe.SETTLE)
    assert (await start.step()).startswith("set: ")


async def test_a_visitor_who_comes_while_it_settles_has_the_board_as_they_found_it(bridge, fake_repl, tmp_path):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)
    assert await start.step() == "waiting"
    app["websockets"].add(object())  # a Commander, or a terminal
    assert await start.step() == "left: the board was in use first"
    app["websockets"].clear()
    start._seen = (start._seen[0], start._seen[1] - safe.SETTLE)
    assert await start.step() == "left: the board was in use first"
    assert fake_repl.transcript == b"" and fake_repl.tt.clock_hz == 10


async def test_a_board_that_comes_back_is_made_safe_again(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert (await start.step()).startswith("set: ")
    chip_sdk_started(fake_repl)
    bridge.opens += 1  # unplugged and plugged in again, or reset: its SDK starts with the board's config.ini
    assert (await start.step()).startswith("set: ") and fake_repl.tt.ui_in.value == 0


async def test_an_fpga_board_is_left_alone(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_FPGA))
    assert await start.step() == "not a chip board"
    assert fake_repl.transcript == b"" and fake_repl.tt.ui_in.value == 1


async def test_a_board_not_known_yet_is_looked_at_again(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    who = [NOT_NAMED]
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: who[0]))
    assert (await start.step()).startswith("waiting: ") and fake_repl.transcript == b""
    who[0] = IS_OTHER  # the boot check's report is there now
    assert (await start.step()).startswith("set: ")


@pytest.mark.parametrize("busy", ["repl", "taken"])
async def test_a_board_some_task_has_is_in_use(bridge, fake_repl, tmp_path, settled, busy):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    if busy == "taken":
        app["taken"].take()
    else:
        await app["repl"]._lock.acquire()
    assert await safe.SafeStart(app).step() == "left: the board was in use first"
    assert fake_repl.transcript == b""


@pytest.mark.parametrize(
    "change,state",
    [
        (lambda tt, g: g.pop("tt"), "left: the SDK is not running"),
        (lambda tt, g: setattr(tt.shuttle, "enabled", type("D", (), {"name": "tt_um_other"})()),
         "left: tt_um_other is enabled"),  # fmt: skip
        (lambda tt, g: setattr(tt.shuttle, "enabled", None), "left: no project is enabled"),
        (lambda tt, g: setattr(tt, "mode_str", "ASIC_MANUAL_INPUTS"), "left: the board is in ASIC_MANUAL_INPUTS mode"),
        (lambda tt, g: setattr(tt, "clock_hz", 0),
         "left: the factory test is not being clocked (not the SDK's start state)"),  # fmt: skip
    ],
)
async def test_only_the_sdks_start_state_is_changed(bridge, fake_repl, tmp_path, settled, change, state):
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    change(tt, fake_repl._globals)
    clock = tt.clock_hz
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert await start.step() == state
    assert (tt.clock_hz, tt.ui_in.value, driven(tt)) == (clock, 1, list(range(8)))


async def test_a_failure_is_tried_again_later_or_when_the_board_comes_back(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    chip_sdk_started(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    with monkeypatch.context() as m:
        m.setattr(type(fake_repl.tt), "clock_project_stop", lambda self: None)  # the clock keeps running
        assert (await start.step()).startswith("failed: the board did not take the safe state")
        said = bytes(fake_repl.transcript)
        assert (await start.step()).startswith("failed: ") and bytes(fake_repl.transcript) == said  # not at once
    chip_sdk_started(fake_repl)
    bridge.opens += 1  # the board came back: tried again now, not after FAILED_WAIT
    assert (await start.step()).startswith("set: ")


async def test_a_runner_that_is_busy_leaves_it_for_the_next_look(bridge, fake_repl, tmp_path, settled, monkeypatch):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)

    async def busy(*args, **kwargs):
        raise ReplBusy("another task is running")

    start = safe.SafeStart(app)
    with monkeypatch.context() as m:
        m.setattr(app["repl"], "exec", busy)
        assert await start.step() == "waiting" and not app["taken"].taken
    assert (await start.step()).startswith("set: ")


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        {"sdk": "yes"},
        {},
        {"sdk": True, "enabled": "tt_um_factory_test", "mode": "ASIC_RP_CONTROL", "clock_was": 10, "acted": True},
    ],
)
def test_a_reply_that_is_not_one_is_an_error(reply):
    with pytest.raises(ReplError):
        safe.outcome(reply)


async def test_the_health_endpoint_says_what_the_safe_start_did(bridge, fake_repl, tmp_path, aiohttp_client):
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    app["safe"] = safe.SafeStart(app)
    client = await aiohttp_client(app)
    body = await (await client.get("/health")).json()
    assert body["safe_start"] == {"state": "waiting", "looked_s_ago": None, "used_since_look": None}


async def test_ui_in_is_never_driven_high_and_ui_in0_is_driven_first(bridge, fake_repl, tmp_path, settled):
    """Review 2: the output register is 0 before any ui_in pin is made an output (no high pulse onto the HAT), and
    ui_in[0] goes first (with it low the chip lets go of uio, and so of ui_in[1:3])."""
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    assert (await safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER)).step()).startswith("set: ")
    assert tt.high_pulses == [] and tt.made_outputs == list(range(8))


async def test_a_retry_after_a_failure_finishes_what_the_failed_try_began(bridge, fake_repl, tmp_path, settled):
    """Review 2: the failed try stopped the clock itself, so the retry is not told it is "not the start state"."""
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    tt.dip_on = {0}
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert (await start.step()).startswith("failed: the board did not take the safe state")
    assert tt.clock_hz == 0  # the failed try stopped it
    tt.dip_on = set()  # the switch is set off
    start._retry = (start._retry[0], 0.0, start._retry[2])  # FAILED_WAIT has passed
    assert (await start.step()) == (
        "set: clock stopped (was 0 Hz; its pin released), ui_in driven to 0 (read 0), uio released (uio_oe_pico was 0)"
    )
    assert tt.ui_in.value == 0 and driven(tt) == list(range(8)) and start._retry is None


def test_the_reply_says_already_safe_when_clock_ui_in_and_uio_oe_are_all_0():
    left = {"sdk": True, "enabled": "tt_um_factory_test", "mode": "ASIC_RP_CONTROL", "clock_was": 0,
            "ui_in_was": 0, "uio_oe_was": 0}  # fmt: skip
    assert safe.outcome(left).startswith("left: already safe")
    assert safe.outcome({**left, "ui_in_was": 1}).startswith("left: the factory test is not being clocked")
    assert safe.outcome({**left, "ui_in_was": 1}, visit=True).startswith("left: clock 0 Hz and ui_in 1 are not")


GPIO_OE_EXPR_LINE = (
    "        _fo_oe = machine.mem32[(0xd0000030 if (machine.mem32[0x40000000] >> 12) & 0xffff == 4"
    " else 0xd0000020)]\n"
)


class _Machine:
    def __init__(self, chip_id: int) -> None:
        self.mem32 = {0x40000000: chip_id}


@pytest.mark.parametrize(("part", "address"), [(2, 0xD0000020), (4, 0xD0000030)])
def test_gpio_oe_expr_by_chip(part, address):
    machine = _Machine((part << 12) | 0x927)
    assert eval(rpregs.GPIO_OE_EXPR, {"machine": machine}) == address  # noqa: S307 - the board-side expression


def test_safe_code_uses_the_expression():
    code = safe.safe_code(False, 12.5)
    assert f"machine.mem32[{rpregs.GPIO_OE_EXPR}]" in code
    assert GPIO_OE_EXPR_LINE in code
    assert "import sys" not in code
    assert "mem32[0xd0000020]" not in code


def test_an_rp2350_reply_whose_driven_pins_are_the_ones_made_outputs_is_set():
    reply = {
        "sdk": True, "enabled": idle.SDK_START_DESIGN, "mode": safe.SDK_MODE, "clock_was": 10, "acted": True,
        "held": [], "driven": list(range(8)), "clock": 0, "ui_in": 0, "uio_oe": 0,
        "ui_in_was": 1, "uio_oe_was": 0x0F,
    }  # fmt: skip
    assert safe.outcome(reply).startswith("set: ")


@pytest.mark.parametrize("visit", [False, True])
def test_safe_code_byte_identical(visit):
    """The text sent to the board is what the snapshot says; it has one flag and nothing else left to fill in."""
    snapshot = Path(__file__).parent / "data" / f"safe_code_visit_{str(visit).lower()}.txt"
    code = safe.safe_code(visit, 12.5)
    assert code == snapshot.read_text()
    assert designs.ui_in_guard(16, "_fo_r['held']") in code
    assert "__" not in code.replace("__name__", "")  # no placeholder survives
    assert f"if globals().get('_fo_mid') == '12.5' or (_fo_at if {visit} else _fo_r['clock_was']):" in code


# -- one more look after each visit (issue 31): a soft reset by a visitor undoes the safe state without closing the
# device, so when the last client has gone and the board has been quiet, the board is looked at once more --
def a_visit(app) -> None:
    """Somebody used the board and has left; it has been quiet for longer than the idle display's quiet time."""
    app["activity"].touch()
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1


async def made_safe_once(bridge, fake_repl, tmp_path, who=lambda: IS_OTHER):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, who)
    start = safe.SafeStart(app)
    assert (await start.step()).startswith("set: ")
    return app, start


async def test_a_visitor_who_soft_resets_the_board_and_leaves_has_it_made_safe_again(
    bridge, fake_repl, tmp_path, settled
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    tt = fake_repl.tt
    chip_sdk_started(fake_repl)  # the visitor's soft reset: the SDK's start state again, the device still open
    app["activity"].touch()  # the visit; the last client has just left
    said = bytes(fake_repl.transcript)
    await start.step()
    assert bytes(fake_repl.transcript) == said and tt.clock_hz == 10  # not before it has been quiet for a while
    health = start.health()
    assert health["used_since_look"] is True  # and /health does not claim the safe state is still there
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1
    assert (await start.step()) == SET.format(read=1, oe=0)
    assert (tt.clock_hz, tt.ui_in.value, driven(tt)) == (0, 0, list(range(8)))
    health = start.health()
    assert health["state"].startswith("set: ")
    assert health["used_since_look"] is False and 0 <= health["looked_s_ago"] < 5


async def test_a_project_a_visitor_selected_is_left_alone(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    tt = fake_repl.tt
    tt.shuttle.enabled = type("D", (), {"name": "tt_um_visitors"})()
    tt.ui_in.value, tt.clock_hz = 5, 1000
    a_visit(app)
    assert await start.step() == "left: tt_um_visitors is enabled"
    assert (tt.ui_in.value, tt.clock_hz) == (5, 1000)


async def test_a_mode_a_visitor_chose_is_left_alone(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    fake_repl.tt.mode_str = "ASIC_MANUAL_INPUTS"
    a_visit(app)
    assert await start.step() == "left: the board is in ASIC_MANUAL_INPUTS mode"
    assert fake_repl.tt.clock_hz == 10 and fake_repl.tt.ui_in.value == 1


async def test_a_factory_test_a_visitor_left_with_the_clock_stopped_is_left_alone(
    bridge, fake_repl, tmp_path, settled
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    fake_repl.tt.clock_hz = 0  # the visitor stopped it: not the SDK's start state
    a_visit(app)
    state = await start.step()
    assert state.startswith("left: clock 0 Hz and ui_in 1 are not the SDK's start values"), state
    assert fake_repl.tt.ui_in.value == 1


async def test_each_visit_gets_one_look_and_the_board_is_not_polled(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    for visit in range(2):
        chip_sdk_started(fake_repl)
        a_visit(app)
        assert (await start.step()).startswith("set: "), visit
        said = bytes(fake_repl.transcript)
        for _ in range(3):  # nobody uses the board: no more looks
            await start.step()
        assert bytes(fake_repl.transcript) == said


async def test_a_visitor_who_comes_back_during_the_wait_is_not_looked_at_until_the_next_quiet(
    bridge, fake_repl, tmp_path, settled
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    app["activity"].touch()  # the first visit's last client leaves
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT - 5  # nearly quiet enough
    client = object()
    app["websockets"].add(client)  # a client connects again
    app["activity"].touch()
    said = bytes(fake_repl.transcript)
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1  # however long it stays
    await start.step()
    assert bytes(fake_repl.transcript) == said and fake_repl.tt.clock_hz == 10  # never while a client is there
    app["websockets"].discard(client)
    app["activity"].touch()  # it leaves: a new quiet time starts
    await start.step()
    assert bytes(fake_repl.transcript) == said
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1
    assert (await start.step()).startswith("set: ")


@pytest.mark.parametrize("busy", ["repl", "taken"])
async def test_a_visit_is_not_looked_at_while_the_board_is_taken_by_something_else(
    bridge, fake_repl, tmp_path, settled, busy
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    a_visit(app)
    said = bytes(fake_repl.transcript)
    if busy == "taken":
        app["taken"].take()
    else:
        await app["repl"]._lock.acquire()
    await start.step()
    assert bytes(fake_repl.transcript) == said and start.state.startswith("set: ")  # nothing said, nothing changed
    if busy == "taken":
        app["taken"].release()
    else:
        app["repl"]._lock.release()
    assert (await start.step()).startswith("set: ") and fake_repl.tt.clock_hz == 0


async def test_an_exchange_that_fails_after_a_visit_is_said_and_tried_again_later_not_at_once(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    a_visit(app)
    with monkeypatch.context() as m:
        m.setattr(type(fake_repl.tt), "clock_project_stop", lambda self: None)  # the clock keeps running
        assert (await start.step()).startswith("failed: the board did not take the safe state")
        said = bytes(fake_repl.transcript)
        for _ in range(3):
            assert (await start.step()).startswith("failed: ")
        assert bytes(fake_repl.transcript) == said  # not polled
    assert start.health()["used_since_look"] is False
    start._retry = (start._retry[0], 0.0, start._retry[2])  # FAILED_WAIT has passed
    assert (await start.step()).startswith("set: ") and fake_repl.tt.clock_hz == 0
    assert start.health()["used_since_look"] is False


async def test_a_visit_to_a_board_that_is_not_a_chip_board_changes_nothing(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_FPGA)
    start = safe.SafeStart(app)
    assert await start.step() == "not a chip board"
    a_visit(app)
    assert await start.step() == "not a chip board" and fake_repl.transcript == b""


async def test_a_visitor_who_was_there_first_is_looked_at_after_leaving(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)
    client = object()
    app["websockets"].add(client)
    assert await start.step() == "left: the board was in use first"
    app["websockets"].discard(client)
    a_visit(app)  # the visitor leaves
    assert (await start.step()).startswith("set: ")


async def test_the_board_is_taken_for_the_look_after_a_visit_as_at_the_start(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    """A visitor who connects during the look is held, not bridged, as during the start-up look (`Taken`)."""
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    a_visit(app)
    real, seen = app["repl"].exec, []

    async def exec_(*args, **kwargs):
        seen.append(app["taken"].taken)
        return await real(*args, **kwargs)

    monkeypatch.setattr(app["repl"], "exec", exec_)
    assert (await start.step()).startswith("set: ") and seen == [True] and not app["taken"].taken


# -- review of the visit look: a visitor's own clock and inputs, a busy monitor, who used the board --
def visitors_choice(fake_repl, *, clock=1_000_000, ui_in=0x81) -> None:
    """The factory test selected by a visitor (the Commander does it), the board driving ui_in, as they chose."""
    chip_sdk_started(fake_repl)
    fake_repl.tt.clock_hz, fake_repl.tt.ui_in.value = clock, ui_in


@pytest.mark.parametrize(
    ("clock", "ui_in"), [(1_000_000, 0x81), (1_000_000, 1), (10, 0x81), (0, 1), (10, 0)], ids=lambda v: str(v)
)
async def test_after_a_visit_a_clock_or_inputs_that_are_not_the_sdks_start_values_are_left_alone(
    bridge, fake_repl, tmp_path, settled, clock, ui_in
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    visitors_choice(fake_repl, clock=clock, ui_in=ui_in)
    a_visit(app)
    state = await start.step()
    assert state.startswith("left: clock ") and "not the SDK's start values" in state
    assert f"clock {clock} Hz and ui_in {ui_in}" in state and "config.ini: 10 Hz, ui_in 1" in state
    tt = fake_repl.tt
    assert (tt.clock_hz, tt.ui_in.value, driven(tt)) == (clock, ui_in, list(range(8)))  # not stopped, not driven to 0


async def test_after_a_visit_both_at_the_sdks_start_values_is_made_safe(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    visitors_choice(fake_repl, clock=10, ui_in=1)
    a_visit(app)
    assert (await start.step()).startswith("set: ") and fake_repl.tt.clock_hz == 0


async def test_the_opening_look_keeps_its_own_rule_for_a_clock_and_inputs_that_are_not_the_start_values(
    bridge, fake_repl, tmp_path, settled
):
    visitors_choice(fake_repl)  # clocked, whatever the clock: as before
    assert (await safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER)).step()).startswith("set: ")


@pytest.mark.parametrize(
    ("section", "clock", "ui_in", "acts"),
    [
        ({"ui_in": 1}, 0, 1, True),  # no clock_frequency: the SDK stops the clock at its start
        ({"ui_in": 1}, 10, 1, False),
        ({"clock_frequency": 10}, 10, 0, True),  # no ui_in: the SDK does not set it; a board with ui_in 0
        ({"clock_frequency": 10}, 10, 1, False),
        ({"clock_frequency": 10, "ui_in": 0}, 10, 0, True),  # as on board de641070db746f27, ui_in already 0
        ({"clock_frequency": 10, "ui_in": 0}, 10, 1, False),
        (None, 0, 0, True),  # no section for the factory test: no clock, ui_in not set
        (None, 10, 0, False),
    ],
)
async def test_the_start_values_are_what_the_boards_config_ini_section_gives(
    bridge, fake_repl, tmp_path, settled, section, clock, ui_in, acts
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    sections = fake_repl.tt.user_config.sections
    sections.pop("tt_um_factory_test")
    if section is not None:
        sections["tt_um_factory_test"] = section
    chip_sdk_started(fake_repl)
    fake_repl.tt.clock_hz, fake_repl.tt.ui_in.value = clock, ui_in
    a_visit(app)
    state = await start.step()
    assert state.startswith("set: ") is acts, state
    assert (fake_repl.tt.ui_in.value == 0 and fake_repl.tt.clock_hz == 0) is acts or (clock, ui_in) == (0, 0)


async def test_a_config_that_cannot_be_read_leaves_the_board_alone_and_says_why(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    monkeypatch.setattr(type(fake_repl.tt.user_config), "has_project", lambda self, n: 1 / 0)
    a_visit(app)
    assert await start.step() == "left: the board's config.ini section could not be read (ZeroDivisionError)"
    assert fake_repl.tt.clock_hz == 10


# the Commander's monitor of uo_out: a timer on the board that prints `tt.uo_out=N` lines at any moment
@pytest.mark.parametrize("where", ["in_stdout", "in_stderr"])
async def test_a_busy_monitor_does_not_hide_the_reply(bridge, fake_repl, tmp_path, settled, where):
    chip_sdk_started(fake_repl)
    fake_repl.monitor[where] = 1
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    state = await start.step()
    if where == "in_stdout":
        assert state.startswith("set: ")  # picked out by its prefix
    else:  # the line lands where the REPL expects the end of stderr: retried soon, not after ten minutes
        assert state.startswith("failed: REPL task failed") and start._retry[1] - time.monotonic() <= safe.SOON
        assert fake_repl.tt.clock_hz == 0  # the board was made safe all the same
        start._retry = (start._retry[0], 0.0, start._retry[2])
        assert (await start.step()).startswith("left: already safe")


async def test_a_line_ahead_of_ok_is_tried_again_soon_a_few_times_not_after_ten_minutes(
    bridge, fake_repl, tmp_path, settled
):
    chip_sdk_started(fake_repl)
    fake_repl.monitor["before_ok"] = 100
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    for n in range(safe.SOON_TRIES):
        assert (await start.step()).startswith("failed: REPL protocol mismatch"), n
        assert start._retry[1] - time.monotonic() <= safe.SOON
        start._retry = (start._retry[0], 0.0, start._retry[2])  # the soon wait has passed
    assert (await start.step()).startswith("failed: REPL protocol mismatch")
    assert start._retry[1] - time.monotonic() > safe.SOON  # now the long wait
    fake_repl.monitor["before_ok"] = 0
    start._retry = (start._retry[0], 0.0, start._retry[2])
    assert (await start.step()).startswith("left: already safe")  # and a good reply ends it


async def test_a_failure_that_is_not_a_busy_monitor_waits_the_long_time_at_once(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    chip_sdk_started(fake_repl)
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    with monkeypatch.context() as m:
        m.setattr(type(fake_repl.tt), "clock_project_stop", lambda self: None)
        assert (await start.step()).startswith("failed: the board did not take the safe state")
    assert start._retry[1] - time.monotonic() > safe.SOON


# R1: one rule: a look acts at the SDK's start values, or when an earlier look's flag is on the board
async def test_a_retry_after_a_failed_look_keeps_the_start_value_rule(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    visitors_choice(fake_repl)  # 1 MHz, ui_in 0x81
    a_visit(app)
    fake_repl.monitor["before_ok"] = 1  # one monitor line ahead of OK: the exchange fails
    assert (await start.step()).startswith("failed: REPL protocol mismatch")
    start._retry = (start._retry[0], 0.0, start._retry[2])  # the soon wait has passed
    state = await start.step()
    assert state.startswith("left: clock 1000000 Hz and ui_in 129 are not the SDK's start values"), state
    tt = fake_repl.tt
    assert (tt.clock_hz, tt.ui_in.value) == (1_000_000, 0x81)  # a visitor's, not stopped, not driven to 0


async def test_a_retry_after_a_failed_look_that_made_the_board_safe_finds_it_so(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    a_visit(app)
    fake_repl.monitor["before_ok"] = 1
    assert (await start.step()).startswith("failed: REPL protocol mismatch")
    assert fake_repl.tt.clock_hz == 0  # the board did it; only its reply was lost
    start._retry = (start._retry[0], 0.0, start._retry[2])
    assert (await start.step()).startswith("left: already safe")


@pytest.mark.parametrize("looks", ["opening", "visit"])
async def test_a_look_whose_end_was_not_safe_is_finished_by_the_next_look(
    bridge, fake_repl, tmp_path, settled, looks
):
    """The flag on the board: the failed try stopped the clock itself, so the retry is not 'not the start state'."""
    if looks == "visit":
        app, start = await made_safe_once(bridge, fake_repl, tmp_path)
        chip_sdk_started(fake_repl)
        a_visit(app)
    else:
        chip_sdk_started(fake_repl)
        start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    fake_repl.tt.released_by_the_boot_check()
    fake_repl.tt.dip_on = {0}  # ui_in[0] held high: not a safe state, so the board keeps its flag
    assert (await start.step()).startswith("failed: the board did not take the safe state")
    assert fake_repl.tt.clock_hz == 0 and "_fo_mid" in fake_repl._globals
    fake_repl.tt.dip_on = set()
    start._retry = (start._retry[0], 0.0, start._retry[2])
    assert (await start.step()).startswith("set: ") and "_fo_mid" not in fake_repl._globals


async def test_a_soft_reset_clears_the_flag(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    fake_repl._globals["_fo_mid"] = True
    fake_repl.soft_reset()
    assert "_fo_mid" not in fake_repl._globals


# R2: after a failed opening look, a visitor's choice is looked at as after a visit
async def test_after_a_failed_opening_look_a_later_visitor_gets_the_visit_rule_and_the_quiet_time(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)
    real = app["repl"].exec

    async def broken(*args, **kwargs):
        raise ReplError("no good")

    monkeypatch.setattr(app["repl"], "exec", broken)
    assert (await start.step()).startswith("failed: ")
    monkeypatch.setattr(app["repl"], "exec", real)
    visitors_choice(fake_repl)  # the visitor selects the factory test with a clock and inputs of their own
    app["activity"].touch()  # ...and is still there: not looked at before the quiet time
    said = bytes(fake_repl.transcript)
    await start.step()
    assert bytes(fake_repl.transcript) == said
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1  # they have left
    state = await start.step()
    assert state.startswith("left: clock 1000000 Hz and ui_in 129 are not the SDK's start values"), state
    assert (fake_repl.tt.clock_hz, fake_repl.tt.ui_in.value) == (1_000_000, 0x81)


# R3: only the ui_in pins the chip drives are compared
async def test_a_pin_held_high_by_a_dip_switch_does_not_make_the_start_state_a_visitors_choice(
    bridge, fake_repl, tmp_path, settled
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    pin = tt.ui_pin(4)
    pin.mode = PIN_IN  # the SDK leaves a pin that is held high an input
    tt.dip_on = {4}
    assert tt.ui_in.value == 17  # reads 17 instead of 1
    a_visit(app)
    assert (await start.step()).startswith("set: "), start.state
    assert tt.clock_hz == 0


async def test_a_driven_pin_that_differs_is_still_a_visitors_choice(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    fake_repl.tt.ui_in.value = 0x11  # pin 4 driven high by the visitor
    a_visit(app)
    assert (await start.step()).startswith("left: clock 10 Hz and ui_in 17 are not the SDK's start values")


# S4: used_since_look
async def test_used_since_look_is_null_without_a_look_for_this_opening_and_a_reopening_alone_does_not_make_it_true(
    bridge, fake_repl, tmp_path, settled
):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)
    assert start.health()["used_since_look"] is None
    assert (await start.step()).startswith("set: ")
    assert start.health()["used_since_look"] is False
    bridge.opens += 1  # the board came back
    assert start.health()["used_since_look"] is None  # not looked at since it came back
    chip_sdk_started(fake_repl)
    assert (await start.step()).startswith("set: ") and start.health()["used_since_look"] is False


async def test_used_since_look_is_true_while_a_client_is_connected_and_after_it_has_used_the_board(
    bridge, fake_repl, tmp_path, settled
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    client = object()
    app["websockets"].add(client)
    assert start.health()["used_since_look"] is True  # connected: whatever it does, nothing is known to hold
    app["websockets"].discard(client)
    app["activity"].touch()
    assert start.health()["used_since_look"] is True


# the use stamp is taken before the look, not after it
async def test_a_visitor_who_comes_during_the_look_is_looked_at_after_leaving(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    chip_sdk_started(fake_repl)
    a_visit(app)
    real = app["repl"].exec

    async def exec_(*args, **kwargs):
        app["activity"].touch()  # somebody connects and leaves while the board is asked
        return await real(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(app["repl"], "exec", exec_)
        assert (await start.step()).startswith("set: ")
    assert start.health()["used_since_look"] is True
    assert start._visit != app["activity"].last  # R4: the stamp is the one from before the look
    chip_sdk_started(fake_repl)  # and that visitor soft-reset it
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1
    assert (await start.step()).startswith("set: ") and fake_repl.tt.clock_hz == 0


# the quiet time is the idle display's, whatever --idle-after says
async def test_the_visit_look_waits_the_idle_displays_quiet_time(bridge, fake_repl, tmp_path, settled):
    app, start = await made_safe_once(bridge, fake_repl, tmp_path)
    app["idle"] = idle.IdleDisplay(app, after=200.0)
    chip_sdk_started(fake_repl)
    app["activity"].touch()
    app["activity"].last -= 61  # more than the default minute, less than --idle-after
    said = bytes(fake_repl.transcript)
    await start.step()
    assert bytes(fake_repl.transcript) == said
    app["activity"].last -= 150
    assert (await start.step()).startswith("set: ")


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_a_look_that_failed_is_still_a_look_and_says_when(
    bridge, fake_repl, tmp_path, settled, monkeypatch, failure
):
    chip_sdk_started(fake_repl)
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)

    async def broken(*args, **kwargs):
        raise ReplError("no good") if failure == "error" else TimeoutError()

    monkeypatch.setattr(app["repl"], "exec", broken)
    assert (await start.step()).startswith("failed: ")
    health = start.health()
    assert health["looked_s_ago"] == 0
    assert health["used_since_look"] is False


async def test_the_soon_count_starts_again_when_the_board_is_opened_again(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    fake_repl.monitor["before_ok"] = 100
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    for _ in range(safe.SOON_TRIES):
        assert (await start.step()).startswith("failed: REPL protocol mismatch")
        start._retry = (start._retry[0], 0.0, start._retry[2])
    bridge.opens += 1  # the board came back
    assert (await start.step()).startswith("failed: REPL protocol mismatch")
    assert start._retry[1] - time.monotonic() <= safe.SOON  # a soon wait again, not the long one


# M1: the marker on the board belongs to the look that set it; a visitor's use ends it
@pytest.mark.parametrize("visitor", ["1 MHz", "clock stopped"])
@pytest.mark.parametrize("switch", ["on", "off"])
async def test_a_marker_left_by_a_failed_look_does_not_outlive_a_visitor(
    bridge, fake_repl, tmp_path, settled, visitor, switch
):
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    tt.dip_on = {0}  # ui_in[0] held high: the opening look cannot make the board safe, and leaves its marker
    app = an_app(bridge, tmp_path, lambda: IS_OTHER)
    start = safe.SafeStart(app)
    assert (await start.step()).startswith("failed: the board did not take the safe state")
    assert "_fo_mid" in fake_repl._globals
    # a visitor, with no soft reset, chooses a clock and inputs of their own, and leaves
    clock = 1_000_000 if visitor == "1 MHz" else 0
    tt.clock_hz = clock
    tt.ui_in.value = 0x81
    tt.dip_on = {0} if switch == "on" else set()
    app["activity"].touch()
    app["activity"].last -= idle.IDLE_AFTER_DEFAULT + 1
    before = (tt.clock_hz, tt.ui_in.value, driven(tt))  # (the fake's pins read what the HAT and the counter make of it)
    state = await start.step()
    assert state.startswith("left: clock "), state
    assert (tt.clock_hz, tt.ui_in.value, driven(tt)) == before and tt.clock_hz == clock


async def test_a_retry_with_no_use_in_between_still_finishes_the_failed_look(bridge, fake_repl, tmp_path, settled):
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    tt.released_by_the_boot_check()
    tt.dip_on = {0}
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    assert (await start.step()).startswith("failed: ")
    tt.dip_on = set()
    start._retry = (start._retry[0], 0.0, start._retry[2])
    assert (await start.step()).startswith("set: ")


# M2: the board keeps the marker for every failure outcome() would raise on
async def test_a_look_whose_driven_pins_are_not_all_accounted_for_keeps_its_marker(
    bridge, fake_repl, tmp_path, settled, monkeypatch
):
    chip_sdk_started(fake_repl)
    tt = fake_repl.tt
    real = type(tt).gpio_oe
    gpio = tt.ui_pin(7).gpio_num
    start = safe.SafeStart(an_app(bridge, tmp_path, lambda: IS_OTHER))
    with monkeypatch.context() as m:
        m.setattr(type(tt), "gpio_oe", lambda self: real(self) & ~(1 << gpio))  # pin 7 not reported as driven
        assert (await start.step()).startswith("failed: the board did not take the safe state")
    assert "_fo_mid" in fake_repl._globals
    start._retry = (start._retry[0], 0.0, start._retry[2])
    assert (await start.step()).startswith("set: ") and "_fo_mid" not in fake_repl._globals


# M3
def test_a_uio_oe_pico_that_is_not_0_is_not_already_safe():
    left = {"sdk": True, "enabled": "tt_um_factory_test", "mode": "ASIC_RP_CONTROL", "clock_was": 0,
            "ui_in_was": 0, "uio_oe_was": 4}  # fmt: skip
    assert safe.outcome(left).startswith("left: the factory test is not being clocked")
    assert safe.outcome(left, visit=True).startswith("left: clock 0 Hz and ui_in 0 are not")

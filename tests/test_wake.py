"""The remote-keys wake (0.7.2): a dark Frame is lit by the state it is in, and tv_on stays with it until the
screen reads on.

Pure tests. A simulated TV stands in for the real one on a test clock: asleep (nothing answers; a magic packet
lights it a few seconds later), awake in standby (it answers ``standby``, ignores magic packets, and a
power-key press lights it), or lit (where a power-key press would switch it out of Art Mode). The cases are
the ones measured on a 2023 Frame on Wi-Fi (docs/POWER_COMMANDS.md).
"""

from __future__ import annotations

import logging

import pytest

from custom_components.frame_art_shuffler import frame_tv
from custom_components.frame_art_shuffler.const import POWER_CONTROL_REMOTE_KEYS
from custom_components.frame_art_shuffler.samsungtvws import exceptions as tv_exceptions

IP = "192.0.2.40"
MAC = "aa:bb:cc:dd:ee:ff"

ASLEEP, STANDBY, LIT, GONE = "asleep", "standby", "on", "gone"


class Clock:
    """time.monotonic and time.sleep for frame_tv: sleeping advances the clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class SimTV:
    """A Frame as the wake sees it. ``plan`` is a list of (from_time, state) the TV follows by itself."""

    WAKE_SECONDS = 3.0  # asleep to lit after a magic packet
    KEY_SECONDS = 1.3  # standby to lit after a power-key press
    CONNECT_SECONDS = 0.4  # opening the remote channel

    def __init__(self, clock: Clock, state: str = ASLEEP) -> None:
        self.clock = clock
        self.t0 = clock.now
        self.plan: list[tuple[float, str]] = [(0.0, state)]
        self.packets: list[tuple[float, str]] = []  # (seconds into the test, destination)
        self.keys: list[float] = []
        self.toggled_out_of_art_mode = False
        self.deaf = False  # asleep and not acting on magic packets
        self.deaf_until = 0.0  # ... or not before this many seconds into the test
        self.wakes_to = LIT  # what a magic packet brings a sleeping TV to
        self.transit: float = 0.0  # seconds a waking TV reads standby before it reads on
        self.key_refused = False
        self.reports_power_state = True
        self.reads_while_gone = 0

    def elapsed(self) -> float:
        return round(self.clock.now - self.t0, 3)

    def at(self, seconds: float, state: str) -> None:
        """From ``seconds`` into the test the TV is in ``state`` (later entries win)."""
        self.plan.append((seconds, state))
        self.plan.sort()

    def state(self) -> str:
        current = self.plan[0][1]
        for start, state in self.plan:
            if start <= self.elapsed():
                current = state
        return current

    # --- what frame_tv is given in place of the real TV -------------------------------------------

    def read(self, ip, timeout):
        assert frame_tv._power_lock(IP).locked(), "the wake reads the TV outside its power lock"
        state = self.state()
        if state == GONE:
            # Off the network, as measured from a Home Assistant box: the system's "host is unreachable" comes
            # after 0.2 to 0.6 s when a MAC lookup is already under way (2 reads of 8), and otherwise the
            # read's own timeout comes first and it looks like a sleeping TV (6 of 8).
            self.reads_while_gone += 1
            if self.reads_while_gone % 4 == 0:
                self.clock.now += 0.2
                return None, "unreachable"
            self.clock.now += timeout
            return None, "silent"
        if state == ASLEEP:
            self.clock.now += timeout  # nothing answers: the read runs out its time
            return None, "silent"
        self.clock.now += 0.05
        if not self.reports_power_state:
            return None, "no power state"
        return state, state

    def packet(self, mac, address=frame_tv._WOL_BROADCAST_IP):
        assert mac == MAC
        self.packets.append((self.elapsed(), address))
        if self.state() == ASLEEP and not self.deaf and self.elapsed() >= self.deaf_until:
            # later packets to a TV already on its way up change nothing
            if not any(state != ASLEEP for start, state in self.plan if start > self.elapsed()):
                if self.transit:
                    self.at(self.elapsed() + self.WAKE_SECONDS - self.transit, STANDBY)
                self.at(self.elapsed() + self.WAKE_SECONDS, self.wakes_to)

    def remote(self, ip, token_path, timeout=None):
        tv = self

        class Remote:
            def open(self):
                if tv.state() in (ASLEEP, GONE):
                    tv.clock.now += timeout or 8
                    raise frame_tv.FrameArtConnectionError("timed out")
                tv.clock.now += tv.CONNECT_SECONDS
                if tv.key_refused:
                    raise tv_exceptions.ConnectionFailure({"event": "ms.channel.timeOut", "token": "12345678"})

            def send_key(self, key):
                assert key == "KEY_POWER"
                tv.keys.append(tv.elapsed())
                if tv.state() == LIT:
                    tv.toggled_out_of_art_mode = True
                elif tv.state() == STANDBY:
                    tv.at(tv.elapsed() + tv.KEY_SECONDS, LIT)
                tv.clock.now += 1  # the client's own pause after a key

            def close(self):
                pass

        return Remote()


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(frame_tv.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(frame_tv.time, "sleep", clock.sleep)
    return clock


@pytest.fixture
def tv(monkeypatch, clock, tmp_path):
    tv = SimTV(clock)
    monkeypatch.setattr(frame_tv, "TOKEN_DIR", tmp_path)
    monkeypatch.setattr(frame_tv, "_read_power_state", tv.read)
    monkeypatch.setattr(frame_tv, "_send_wake_on_lan", tv.packet)
    monkeypatch.setattr(frame_tv, "_build_client", tv.remote)
    monkeypatch.setattr(frame_tv, "_last_magic_packet", {})
    monkeypatch.setattr(frame_tv, "_power_locks", {})
    return tv


# --- the two dark states -------------------------------------------------------------------------------


def test_a_sleeping_tv_gets_magic_packets_by_both_paths_and_no_key(tv, caplog):
    caplog.set_level(logging.INFO)
    assert frame_tv.tv_on(IP, MAC) is True
    assert [dest for _, dest in tv.packets] == [frame_tv._WOL_BROADCAST_IP, IP]  # one round was enough
    assert tv.packets[0][0] == frame_tv._WAKE_STATE_TIMEOUT  # sent as soon as the first read went unanswered
    assert tv.keys == []
    assert tv.elapsed() < 8
    assert "1 round of magic packets" in caplog.text and "silent x" in caplog.text


def test_a_tv_awake_in_standby_gets_the_power_key_at_once_and_no_packet(tv, caplog):
    """2023 Frame, a walk-in ten minutes after its screen went off: it was answering ``standby``, ignored both
    magic packets and stayed dark until the next walk-in. A power-key press lights it in a second or two."""
    caplog.set_level(logging.INFO)
    tv.at(0, STANDBY)
    assert frame_tv.tv_on(IP, MAC, POWER_CONTROL_REMOTE_KEYS) is True
    assert tv.packets == []
    assert tv.keys == [pytest.approx(0.45)]  # one read, the channel opened, the key
    assert tv.elapsed() < 4
    assert not tv.toggled_out_of_art_mode
    assert "awake in standby" in caplog.text and "1 power-key press;" in caplog.text


def test_a_lit_tv_is_left_alone(tv):
    tv.at(0, LIT)
    assert frame_tv.tv_on(IP, MAC) is True
    assert tv.packets == [] and tv.keys == []


# --- the power key is a toggle on a lit screen -----------------------------------------------------------


def test_a_waking_tv_that_reads_standby_on_its_way_up_gets_no_key(tv):
    """A magic packet's wake can read ``standby`` for a few seconds before ``on`` (seen for up to 7 s). A key
    then would land on the lit screen and switch it to TV mode."""
    tv.WAKE_SECONDS, tv.transit = 9.0, 7.0
    assert frame_tv.tv_on(IP, MAC) is True
    assert tv.keys == [] and not tv.toggled_out_of_art_mode
    assert len(tv.packets) == 2  # nothing more once it answered


def test_a_tv_a_packet_brought_only_to_standby_gets_the_key_after_the_settle_time(tv):
    tv.wakes_to = STANDBY
    assert frame_tv.tv_on(IP, MAC) is True
    first_packet = tv.packets[0][0]
    assert len(tv.keys) == 1
    assert tv.keys[0] - first_packet >= frame_tv._WOL_SETTLE_SECONDS
    assert not tv.toggled_out_of_art_mode


def test_a_packet_from_an_earlier_wake_still_counts_for_the_settle_time(tv, clock):
    """A second wake must not press the key on a TV the first wake's packet is still bringing up."""
    tv.deaf = True
    with pytest.raises(frame_tv.FrameArtWakeError):
        frame_tv.tv_on(IP, MAC)
    last_packet = tv.packets[-1][0]
    tv.at(tv.elapsed(), STANDBY)  # the TV comes up into standby right after the first wake gave up
    assert frame_tv.tv_on(IP, MAC) is True
    assert tv.keys[0] - last_packet >= frame_tv._WOL_SETTLE_SECONDS


# --- staying with it --------------------------------------------------------------------------------------


def test_a_tv_that_falls_asleep_before_the_key_lands_is_woken_by_packet(tv, caplog):
    """The standby minute ends between the read and the key: the press is not delivered, the next read finds
    the TV asleep, and the packets light it."""
    caplog.set_level(logging.INFO)
    tv.at(0, STANDBY)
    tv.at(0.04, ASLEEP)
    assert frame_tv.tv_on(IP, MAC) is True
    assert tv.keys == [] and len(tv.packets) == 2
    assert "was not delivered" in caplog.text


def test_a_sleeping_tv_that_misses_the_first_packets_gets_them_again(tv):
    tv.deaf_until = 12
    assert frame_tv.tv_on(IP, MAC) is True
    rounds = [t for t, dest in tv.packets if dest == IP]
    assert len(rounds) >= 3
    assert all(b - a >= frame_tv._WOL_REPEAT_SECONDS for a, b in zip(rounds, rounds[1:]))


def test_a_tv_that_never_answers_raises_after_the_budget_and_says_what_it_saw(tv):
    """Off the network (a power loss, or its Wi-Fi lost while it slept): nothing more can be done from here,
    and the message says so, because most of its reads look like a sleeping TV's."""
    tv.at(0, GONE)
    with pytest.raises(frame_tv.FrameArtWakeError) as caught:
        frame_tv.tv_on(IP, MAC)
    assert frame_tv._WAKE_BUDGET_SECONDS <= tv.elapsed() < frame_tv._WAKE_BUDGET_SECONDS + 5
    text = str(caught.value)
    assert f"within {frame_tv._WAKE_BUDGET_SECONDS} s" in text and "rounds of magic packets" in text
    assert "silent x" in text and "unreachable x" in text
    assert "the TV is off the network" in text and "its remote or its own power button" in text
    assert tv.keys == []
    assert isinstance(caught.value, frame_tv.FrameArtConnectionError)  # what every caller already handles


def test_a_sleeping_tv_that_never_wakes_is_not_called_off_the_network(tv):
    """Its Wi-Fi answers for its address and the TV does not: every read runs out its time."""
    tv.deaf = True
    with pytest.raises(frame_tv.FrameArtWakeError) as caught:
        frame_tv.tv_on(IP, MAC)
    text = str(caught.value)
    assert "silent x" in text and "unreachable" not in text and "off the network" not in text


def test_a_tv_that_stays_in_standby_gets_a_few_presses_then_the_wake_gives_up(tv):
    tv.at(0, STANDBY)
    tv.key_refused = True  # the remote channel does not take the key
    with pytest.raises(frame_tv.FrameArtWakeError, match="3 power-key presses; reads while dark: standby x"):
        frame_tv.tv_on(IP, MAC)
    assert tv.packets == []


def test_an_undelivered_key_keeps_the_token_out_of_the_log(tv, caplog):
    caplog.set_level(logging.DEBUG)
    tv.at(0, STANDBY)
    tv.key_refused = True
    with pytest.raises(frame_tv.FrameArtWakeError):
        frame_tv.tv_on(IP, MAC)
    assert "was not delivered" in caplog.text and "12345678" not in caplog.text


def test_a_tv_whose_reply_names_no_power_state_gets_packets_only(tv):
    """Without a power state the screen cannot be known to be dark, so no key (the behaviour before 0.7.2)."""
    tv.at(0, STANDBY)
    tv.reports_power_state = False
    with pytest.raises(frame_tv.FrameArtWakeError, match="no power state x"):
        frame_tv.tv_on(IP, MAC)
    assert tv.keys == [] and tv.packets


def test_a_tv_without_a_mac_cannot_be_woken_from_sleep():
    with pytest.raises(frame_tv.FrameArtConnectionError, match="Invalid MAC"):
        frame_tv._send_magic_packets(IP, None)


# --- one power sequence at a time --------------------------------------------------------------------------


def test_the_off_runs_under_the_same_lock_as_the_wake(monkeypatch, tv):
    held = []

    class Remote:
        def open(self):
            pass

        def hold_key(self, key, seconds):
            held.append((key, seconds, frame_tv._power_lock(IP).locked()))

        def close(self):
            pass

    monkeypatch.setattr(frame_tv, "_build_client", lambda ip, path, timeout=None: Remote())
    monkeypatch.setattr(frame_tv, "is_screen_on", lambda ip, timeout=None: True)
    frame_tv.tv_off(IP)
    assert held == [("KEY_POWER", 3, True)]
    assert not frame_tv._power_lock(IP).locked()


def test_the_lock_is_released_when_a_wake_fails(tv):
    tv.at(0, GONE)
    with pytest.raises(frame_tv.FrameArtWakeError):
        frame_tv.tv_on(IP, MAC)
    assert not frame_tv._power_lock(IP).locked()


# --- the pieces --------------------------------------------------------------------------------------------


def test_magic_packets_go_to_the_broadcast_and_to_the_tv(monkeypatch):
    sent = []

    class Socket:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def setsockopt(self, *args):
            pass

        def sendto(self, payload, destination):
            sent.append((payload, destination))

    monkeypatch.setattr(frame_tv.socket, "socket", Socket)
    frame_tv._send_magic_packets(IP, MAC)
    assert [destination for _, destination in sent] == [("255.255.255.255", 9), (IP, 9)]
    assert sent[0][0] == sent[1][0] == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16


def test_a_failed_send_to_the_tv_does_not_stop_the_wake(monkeypatch):
    sent = []

    def send(mac, address=frame_tv._WOL_BROADCAST_IP):
        if address == IP:
            raise frame_tv.FrameArtConnectionError("no route")
        sent.append(address)

    monkeypatch.setattr(frame_tv, "_send_wake_on_lan", send)
    frame_tv._send_magic_packets(IP, MAC)
    assert sent == [frame_tv._WOL_BROADCAST_IP]


@pytest.mark.parametrize(
    ("cause", "note"),
    [
        ("HTTPSConnectionPool(host='192.0.2.40', port=8002): Max retries exceeded (Caused by ConnectTimeoutError('timed out'))", "silent"),
        # the two texts an off-network TV gave on a Home Assistant box (musl), 6 and 2 reads of 8
        (
            "HTTPSConnectionPool(host='192.0.2.40', port=8002): Max retries exceeded with url: /api/v2/ (Caused by "
            "ConnectTimeoutError(<HTTPSConnection(host='192.0.2.40', port=8002) at 0x7f>, 'Connection to 192.0.2.40 "
            "timed out. (connect timeout=1.5)'))",
            "silent",
        ),
        (
            "HTTPSConnectionPool(host='192.0.2.40', port=8002): Max retries exceeded with url: /api/v2/ (Caused by "
            "NewConnectionError(\"HTTPSConnection(host='192.0.2.40', port=8002): Failed to establish a new "
            "connection: [Errno 113] Host is unreachable\"))",
            "unreachable",
        ),
        ("Failed to establish a new connection: [Errno 111] Connection refused", "refused"),
        ("Failed to establish a new connection: [Errno 113] No route to host", "unreachable"),  # glibc's words
        ("Failed to establish a new connection: [Errno 101] Network unreachable", "unreachable"),
        ("HTTPSConnectionPool(host='192.0.2.40', port=8002): Read timed out. (read timeout=1.5)", "stalled"),
    ],
)
def test_a_read_that_gets_no_state_says_how(monkeypatch, cause, note):
    from custom_components.frame_art_shuffler.samsungtvws.rest import SamsungTVRest

    def rest_device_info(self):
        raise tv_exceptions.HttpApiError("TV unreachable or feature not supported on this model.") from OSError(cause)

    monkeypatch.setattr(SamsungTVRest, "rest_device_info", rest_device_info)
    assert frame_tv._read_power_state(IP, 1.5) == (None, note)
    assert frame_tv.power_state(IP) is None


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"device": {"PowerState": "on"}}, ("on", "on")),
        ({"device": {"PowerState": "standby"}}, ("standby", "standby")),
        ({"device": {"name": "an older TV"}}, (None, "no power state")),
    ],
)
def test_a_read_gives_the_tvs_own_word(monkeypatch, reply, expected):
    from custom_components.frame_art_shuffler.samsungtvws.rest import SamsungTVRest

    monkeypatch.setattr(SamsungTVRest, "rest_device_info", lambda self: reply)
    assert frame_tv._read_power_state(IP, 1.5) == expected
    assert frame_tv.power_state(IP) == expected[0]

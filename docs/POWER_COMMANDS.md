# Frame TV Power Command Implementation

> Since 0.5.0 this page is the `remote_keys` power control, the default. Frames that ignore the power-key hold
> (2024 on) use `ip_control`, a real standby over Samsung IP Control: see `docs/POWER_CONTROL.md`.

## Overview

This integration implements Frame TV-specific power commands that match the behavior of Home Assistant's Samsung Smart TV integration.

## How It Works

### Power Off (`tv_off`)

```python
remote.hold_key("KEY_POWER", 3)
```

- **Holds** the `KEY_POWER` button for **3 seconds**
- This is Frame TV-specific behavior (discovered from HA core `samsungtv` integration)
- **Result**: Screen turns off while TV stays in art mode
- **Same as**: Samsung Smart TV integration's `media_player.turn_off` for Frame TVs

### Power On (`tv_on`)

Since 0.7.2 the wake reads which of two dark states the TV is in, sends the command that state takes, and stays
with the TV until its REST power state reads `on` (`_tv_on_remote_keys`). Before, it sent two Wake-on-LAN
packets 12 s apart whatever the TV was doing and returned; a wake that found the TV awake in standby did
nothing, and nothing tried again until the next motion.

| The dark TV | How it reads | What lights it | What does not |
|---|---|---|---|
| **Asleep** | Nothing answers on its address (its Wi-Fi still answers ARP for it) | A Wake-on-LAN magic packet: lit, in Art Mode, 2 to 10 s later | A power key: there is nothing to connect to |
| **Awake in standby** | REST `PowerState` is `standby`, answered in about 0.05 s; ping and the art channel answer too | A `KEY_POWER` click over the remote channel: lit, in Art Mode, in a second or two | Magic packets: ignored, broadcast or addressed to the TV |

The TV is awake in standby for about 15 s after every screen-off (once 80 s), and for 40 to 60 s at a time when
it wakes by itself in standby, at no fixed time (six such minutes in 39 hours, from 84 s to 41 min after a
screen-off, none in a night's sleep).

```python
while the screen does not read on (up to 90 s):
    state = REST power state                      # 1.5 s timeout: an awake TV answers in 0.05 s
    if state == "standby":
        press KEY_POWER                           # not within 15 s of a magic packet; again after 10 s; 3 at most
    else:                                         # no answer
        send the magic packet twice               # to the LAN broadcast and to the TV's own address; again every 5 s
    wait 1 s
```

- **Why the key is guarded.** `KEY_POWER` is a toggle on a lit screen (Art Mode to TV mode). It is pressed only on
  a `standby` read taken just before, and not within 15 s of a magic packet, because a sleeping TV on its way up
  can read `standby` for a few seconds before `on` (seen once, for up to 7 s; every measured wake read `on` within
  10 s of its packet). The time of the last packet is kept per TV across calls. One power sequence runs per TV at
  a time (`_power_lock`; `tv_off` holds it too), so a second wake finds the screen on and does nothing. If a
  press did land on a lit screen, the next shuffle's upload puts Art Mode back (`_ensure_art_mode`).
- **Why two packets.** One wakes the TV; the two take different paths. An access point sends a broadcast to a
  power-saving Wi-Fi client once, unacknowledged. A sleeping Frame's Wi-Fi answers ARP for its address, so a
  packet to that address goes as ordinary unicast, acknowledged and retried. Either one alone woke the TV.
- **A TV whose REST reply names no power state** gets magic packets only, as before 0.7.2: a key press needs to
  know the screen is dark.
- **When the screen stays dark** for 90 s, `tv_on` raises `FrameArtWakeError` (a `FrameArtConnectionError`) that
  says what was sent and what the TV answered, for example `3 rounds of magic packets; reads while dark: silent
  x12, refused x4`. `silent` is a sleeping TV, `refused` a TV whose network is up before its API (starting up or
  shutting down), `stalled` a connection taken and left unanswered. `unreachable` is a TV off the network:
  nothing on the LAN answers for its address, after a power loss or when it lost its Wi-Fi while asleep ("Off
  the network" below), and only its remote or its own button brings it back. Most reads of such a TV still say
  `silent`, because the read's 1.5 s timeout usually comes before the system gives up looking for the address:
  one 90 s wake of a Frame off the network counted `silent x27, unreachable x16`. So one `unreachable` in the
  account tells, and the message then ends `the TV is off the network: its remote or its own power button
  brings it back`. (0.7.3. In 0.7.2 the check knew only glibc's words for that error, "No route to host";
  Home Assistant's container uses musl, which says "Host is unreachable", so there an off-network TV read
  `silent x43` like a sleeping one.) A wake that worked logs the same account at INFO (`TV <ip> screen on after
  4.1 s (1 round of magic packets; reads while dark: silent x2)`). Motion control writes its `Wake sent, no
  answer from TV` activity line from the error and tries again at the next motion.
- The TV comes back in the mode it was switched off in. Call `set_art_mode()` afterwards to make sure of Art
  Mode, as the Power switch, the On+Art Mode button and the `turn_on_tv` service do.

#### Measured (a 2023 Frame on Wi-Fi, QN32LS03C, Tizen 8; 2026-11-29 to 2026-12-01)

- **Asleep, one magic packet**: lit 1.9 to 10 s after it in 10 of 12 wakes in the integration's log, always
  before the second packet of the old pair; by hand, a broadcast lit it in 2.8 s and 2.4 s and a packet to the
  TV's own address in 2.1 s. The screen came back in Art Mode each time.
- **Awake in standby, magic packets**: 6 of 6 ignored (the two of the missed wake below; four by hand in the
  15 s after an off, broadcast and addressed).
- **Awake in standby, `KEY_POWER` click**: REST read `on` 1.3 s after the key was sent, Art Mode on.
- **0.7.2's wake on that TV** (2026-12-01, the changed module run by hand against it): asleep, `tv_on`
  returned with the screen on after 3.9 s and 4.1 s (the packets go out 1.5 s in, when the first read has gone
  unanswered); awake in standby 2 s and 8 s after an off, after 2.7 s and 2.8 s, one power-key press each;
  already lit, at once with nothing sent. Art Mode read on after every one.
- **What does not put a sleeping TV into standby**: the integration's own 10-second status read (it sleeps
  through thousands of them, 10 hours at a stretch); the brightness timer's connection attempts to a dark TV
  (26 of 29 episodes changed nothing, two were overtaken by a wake that was coming anyway, and one found the
  TV in a standby minute 33 s after its first try, a coincidence); a TCP connection attempt to its DLNA port
  (9197) or its AirPlay port (7000); an SSDP search for media renderers; an mDNS AirPlay browse. So the standby
  minutes are the TV's own.
- **The wake that was missed** (what led here): the screen went off after an hour without motion; 9.7 min later
  the TV was three seconds into one of its standby minutes when someone walked in; both magic packets were
  ignored, the check logged `Wake sent, no answer from TV`, and the screen stayed dark until the next walk-in,
  13 minutes later.

#### Open: a sleeping TV that took minutes to light

Twice in those 39 hours a TV that was asleep (74 and 97 min after its screen-off) answered nothing for 228 s
and 418 s after the first magic packet and then lit by itself, in Art Mode, with nobody in the room. Its Wi-Fi
association never dropped. A media server on the LAN logged its only discovery timeout of those two days four
minutes into the second one, which fits a TV that was starting up slowly (the line does not name the device).
The cause is not known and it did not repeat on request (wakes 64 and 75 min into sleep lit in 2.8 s and
2.0 s, the TV silent for the whole of the second sleep). Since 0.7.2
such a wake is repeated for 90 s by both packet paths, and its log line says whether the TV was `silent` or
`refused` connections on the way; read that line first when it happens again.

#### Off the network: a sleeping TV whose access point restarted

A third dark state has no remedy from here. On 2026-12-01 that TV's access point restarted while the TV slept.
The TV joined a neighbouring access point within four minutes, was dropped from it three times in the next
ten, and then stopped trying: nothing answered for its address, not even the address lookup that its Wi-Fi
answers all through a sleep, until it was turned on at the TV. In the Wi-Fi controller the TV was locked to
its own access point, the likely reason the neighbour would not keep it (the room's eight other clients moved
over and stayed; the controller's log gives no reason for a disconnect). No power was lost that night, so the
power-loss case in `CLAUDE.md` is not the only way into this state, and may itself have been the access points
restarting in the blip.

- A wake of such a TV runs its 90 s and fails. From 0.7.3 its message says the TV is off the network (0.7.2
  on Home Assistant OS words it like a sleeping TV, `silent` only).
- From the Home Assistant host, `ip neigh show <the TV's address>` reads `FAILED` or `INCOMPLETE` for it, and
  `REACHABLE` or `STALE` for a TV that is only asleep.
- What should prevent it is on the network side, and is not tested yet: no lock to one access point for a TV
  that sleeps. A wired connection takes the access point out of it (the same house's wired Frame missed no
  wake that week), where the TV has a LAN port: Samsung lists none for the 32 in Frame.

#### What the two-packet rule was

Until 0.7.2 this page said a Frame needs two packets at least 12 s apart: the first to wake "the network
interface", the second to light the screen, with 2 s and 5 s gaps and single packets failing. The measurements
above do not show that: one packet lights a sleeping TV, and no packet lights one that is awake in standby. The
old tests most likely ran in the minute after a screen-off, where every packet is ignored until the TV has
fallen asleep, so a later packet "worked" and an earlier one did not.

### Switch to Art Mode (`set_art_mode`)

```python
remote.send_key("KEY_POWER")
```

- Sends a single `KEY_POWER` press
- **Result**: Switches TV from TV/app content to art mode
- **Works reliably** even when actively watching TV or using apps
- Discovered from Nick Waterton's `async_art_ensure_art_mode.py` example

## Why This Matters

Frame TVs have special power behavior:

1. **Art mode is a standby state** - the TV is "on" but in low power
2. **KEY_POWER press when showing content** - switches TV to art mode
3. **KEY_POWER hold (3s) when in art mode** - turns screen off while staying in art mode
4. **KEY_POWER press when screen off** - turns screen back on
5. **Other keys** (KEY_HOME, KEY_MENU) - fully wake the TV from art mode to normal TV operation

## Source Code Reference

From Home Assistant core `homeassistant/components/samsungtv/bridge.py`:

```python
async def _async_send_power_off(self) -> None:
    """Send power off command to remote."""
    if self._get_device_spec("FrameTVSupport") == "true":
        await self._async_send_commands(SendRemoteKey.hold("KEY_POWER", 3))
    else:
        await self._async_send_commands([SendRemoteKey.click("KEY_POWER")])
```

## Integration Modes

### Standalone Mode
- This integration handles all Frame TV control
- Users don't need Samsung Smart TV integration
- Simple, focused on art mode

### Hybrid Mode (Optional)
- Install both `frame_art_shuffler` + `samsungtv` integration
- Use Samsung integration for media_player features (volume, apps, channels)
- Use this integration for art-specific operations
- Both share the same token file - no additional authorization needed

## Testing

```bash
# Test power off (screen should turn off, TV stays in art mode)
python scripts/frame_tv_cli.py 192.168.1.249 off

# Test power on (returns once the screen reads on; --debug shows what it read and sent)
python scripts/frame_tv_cli.py 192.168.1.249 on --mac AA:BB:CC:DD:EE:FF

# Verify art mode still works
python scripts/frame_tv_cli.py 192.168.1.249 brightness 5
```

## Implementation History

- Initial implementation used `KEY_POWEROFF` / `KEY_POWER` fallback (didn't work correctly)
- Updated to use `hold_key("KEY_POWER", 3)` after discovering Frame-specific behavior in HA core
- Verified working with Samsung Frame TV (2024 model)
- 0.7.2: the wake reads the TV's state first (a power key for a TV awake in standby, magic packets for a
  sleeping one), checks the screen and keeps trying for 90 s; the two-packet, 12-second rule retired

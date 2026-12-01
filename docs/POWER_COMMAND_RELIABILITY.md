# Power Command Reliability

> The first sections are the early REST timing notes (the retries `tv_off()` still has; the `tv_on()` they show
> is long gone). How the wake works now is under "WOL Wake Reliability" below and in `docs/POWER_COMMANDS.md`.

## Issue: REST API Timing

Samsung Frame TVs occasionally have timing issues where the REST API endpoint used during client initialization is temporarily unavailable or slow to respond.

## Symptoms

```bash
$ python scripts/frame_tv_cli.py 192.168.1.249 off
Error: Unable to connect to TV 192.168.1.249: TV unreachable or feature not supported

$ python scripts/frame_tv_cli.py 192.168.1.249 status
TV is in art mode

$ python scripts/frame_tv_cli.py 192.168.1.249 off
Power off command sent  # Works now
```

## Root Cause

The `tv_on()` (after sending Wake-on-LAN) and `tv_off()` functions use the remote control interface, which requires initializing a `SamsungTVWS` client. During initialization, the library:

1. Connects to the REST API endpoint (`http://TV_IP:8001/api/v2/`)
2. Calls `get_model_year()` to determine TV capabilities
3. If the REST API doesn't respond quickly → initialization fails

**Why it's intermittent:**
- REST API may be in a low-power state
- TV just woke from sleep/screen-off
- Network interface settling after mode change
- Timing/race conditions

**Why subsequent attempts work:**
- The first connection "warms up" the REST API
- TV's network interface becomes fully active
- Caches/buffers are populated

## Solution: Automatic Retry

Added Wake-on-LAN support and retry logic to `tv_on()` plus retries for `tv_off()`:

```python
_POWER_COMMAND_RETRIES = 4  # Try up to 4 times
_POWER_RETRY_DELAY = 2      # Wait 2 seconds between retries

_send_wake_on_lan(mac_address)
time.sleep(_WOL_WAKE_DELAY)

for attempt in range(_POWER_COMMAND_RETRIES):
    if attempt > 0:
        time.sleep(_POWER_RETRY_DELAY)
    try:
        remote = _build_client(ip, token_path)
        remote.open()
        remote.send_key("KEY_POWER")  # or hold_key for off
        remote.close()
        return  # Success!
    except Exception as err:
        # Log and try again
        last_error = err
```

## Benefits

- **Transparent to user**: Retry happens automatically
- **Fast when working**: First attempt usually succeeds (no delay)
- **Reliable when flaky**: Second attempt catches timing issues
- **Logged for debugging**: Can see retry attempts in debug logs

## Alternative Considered: Longer Timeout

We could increase `DEFAULT_TIMEOUT` in `const.py`, but:
- ❌ Slows down all operations (even successful ones)
- ❌ Doesn't solve race conditions
- ❌ Makes failures take longer to report
- ✅ Retry is better: fast when working, resilient when needed

## Monitoring

With debug logging enabled:
```
DEBUG:tv_on attempt 1 failed: TV unreachable
DEBUG:Retrying tv_on attempt 2/2
DEBUG:tv_on succeeded on attempt 2
```

## WOL Wake Reliability

**Since 0.7.2 `tv_on()` checks the screen and keeps trying** (`docs/POWER_COMMANDS.md`, "Power On"): it reads
the TV's REST power state, presses the power key when the TV is awake in standby (where it ignores Wake-on-LAN),
sends magic packets when nothing answers, and returns only when the screen reads on, or raises
`FrameArtWakeError` after 90 s. The motion handler no longer verifies separately.

History. Until 0.7.2 `tv_on()` sent two WOL magic packets 12 seconds apart and always returned `True`. In March
2026 wakes failed because the `samsungtv_smart` HA integration pinged the TV on port 9197 every second and
opened WebSocket connections, which kept it out of sleep; removing that integration for the affected TV fixed
it. In September 2026 the motion handler gained a check after the wake (`Wake sent, no answer from TV`) with no
retry. In November 2026 a walk-in found the TV in one of the minutes it spends awake in standby by itself: both
packets were ignored and the screen stayed dark until the next walk-in, which is what 0.7.2 fixes at the cause.
Still open: a sleeping TV that took four and seven minutes to light (same page, "Open").

**If wakes become unreliable again**, read the wake's own log line first (what it sent, what the TV answered),
then check whether another integration (samsungtv_smart, samsungtv, dlna_dmr) holds connections to the same TV.

## Related: Art Operations Don't Have This Issue

Functions like `set_art_on_tv_deleteothers()`, `set_tv_brightness()`, and `is_tv_on()` use the art websocket directly (via `_FrameTVSession`) and don't hit the REST API during initialization, so they're not affected by this timing issue.

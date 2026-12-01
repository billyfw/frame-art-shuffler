"""Helper utilities for interacting with Samsung Frame TVs.

This module provides art-focused functions for Frame TV control:
- set_art_on_tv_deleteothers: Upload and display artwork, manage gallery
- set_tv_brightness: Adjust art mode brightness (1-10, or 50 for max)
- is_art_mode_enabled: Check if TV is in art mode (screen may be on/off)
- is_screen_on: Check if screen is actually displaying content
- tv_on/tv_off: Screen power control, by the TV's power control method
- set_art_mode: Switch TV to art mode (from TV mode or other state)

Power commands follow each TV's ``power_control`` setting (docs/POWER_CONTROL.md):
``remote_keys`` uses the same KEY_POWER hold as the Samsung Smart TV integration to turn the
screen off while maintaining art mode, and Wake-on-LAN to wake it; ``ip_control`` uses Samsung
IP Control (ip_control.py) for a real standby and power-on.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import random
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, cast

# VENDORING NOTE:
# We import a local vendored copy of samsungtvws (v3.0.3) to avoid conflicts
# with Home Assistant's built-in outdated version.
# If functionality breaks due to TV firmware updates, check the upstream repo:
# https://github.com/xchwarze/samsung-tv-ws-api
try:
    from . import samsungtvws
    from .samsungtvws.remote import SamsungTVWS
    from .samsungtvws.helper import get_ssl_context
except ImportError:
    import samsungtvws
    from samsungtvws.remote import SamsungTVWS
    from samsungtvws.helper import get_ssl_context

from .const import DEFAULT_PORT, DEFAULT_TIMEOUT, POWER_CONTROL_IP_CONTROL, POWER_CONTROL_REMOTE_KEYS
from .ip_control import (
    PAIR_TIMEOUT as IP_CONTROL_PAIR_TIMEOUT,
    IPControlAuthError,
    IPControlClient,
    IPControlError,
    IPControlTransportError,
)

_LOGGER = logging.getLogger(__name__)

TOKEN_DIR = Path(__file__).resolve().parent / "tokens"

_ART_MODE_ON = "on"
_UPLOAD_RETRIES = 3
_UPLOAD_RETRY_DELAY = 2
_INITIAL_UPLOAD_SETTLE = 6

# Placeholder matte used during upload to enable matte support.
# The actual desired matte is applied via change_matte() after upload.
# This workaround avoids Samsung firmware bug causing Error 40000.
# See docs/MATTE_BEHAVIOR.md for details.
_MATTE_PLACEHOLDER = "flexible_warm"
_DISPLAY_RETRY_DELAYS = (0, 10, 15)
_POST_DISPLAY_VERIFY_DELAY = 8
_DELETE_SETTLE = 4
_BRIGHTNESS_VERIFY_DELAY = 1
_VALID_BRIGHTNESS = set(range(1, 11)) | {50}
_WARN_FILE_MB = 10
_LARGE_FILE_MB = 15
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
# The panel's own resolution. An upload larger than this wedged the 2026 Frame's art app (the second house Great
# Room, 2026-10-22 22:26 and 2026-10-23 07:45 HST: both 4032x2268 iPhone shots; every upload at or
# under 3840x2160 worked), and Samsung's own app resizes to the panel before sending. Nothing is lost:
# the panel cannot show more pixels than this.
_PANEL_MAX = (3840, 2160)
_RESIZED_JPEG_QUALITY = 92
_POWER_COMMAND_RETRIES = 4
_POWER_RETRY_DELAY = 2
_POWER_COMMAND_TIMEOUT = 8
_SCREEN_CHECK_TIMEOUT = 6
_WOL_BROADCAST_IP = "255.255.255.255"
_WOL_BROADCAST_PORT = 9
_WOL_WAKE_DELAY = 2

# The remote-keys wake (docs/POWER_COMMANDS.md, "Power On"). A dark Frame is asleep (nothing answers; a
# Wake-on-LAN magic packet lights it) or awake in standby (its REST power state reads "standby"; it ignores
# magic packets and a power-key press lights it). tv_on reads which, acts on it, and keeps reading until
# the screen is on.
_WAKE_BUDGET_SECONDS = 90  # how long one tv_on works on a TV that stays dark before it raises
_WAKE_STATE_TIMEOUT = 1.5  # one power-state read: an awake TV answers in about 0.05 s, a sleeping one never
_WAKE_POLL_INTERVAL = 1  # between reads while waiting for the screen
_WOL_REPEAT_SECONDS = 5  # a TV that still does not answer gets the magic packets again
# After a magic packet, "standby" can be a sleeping TV on its way up (seen once for up to 7 s; every measured
# wake read "on" within 10 s). A power key that lands on a screen already lit switches it from Art Mode to
# TV mode, so no key press this soon after a packet, whichever call sent it.
_WOL_SETTLE_SECONDS = 15
_KEY_REPEAT_SECONDS = 10  # a TV still in standby this long after a key press gets one more
_WAKE_MAX_KEY_PRESSES = 3
# How a failed connection says that nothing on the LAN answers for the TV's address (its MAC lookup failed):
# errno EHOSTUNREACH reads "No route to host" in glibc and "Host is unreachable" in musl, the C library of
# Home Assistant's own container, where 0.7.2 took such a TV for a sleeping one.
_OFF_NETWORK_ERRORS = (
    "no route to host", "host is unreachable", "network is unreachable", "network unreachable", "host is down",
)
_OFF_NETWORK_HINT = (
    "nothing on the network answers for its address, so the TV is off the network: "
    "its remote or its own power button brings it back"
)
# IP Control power (docs/POWER_CONTROL.md, the 2026 bench). The REST power state followed each
# change within 3 s; right after a real off the TV once refused every port for 25 s to 2 min, so the
# power-on keeps trying for a while; the art channel answered within about 15 s of a power-on.
_IP_OFF_CONFIRM_SECONDS = 10
_IP_ON_REACH_SECONDS = 90
_IP_ON_RETRY_DELAY = 3
_IP_ON_SCREEN_SECONDS = 15
_IP_ON_ART_CHANNEL_SECONDS = 20
_IP_POLL_INTERVAL = 1
_IP_SCREEN_POLL_TIMEOUT = 3
# One art-channel session per TV at a time (_FrameTVSession takes the TV's lock). Of two sessions opened
# in the same second on the 2026 Frame, one still in its handshake receives the TV's
# ms.channel.clientConnect notice about the other where samsungtvws waits for ms.channel.ready, and
# fails. The 10-minute brightness timer and the 15-minute shuffle timer start together and met every
# 30 minutes (the second house Great Room, 2026-10-28 and 29: four failed shuffles, brightness sets or
# art-mode checks in 16 hours). A session still waiting after this long fails like an unreachable TV,
# and its caller's retry takes over.
_SESSION_WAIT_SECONDS = 180
_session_locks: dict[str, threading.RLock] = {}
_session_locks_guard = threading.Lock()

# Use a dedicated directory for integration data to keep /config clean
# This matches the structure we want for tokens as well
DATA_DIR = Path("/config/frame_art_shuffler")
PROGRESS_LOG_FILE = DATA_DIR / "upload.log"


def _log_progress(msg: str) -> None:
    """Log message to the shared progress file."""
    _LOGGER.info(msg)
    try:
        # Ensure directory exists
        if not PROGRESS_LOG_FILE.parent.exists():
            # Only try to create if we are in a writable environment like /config
            if str(PROGRESS_LOG_FILE).startswith("/config"):
                PROGRESS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

        # Only write if parent dir exists
        if PROGRESS_LOG_FILE.parent.exists():
            timestamp = datetime.now().strftime("%H:%M:%S")
            with open(PROGRESS_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] {msg}\n")
    except Exception:
        pass


def _clear_progress() -> None:
    """Clear the progress log file."""
    try:
        if PROGRESS_LOG_FILE.parent.exists():
            with open(PROGRESS_LOG_FILE, "w", encoding="utf-8") as f:
                f.write("")
    except Exception:
        pass


class FrameArtError(Exception):
    """Base error raised by the Frame TV helper."""


class FrameArtConnectionError(FrameArtError):
    """Raised when the TV can't be reached."""


class FrameArtWakeError(FrameArtConnectionError):
    """Raised when a remote-keys wake ends with the screen still dark."""


class FrameArtUploadError(FrameArtError):
    """Raised when an upload or art operation fails."""


def set_token_directory(path: Path) -> None:
    """Override the token storage directory used by SamsungTVWS."""

    global TOKEN_DIR  # noqa: PLW0603 - module-level configuration mutation is intentional
    TOKEN_DIR = path
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    _LOGGER.info("Token directory set to: %s", TOKEN_DIR)


def _session_lock(ip: str) -> threading.RLock:
    """The lock an art-channel session to this TV holds while it is open (see _SESSION_WAIT_SECONDS)."""
    with _session_locks_guard:
        return _session_locks.setdefault(ip, threading.RLock())


_power_locks: dict[str, threading.Lock] = {}
_power_locks_guard = threading.Lock()
_last_magic_packet: dict[str, float] = {}  # per TV, time.monotonic() of the last magic packet sent to it


def _power_lock(ip: str) -> threading.Lock:
    """One remote-keys power sequence per TV at a time (a wake or an off).

    A wake may press the power key and an off holds it; two sequences doing that in the same seconds
    undo each other, and a second wake arriving while the first is still at work finds the screen on
    and has nothing to do.
    """
    with _power_locks_guard:
        return _power_locks.setdefault(ip, threading.Lock())


class _FrameTVSession:
    """Context manager that mirrors the helper scripts connection flow.

    Entering it waits for any other session to the same TV to close first (_SESSION_WAIT_SECONDS).
    """

    def __init__(self, ip: str, timeout: Optional[float] = None) -> None:
        self.ip = ip
        self._lock: Optional[threading.RLock] = None
        self.token_path = _token_path(ip)
        _LOGGER.debug("Using token path: %s (exists: %s)", self.token_path, self.token_path.exists())
        self._remote = _build_client(ip, self.token_path, timeout=timeout)

        # Ensure we have a valid token by performing a handshake on the remote channel
        # if the token file is missing. The art channel does not support initial handshake.
        if not self.token_path.exists():
            _LOGGER.info("No token found for %s at %s, attempting handshake via remote control channel...", ip, self.token_path)
            try:
                self._remote.open()
                self._remote.close()
                _LOGGER.info("Handshake successful, token saved to %s.", self.token_path)
            except Exception as err:
                _LOGGER.warning("Handshake attempt failed: %s", err)
                # We continue anyway, as art() might handle it or we want to bubble the error later

        self._art = cast(Any, self._remote.art())

    @property
    def art(self) -> Any:
        return self._art

    def close(self) -> None:
        for conn in (self._art, self._remote):
            try:
                conn.close()
            except Exception:  # pragma: no cover - best effort cleanup
                pass

    def __enter__(self) -> "_FrameTVSession":
        lock = _session_lock(self.ip)
        if not lock.acquire(timeout=_SESSION_WAIT_SECONDS):
            self.close()
            raise FrameArtConnectionError(
                f"TV {self.ip} is busy: another session to it is still open after {_SESSION_WAIT_SECONDS} s"
            )
        self._lock = lock
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[override]
        try:
            self.close()
        finally:
            lock, self._lock = self._lock, None
            if lock is not None:
                lock.release()


def set_art_on_tv_deleteothers(
    ip: str,
    artpath: str,
    *,
    mac_address: Optional[str] = None,
    delete_others: bool = False,
    ensure_art_mode: bool = True,
    matte: Optional[str] = None,
    photo_filter: Optional[str] = None,
    wait_after_upload: float = _INITIAL_UPLOAD_SETTLE,
    brightness: Optional[int] = None,
    debug: bool = False,
) -> str:
    """Upload art to the Frame TV, mirror test script behaviour, and return content_id."""

    _clear_progress()
    _log_progress(f"Starting process for {ip}...")

    file_path = Path(artpath).expanduser().resolve()
    if not file_path.exists():
        raise FrameArtUploadError(f"Art file not found: {file_path}")

    payload = file_path.read_bytes()
    _log_file_details(file_path, payload)

    file_type = _detect_file_type(file_path)
    payload, file_type = _fit_to_panel(payload, file_type)
    file_size = len(payload)

    if file_size > _MAX_UPLOAD_BYTES:
        size_mb = file_size / (1024 * 1024)
        raise FrameArtUploadError(
            f"Art file {file_path.name} is {size_mb:.2f} MB; maximum supported size is 5.00 MB"
        )

    # Fail fast: Check if TV is reachable with a short timeout before starting the heavy upload process
    # This prevents the UI from hanging for minutes if the TV is off.
    try:
        _log_progress(f"Checking connectivity to {ip}...")
        with _FrameTVSession(ip, timeout=4) as session:
            # Perform a lightweight operation to verify connection.
            # We don't care about the actual return value (True/False); we just want to confirm
            # that the TV received the request and responded, proving it is network-reachable.
            session.art.get_artmode()
    except Exception as err:
        # If we have a MAC address, try to wake the TV
        if mac_address:
            _log_progress(f"TV appears off. Attempting to wake (Wake-on-LAN)...")
            try:
                # tv_on handles the double-WOL sequence and delays
                tv_on(ip, mac_address)
                _log_progress(f"Wake sequence complete. Retrying connection...")
                
                # Retry connection once
                with _FrameTVSession(ip, timeout=4) as session:
                    session.art.get_artmode()
                    
            except Exception as wake_err:
                # If wake or retry failed, fall through to error
                _log_progress(f"Wake attempt failed or TV still unreachable: {wake_err}")
                _log_progress(f"***** CONNECTION FAILED *****")
                raise FrameArtConnectionError(f"TV {ip} is unreachable after wake attempt: {wake_err}") from wake_err
        else:
            _log_progress(f"TV appears to be off or unreachable.")
            _log_progress(f"***** CONNECTION FAILED *****")
            raise FrameArtConnectionError(f"TV {ip} is unreachable (timeout): {err}") from err

    # Upload with retries - recreate session on each attempt since connection may be broken
    response = None
    last_error: Optional[Exception] = None
    content_id: Optional[str] = None
    
    for attempt in range(_UPLOAD_RETRIES):
        if attempt:
            _LOGGER.info("Retrying upload attempt %s/%s", attempt + 1, _UPLOAD_RETRIES)
            time.sleep(_UPLOAD_RETRY_DELAY)
        
        try:
            # Use 120s timeout for upload to handle large files/slow networks
            with _FrameTVSession(ip, timeout=120) as session:
                art = session.art

                if ensure_art_mode and attempt == 0:  # Only check on first attempt
                    _ensure_art_mode(art, debug=debug)

                if brightness is not None and attempt == 0:  # Only set on first attempt
                    _set_brightness(art, brightness, debug=debug)

                # Get current image count before upload
                images_before = None
                try:
                    _log_progress("Checking Art Mode connection and listing current images...")
                    images_before = art.available()
                    ids = [img.get('content_id') for img in images_before] if images_before else []
                    count = len(images_before) if images_before else 0

                    # TV firmware often reports the active image twice (once as active, once as available).
                    # If we see exactly 2 identical IDs, report it as 1 image to avoid user confusion.
                    if count == 2 and len(ids) == 2 and ids[0] == ids[1]:
                        count = 1

                    _log_progress(f"Art Mode connection OK. Images on TV: {count} {ids}")
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.warning("Could not list images (Art Mode connection issue?): %s", err)
                    # If we can't list images, upload will likely fail too, but we'll try anyway
                    # as per original logic, but logged as warning now.

                # Upload with this fresh connection
                kwargs = {"file_type": file_type}
                if matte is not None:
                    kwargs["matte"] = matte
                    _log_progress(f"Uploading with matte: {matte}")
                
                try:
                    _log_progress(f"Uploading image to {ip} (attempt {attempt + 1}/{_UPLOAD_RETRIES})...")
                    
                    # Use our custom chunked upload instead of the library's default upload
                    # to avoid hangs on large files/slow networks
                    
                    # Matte workaround: Samsung firmware has a bug where uploading with a matte
                    # causes Error 40000 when selecting the image. Workaround is to upload with
                    # a placeholder matte, then use change_matte() to apply the desired matte.
                    # See docs/MATTE_BEHAVIOR.md for details.
                    desired_matte = kwargs.get("matte")
                    if desired_matte and desired_matte != "none":
                        # Upload with placeholder, then change_matte after
                        content_id = _upload_chunked(
                            art, 
                            payload, 
                            file_type=file_type, 
                            matte=_MATTE_PLACEHOLDER,
                            portrait_matte=_MATTE_PLACEHOLDER
                        )
                        _log_progress(f"Applying matte: {desired_matte}")
                        art.change_matte(content_id, desired_matte)
                    else:
                        # No matte requested - upload normally
                        content_id = _upload_chunked(
                            art, 
                            payload, 
                            file_type=file_type, 
                            matte="none",
                            portrait_matte="none"
                        )
                    
                    _log_progress(f"Upload successful, content_id={content_id}")
                    if debug:
                        _LOGGER.debug("Upload returned content_id=%s", content_id)
                    
                    break  # Success, exit retry loop
                    
                except Exception as upload_err:  # pylint: disable=broad-except
                    error_msg = str(upload_err)
                    _LOGGER.warning("Upload attempt %s failed with error: %s", attempt + 1, error_msg)
                    
                    # Check if this is a timeout
                    is_timeout = "timeout" in error_msg.lower() or "timed out" in error_msg.lower()
                    
                    if is_timeout:
                        _LOGGER.info("Upload attempt %s timed out - checking if image appeared on TV...", attempt + 1)
                        
                        # Try to check if the upload actually succeeded despite timeout
                        timeout_recovered = False
                        try:
                            time.sleep(6)  # Give TV more time to finish processing
                            images_after = art.available()
                            
                            if images_after and images_before is not None:
                                # Check if a new image appeared by comparing counts
                                count_before = len(images_before)
                                count_after = len(images_after)
                                
                                if count_after > count_before:
                                    # New image(s) appeared! Find the new one by comparing lists
                                    before_ids = {img.get('content_id') for img in images_before}
                                    new_images = [img for img in images_after if img.get('content_id') not in before_ids]
                                    
                                    if new_images:
                                        # Found new image(s), take the first one
                                        content_id = new_images[0].get('content_id')
                                        _LOGGER.info("Upload timed out but new image appeared on TV (content_id=%s)", content_id)
                                        timeout_recovered = True
                                        break  # Success, exit retry loop
                                    
                                    # Fallback: if count increased but can't identify which, use newest
                                    _LOGGER.warning("Count increased but couldn't identify new image, using newest")
                                    content_id = images_after[-1].get('content_id')
                                    if content_id:
                                        timeout_recovered = True
                                        break
                                else:
                                    _LOGGER.warning("Upload timed out and no new image appeared - upload actually failed")
                            
                            # If we don't have before count, try to find by comparing with after
                            elif images_after:
                                _LOGGER.info("Upload timed out, no before count available, using newest image...")
                                content_id = images_after[-1].get('content_id')
                                _LOGGER.warning("Upload timed out, using newest image as best guess (content_id=%s)", content_id)
                                if content_id:
                                    timeout_recovered = True
                                    break
                            else:
                                _LOGGER.warning("Upload timed out and TV has no images")
                            
                        except Exception as check_err:  # pylint: disable=broad-except
                            _LOGGER.warning("Could not check TV gallery after timeout: %s", check_err)
                        
                        # If timeout recovery failed, this was a real failure - will retry
                        if not timeout_recovered:
                            last_error = upload_err
                            if attempt < _UPLOAD_RETRIES - 1:
                                _LOGGER.info("Upload actually failed (not just timeout), will retry...")
                            else:
                                _LOGGER.error("Upload failed after %s attempts", _UPLOAD_RETRIES)
                                raise
                    else:
                        # Not a timeout - some other error, will retry
                        last_error = upload_err
                        if attempt < _UPLOAD_RETRIES - 1:
                            _LOGGER.warning("Upload attempt %s failed: %s", attempt + 1, upload_err)
                        else:
                            # Last attempt, will raise below
                            raise
                        
        except Exception as err:  # pylint: disable=broad-except
            last_error = err
            if attempt == _UPLOAD_RETRIES - 1:
                # Last attempt failed
                break
    
    # Check if we got a content_id (either from successful upload or timeout recovery)
    if not content_id:
        raise FrameArtUploadError(f"Upload failed after {_UPLOAD_RETRIES} attempts: {last_error}")
    
    # We have a content_id, continue with display
    try:
        with _FrameTVSession(ip) as session:
            art = session.art
            
            _wait_with_countdown(wait_after_upload, "Waiting for TV to process upload")

            displayed = _display_uploaded_art(
                art,
                content_id,
                wait_after_upload=wait_after_upload,
                debug=debug,
            )

            if displayed is True:
                _log_progress(f"Art {content_id} successfully displayed on {ip}")
            elif displayed is None:
                _log_progress(
                    f"Art {content_id} selected on {ip}; this TV's current-artwork readback does not "
                    "confirm displays, so the selection is trusted"
                )
            else:
                _LOGGER.warning("Uploaded art %s but could not verify display; check TV manually", content_id)

            # Apply photo filter if specified
            if photo_filter is not None and photo_filter.lower() not in ("none", ""):
                try:
                    _log_progress(f"Applying photo filter '{photo_filter}' to {ip}")
                    if debug:
                        _LOGGER.debug("Applying photo filter '%s' to content_id=%s", photo_filter, content_id)
                    art.set_photo_filter(content_id, photo_filter)
                    _log_progress(f"Photo filter '{photo_filter}' applied successfully")
                    if debug:
                        _LOGGER.debug("Successfully applied photo filter '%s'", photo_filter)
                except Exception as filter_err:  # pylint: disable=broad-except
                    _LOGGER.warning("Failed to apply photo filter '%s': %s", photo_filter, filter_err)

            if delete_others:
                _log_progress("Cleaning up old images from TV memory...")
                _delete_other_images(art, content_id, debug=debug)

            _log_progress(f"Upload complete for {ip} (content_id={content_id})")
            
            return content_id
    except Exception as err:  # pylint: disable=broad-except
        # Upload worked but post-processing failed
        _LOGGER.error("Upload succeeded (content_id=%s) but post-processing failed: %s", content_id, err)
        raise FrameArtUploadError(f"Upload succeeded but failed to display/cleanup: {err}") from err


def set_tv_brightness(ip: str, brightness: int) -> None:
    """Set the art-mode brightness following the reference script behaviour."""

    if brightness not in _VALID_BRIGHTNESS:
        raise ValueError("Brightness must be 1-10 for normal or 50 for max")

    with _FrameTVSession(ip) as session:
        art = session.art
        
        # Set brightness directly without pre-checking current value
        # (TV can be slow/unresponsive to brightness queries)
        _set_brightness_value(art, brightness)
        time.sleep(_BRIGHTNESS_VERIFY_DELAY)

        # Try to verify, but don't fail if verification times out
        try:
            confirmed = _get_brightness_value(art)
            if confirmed != brightness:
                _LOGGER.warning(
                    "TV reported brightness %s after setting %s (may be stale)",
                    confirmed, brightness
                )
            else:
                _LOGGER.info("Brightness set to %s on %s", confirmed, ip)
        except Exception as err:  # pylint: disable=broad-except
            # Verification failed but set command was sent
            _LOGGER.info("Brightness command sent to %s (verification timed out)", ip)


def get_tv_brightness(ip: str) -> Optional[int]:
    """Query the TV's current brightness value.
    
    Returns the brightness (1-10) or None if the query fails.
    This opens a new connection to the TV to get the current value.
    """
    try:
        with _FrameTVSession(ip) as session:
            return _get_brightness_value(session.art)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Failed to get brightness from %s: %s", ip, err)
        return None


def is_art_mode_enabled(ip: str) -> Optional[bool]:
    """Return True when the TV reports art mode is active, False if not, None if unknown.
    
    Returns None if the Art WebSocket connection times out or fails, indicating
    the state could not be determined. This allows callers to distinguish between
    "art mode is definitely off" (False) and "we couldn't check" (None).
    """

    with _FrameTVSession(ip) as session:
        try:
            status = session.art.get_artmode()
            _LOGGER.debug("Art mode status for %s: %s", ip, status)
            return status == _ART_MODE_ON
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Art mode check failed for %s: %s", ip, err)
            return None  # Unknown state - couldn't connect to check


def is_screen_on(ip: str, timeout: Optional[float] = None) -> bool:
    """Return True when the TV screen is actually on and displaying content.

    This checks the TV's power state via REST API, not WebSocket.
    REST API is faster and more reliable for status checks since it doesn't
    require opening a WebSocket connection.
    
    Note: May return False if the TV is in a deep sleep state where REST
    API is also unresponsive.
    """
    # Import here to avoid circular imports
    from .samsungtvws.rest import SamsungTVRest
    
    try:
        # Use REST API directly - no WebSocket connection needed
        # This is faster and more reliable than opening WebSocket first
        rest_api = SamsungTVRest(ip, DEFAULT_PORT, timeout or _SCREEN_CHECK_TIMEOUT)
        return rest_api.rest_power_state()
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Screen status check failed for %s: %s", ip, err)
        return False


def power_state(ip: str, timeout: Optional[float] = None) -> Optional[str]:
    """The TV's own word for its power state over REST, or None when it gives none.

    ``on`` is a lit screen. A dark Frame is either awake in standby, when it answers ``standby`` within a
    few hundredths of a second, or asleep, when nothing answers and this returns None (also the answer
    for a TV off the network, and for one whose REST reply carries no power state).
    """
    return _read_power_state(ip, timeout or _SCREEN_CHECK_TIMEOUT)[0]


def _read_power_state(ip: str, timeout: float) -> tuple[Optional[str], str]:
    """The TV's REST power state and, for the wake log, how the read went.

    Returns ``(state, note)``: note is the state itself, or how the TV failed to give one. ``silent``: the
    connection attempt went unanswered, which is a sleeping Frame (its Wi-Fi still answers for its address,
    the TV behind it does not). ``refused``: the TV's network is up and its API is not, a TV starting up or
    shutting down. ``unreachable``: nothing on the LAN answers for its address, a TV off the network (after
    a power loss, or one that lost its Wi-Fi while asleep). Such a TV reads ``silent`` as well whenever the
    read's own timeout comes before the system's answer, so one ``unreachable`` among them tells.
    ``stalled``: it took the connection and sent no reply. ``no power state``: it replied without one.
    """
    # Import here to avoid circular imports
    from .samsungtvws.rest import SamsungTVRest

    try:
        info = SamsungTVRest(ip, DEFAULT_PORT, timeout).rest_device_info()
    except Exception as err:  # pylint: disable=broad-except
        # The vendored client words every connection failure the same way; its cause says which it was.
        cause = str(err.__cause__ or err).lower()
        if "refused" in cause:
            return None, "refused"
        if any(words in cause for words in _OFF_NETWORK_ERRORS):
            return None, "unreachable"
        if "read timed out" in cause:
            return None, "stalled"
        return None, "silent"
    state = info.get("device", {}).get("PowerState") if isinstance(info, dict) else None
    if isinstance(state, str) and state:
        return state, state
    return None, "no power state"


# Backwards compatibility alias
def is_tv_on(ip: str) -> bool:
    """Deprecated: Use is_art_mode_enabled() instead.
    
    This function checks if art mode is enabled, not if the screen is on.
    For screen state, use is_screen_on().
    
    Note: Returns False if art mode status cannot be determined (connection failed).
    For explicit handling of unknown state, use is_art_mode_enabled() which returns
    Optional[bool].
    """
    result = is_art_mode_enabled(ip)
    return result is True  # Convert None to False for backwards compatibility


def tv_on(ip: str, mac_address: Optional[str], power_control: str = POWER_CONTROL_REMOTE_KEYS) -> bool:
    """Turn the TV's screen on by its power control method; True once the screen reads on.

    ``ip_control``: Samsung IP Control power-on (no MAC needed), see _tv_on_ip_control.
    ``remote_keys``: by the state the dark TV is in, see _tv_on_remote_keys.

    Both raise FrameArtConnectionError when the screen is still dark at the end of their waiting time
    (remote keys: FrameArtWakeError, after _WAKE_BUDGET_SECONDS). The TV comes back in the mode it was
    switched off in; call set_art_mode() afterwards to make sure of Art Mode.
    """
    if power_control == POWER_CONTROL_IP_CONTROL:
        return _tv_on_ip_control(ip)
    return _tv_on_remote_keys(ip, mac_address)


def _tv_on_remote_keys(ip: str, mac_address: Optional[str]) -> bool:
    """Light a dark Frame by the state it is in, and stay with it until the screen reads on.

    A dark Frame is in one of two states, and each takes a different command (docs/POWER_COMMANDS.md has
    the measurements):

    - Asleep: nothing answers on its address. Its Wi-Fi keeps listening and a Wake-on-LAN magic packet
      lights it, in Art Mode, 2 to 10 s later. One packet does it; they are repeated every
      _WOL_REPEAT_SECONDS while nothing answers.
    - Awake in standby: its REST power state reads ``standby``. The TV is in this state for some 15 to
      80 s after every screen-off and for about 50 s at a time when it wakes by itself in standby (a few
      times an hour at most, at no fixed time). It ignores magic packets here, and a power-key press
      over the remote channel lights it in a second or two, in Art Mode.

    The power key is a toggle on a lit screen (Art Mode to TV mode), so it is pressed only on a read of
    ``standby`` taken just before, and not within _WOL_SETTLE_SECONDS of a magic packet: a sleeping TV on
    its way up can read ``standby`` for a few seconds first.

    Raises FrameArtWakeError when the screen is still dark after _WAKE_BUDGET_SECONDS, saying what the TV
    answered meanwhile. A TV that never answers is asleep and deaf to the packets, or off the network (a
    Frame after a power loss, or one that lost its Wi-Fi while asleep, for instance when its access point
    restarted; only its remote or its own button brings it back). The message says which when a read
    showed it (``unreachable``).
    """
    with _power_lock(ip):
        started = time.monotonic()
        deadline = started + _WAKE_BUDGET_SECONDS
        answers: dict[str, int] = {}  # what each read found, for the log
        packet_rounds = key_presses = 0
        last_key_press: Optional[float] = None
        while True:
            state, note = _read_power_state(ip, _WAKE_STATE_TIMEOUT)
            now = time.monotonic()
            if state == "on":
                break
            answers[note] = answers.get(note, 0) + 1
            if now >= deadline:
                raise FrameArtWakeError(
                    f"TV {ip} did not turn its screen on within {_WAKE_BUDGET_SECONDS} s "
                    f"({_wake_account(answers, packet_rounds, key_presses)})"
                    + (f"; {_OFF_NETWORK_HINT}" if "unreachable" in answers else "")
                )
            last_packet = _last_magic_packet.get(ip)
            if state == "standby":
                settled = last_packet is None or now - last_packet >= _WOL_SETTLE_SECONDS
                due = last_key_press is None or now - last_key_press >= _KEY_REPEAT_SECONDS
                if settled and due and key_presses < _WAKE_MAX_KEY_PRESSES:
                    _LOGGER.info("TV %s is awake in standby: pressing its power key", ip)
                    _press_power_key(ip)
                    key_presses += 1
                    last_key_press = time.monotonic()
            elif last_packet is None or now - last_packet >= _WOL_REPEAT_SECONDS:
                # No answer (asleep, or off the network), or an answer that names no state (then the old
                # behaviour, packets only: a key press needs to know the screen is dark).
                _send_magic_packets(ip, mac_address)
                _last_magic_packet[ip] = time.monotonic()
                packet_rounds += 1
                if packet_rounds == 1:
                    _LOGGER.info("TV %s does not answer: Wake-on-LAN magic packets sent to %s", ip, mac_address)
            time.sleep(_WAKE_POLL_INTERVAL)
        took = time.monotonic() - started

    if not packet_rounds and not key_presses:
        _LOGGER.info("TV %s screen is already on", ip)
    else:
        _LOGGER.info(
            "TV %s screen on after %.1f s (%s)", ip, took, _wake_account(answers, packet_rounds, key_presses)
        )
    return True


def _wake_account(answers: dict[str, int], packet_rounds: int, key_presses: int) -> str:
    """What a wake did and what the TV answered while dark, for one log line."""
    did = []
    if packet_rounds:
        did.append(f"{packet_rounds} round{'s' if packet_rounds != 1 else ''} of magic packets")
    if key_presses:
        did.append(f"{key_presses} power-key press{'es' if key_presses != 1 else ''}")
    found = ", ".join(f"{note} x{count}" for note, count in answers.items())
    return f"{' and '.join(did) or 'nothing sent'}; reads while dark: {found or 'none'}"


def _press_power_key(ip: str) -> bool:
    """One power-key press over the remote channel, for a TV that is awake in standby.

    A press that cannot be delivered is logged and the wake goes on (the next read decides what is tried).
    """
    try:
        remote = _build_client(ip, _token_path(ip), timeout=_POWER_COMMAND_TIMEOUT)
        remote.open()
        try:
            remote.send_key("KEY_POWER")
        finally:
            remote.close()
        return True
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.info("Power-key press to TV %s was not delivered: %s", ip, _token_safe(err))
        return False


def _token_safe(err: BaseException) -> str:
    """An error's text with any pairing token taken out (the remote channel's URL carries it)."""
    redact = getattr(getattr(samsungtvws, "exceptions", None), "redact_tokens", None)
    return redact(str(err)) if redact else type(err).__name__


def set_art_mode(ip: str) -> None:
    """Switch TV to art mode by sending KEY_POWER.
    
    When the TV is powered on and showing content (TV channels, apps, etc.), sending
    KEY_POWER will switch it to art mode. This is the reliable programmatic method
    discovered from the Nick Waterton examples.
    
    If the TV is already in art mode, this is a no-op.
    If the TV is off, this will turn it on (behavior depends on TV settings).
    
    Note: KEY_POWER is a toggle, so we must verify current state before sending it.
    If we cannot determine the current state, we do not send the command to avoid
    accidentally toggling out of art mode.
    """
    
    # First check if already in art mode
    # KEY_POWER is a toggle, so we MUST know the current state
    with _FrameTVSession(ip) as session:
        try:
            status = session.art.get_artmode()
            _LOGGER.debug("Current art mode status for %s: %s", ip, status)
            
            if status == _ART_MODE_ON:
                _LOGGER.info("TV %s already in art mode", ip)
                return
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Could not verify art mode status for %s: %s. Not sending KEY_POWER to avoid toggling out of art mode.", ip, err)
            # Do NOT continue - KEY_POWER is a toggle so we need to know current state
            raise FrameArtUploadError(f"Cannot determine art mode status for {ip}, refusing to send KEY_POWER") from err
    
    # Send KEY_POWER to switch to art mode
    token_path = _token_path(ip)
    try:
        remote = _build_client(ip, token_path)
        remote.open()
        remote.send_key("KEY_POWER")
        remote.close()
        _LOGGER.info("Sent KEY_POWER to switch %s to art mode", ip)
        
        # Give TV time to switch
        time.sleep(3)
        
        # Verify it worked
        with _FrameTVSession(ip) as session:
            new_status = session.art.get_artmode()
            if new_status == _ART_MODE_ON:
                _LOGGER.info("TV %s successfully switched to art mode", ip)
            else:
                _LOGGER.warning("TV %s may not have switched to art mode (status: %s)", ip, new_status)
                
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Failed to switch {ip} to art mode: {err}") from err


def tv_off(ip: str, power_control: str = POWER_CONTROL_REMOTE_KEYS) -> None:
    """Power off Frame TV screen by its power control method.

    ``remote_keys``: hold KEY_POWER for 3 seconds, the screen off while staying in art mode.
    ``ip_control``: Samsung IP Control power-off, a real standby (see _tv_off_ip_control).

    This operation is idempotent - if the TV screen is already off (or unreachable),
    the function returns successfully without attempting to send a power command.
    """
    if power_control == POWER_CONTROL_IP_CONTROL:
        _tv_off_ip_control(ip)
        return

    with _power_lock(ip):
        _tv_off_remote_keys(ip)


def _tv_off_remote_keys(ip: str) -> None:
    """Hold the power key for 3 s unless the screen is already off (tv_off holds the TV's power lock)."""
    # Check if screen is already off before attempting power command
    # is_screen_on() returns False if screen is off OR if TV is unreachable
    if not is_screen_on(ip, timeout=_SCREEN_CHECK_TIMEOUT):
        _LOGGER.info("TV %s screen is already off or unreachable, skipping power command", ip)
        return

    token_path = _token_path(ip)
    last_error: Optional[Exception] = None
    
    for attempt in range(_POWER_COMMAND_RETRIES):
        if attempt > 0:
            _LOGGER.debug("Retrying tv_off attempt %s/%s", attempt + 1, _POWER_COMMAND_RETRIES)
            time.sleep(_POWER_RETRY_DELAY)
        
        try:
            remote = _build_client(ip, token_path, timeout=_POWER_COMMAND_TIMEOUT)
            remote.open()
            # For Frame TVs, hold KEY_POWER for 3 seconds to turn screen off while staying in art mode
            # This mimics the Samsung Smart TV integration's Frame-specific behavior
            remote.hold_key("KEY_POWER", 3)
            remote.close()
            return
        except Exception as err:  # pylint: disable=broad-except
            last_error = err
            _LOGGER.debug("tv_off attempt %s failed: %s", attempt + 1, err)
    
    # All retries exhausted - but don't raise an exception
    # If we can't reach the TV to turn it off, it's effectively already off or will
    # turn itself off. Raising here would break automation scripts unnecessarily.
    _LOGGER.warning(
        "Could not send power-off command to TV %s after %s attempts (%s), "
        "treating as already off",
        ip, _POWER_COMMAND_RETRIES, last_error
    )


def _send_magic_packets(ip: str, mac_address: Optional[str]) -> None:
    """A Wake-on-LAN magic packet to a sleeping TV by two paths: the LAN broadcast and the TV's own address.

    Either one wakes a sleeping Frame (measured on a 2023 Frame on Wi-Fi). They fail differently. An access
    point sends a broadcast to a power-saving client once, unacknowledged. A sleeping Frame's Wi-Fi still
    answers for its address, so a packet to that address goes as ordinary unicast, acknowledged and
    retried; it needs this host to resolve the address, which the broadcast does not.
    """
    _send_wake_on_lan(mac_address or "")
    try:
        _send_wake_on_lan(mac_address or "", ip)
    except FrameArtConnectionError as err:
        _LOGGER.debug("Magic packet to the TV's own address not sent: %s", err)


def _send_wake_on_lan(mac_address: str, address: str = _WOL_BROADCAST_IP) -> None:
    """Send a Wake-on-LAN magic packet for the TV's MAC: to the LAN broadcast, or to ``address``."""

    cleaned = re.sub(r"[^0-9A-Fa-f]", "", mac_address)
    if len(cleaned) != 12:
        raise FrameArtConnectionError(f"Invalid MAC address for Wake-on-LAN: {mac_address}")

    payload = bytes.fromhex("FF" * 6 + cleaned * 16)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(payload, (address, _WOL_BROADCAST_PORT))
    except OSError as err:
        raise FrameArtConnectionError(f"Failed to send Wake-on-LAN packet to {mac_address}: {err}") from err


# --- IP Control power (power_control "ip_control"; docs/POWER_CONTROL.md) ---------------------------


def pair_ip_control(ip: str, timeout: float = IP_CONTROL_PAIR_TIMEOUT) -> None:
    """Pair with the TV's IP Control and keep its token beside the WebSocket token.

    Blocks until someone accepts the prompt on the TV (which has to be out of Art Mode) or the timeout
    passes. Raises an IPControlError subclass; IPControlTransportError on a timeout or no answer.
    """
    token = IPControlClient(ip).pair(timeout=timeout)
    save_ip_control_token(ip, token)
    _LOGGER.info("IP Control paired for %s", ip)


def check_ip_control(ip: str) -> str:
    """Read the TV's power state with its stored IP Control token: ``powerOn`` or ``powerOff``.

    Raises IPControlAuthError when no token is stored or the TV rejects it, IPControlTransportError
    when IP Control does not answer, IPControlUnavailableError when the TV refuses the read just now.
    """
    token = read_ip_control_token(ip)
    if not token:
        raise IPControlAuthError("IP Control is not paired")
    return IPControlClient(ip, token).power_state()


def _ip_control_client(ip: str) -> IPControlClient:
    token = read_ip_control_token(ip)
    if not token:
        raise FrameArtConnectionError(
            f"TV {ip} uses IP Control power but is not paired for it: pair it in the integration's "
            "Configure > Edit a TV (power control: Samsung IP Control)"
        )
    return IPControlClient(ip, token)


def _ip_control_failure(ip: str, action: str, err: IPControlError) -> FrameArtConnectionError:
    if isinstance(err, IPControlAuthError):
        return FrameArtConnectionError(
            f"TV {ip} rejected its IP Control key ({action}): pair it again in Configure > Edit a TV"
        )
    if isinstance(err, IPControlTransportError):
        return FrameArtConnectionError(
            f"IP Control on TV {ip} did not answer ({action}): is the TV on the network, with IP Remote "
            "on in its Expert Settings?"
        )
    return FrameArtConnectionError(f"IP Control {action} failed on TV {ip}: {err}")


def _wait_until(check: Any, seconds: float, interval: float = _IP_POLL_INTERVAL) -> bool:
    """Poll ``check`` until it returns True or ``seconds`` pass."""
    deadline = time.monotonic() + seconds
    while True:
        if check():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _tv_off_ip_control(ip: str) -> None:
    """A real standby over IP Control, from Art Mode or TV mode.

    Idempotent like the remote-keys path: a TV whose REST power state is already off (or that does not
    answer) is left alone. A failure to send raises FrameArtConnectionError with what to check.
    """
    if not is_screen_on(ip, timeout=_SCREEN_CHECK_TIMEOUT):
        _LOGGER.info("TV %s screen is already off or unreachable, skipping power command", ip)
        return

    client = _ip_control_client(ip)
    try:
        client.power_off()
    except IPControlError as err:
        raise _ip_control_failure(ip, "power off", err) from err

    if _wait_until(lambda: not is_screen_on(ip, timeout=_IP_SCREEN_POLL_TIMEOUT), _IP_OFF_CONFIRM_SECONDS):
        _LOGGER.info("TV %s is in standby (IP Control power off)", ip)
    else:
        _LOGGER.warning(
            "TV %s accepted the IP Control power off but still reports its screen on after %s s",
            ip, _IP_OFF_CONFIRM_SECONDS,
        )


def _tv_on_ip_control(ip: str) -> bool:
    """Power on over IP Control, then wait until the TV can take an Art Mode command.

    The TV comes back in the mode it was switched off in (Art Mode or TV mode), so callers follow this
    with set_art_mode() as they do after Wake-on-LAN. Right after a real off the TV can refuse every
    port for a while, so the power-on is retried for up to _IP_ON_REACH_SECONDS.
    """
    if is_screen_on(ip, timeout=_SCREEN_CHECK_TIMEOUT):
        _LOGGER.info("TV %s screen is already on, skipping power command", ip)
        return True

    client = _ip_control_client(ip)
    deadline = time.monotonic() + _IP_ON_REACH_SECONDS
    while True:
        try:
            client.power_on()
            break
        except IPControlAuthError as err:
            raise _ip_control_failure(ip, "power on", err) from err
        except IPControlError as err:  # no answer yet, or refused in a transitional state
            if time.monotonic() >= deadline:
                raise _ip_control_failure(ip, "power on", err) from err
            _LOGGER.debug("IP Control on %s not ready (%s), retrying", ip, err)
            time.sleep(_IP_ON_RETRY_DELAY)
    _LOGGER.info("IP Control power on sent to TV %s", ip)

    if not _wait_until(lambda: is_screen_on(ip, timeout=_IP_SCREEN_POLL_TIMEOUT), _IP_ON_SCREEN_SECONDS):
        raise FrameArtConnectionError(
            f"TV {ip} accepted the IP Control power on but its screen did not come on within "
            f"{_IP_ON_SCREEN_SECONDS} s"
        )
    if not _wait_until(lambda: is_art_mode_enabled(ip) is not None, _IP_ON_ART_CHANNEL_SECONDS):
        _LOGGER.warning(
            "TV %s is on but its art channel did not answer within %s s", ip, _IP_ON_ART_CHANNEL_SECONDS
        )
    return True


_READBACK_STALE_NOTE = (
    "The TV reports %s as current before and after selecting %s; its current-artwork readback does not "
    "move (seen on the 2026 Frame), so the selection is trusted and not retried"
)


def _current_art_id(art) -> Optional[str]:
    """The content id the TV reports as showing, or None when it does not answer."""
    try:
        current = art.get_current() or {}
        return current.get("content_id") or None
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Could not read current art: %s", err)
        return None


_SELECT_REPLY_EVENTS = ("select_image", "image_selected")


def _select_reply_confirms(reply: Any, content_id: str) -> bool:
    """True when the TV's reply to select_image says it is now showing that image.

    The 2026 Frame answers select_image with its own event name and the content id plus is_shown
    ("select_image", "MY_F0011", "Yes", read on the second house Great Room 2026-10-23); the image_selected
    broadcast carries the same fields. Firmware that answers with nothing useful leaves the decision to
    the readback.
    """
    if not isinstance(reply, dict):
        return False
    if reply.get("event") not in _SELECT_REPLY_EVENTS or reply.get("content_id") != content_id:
        return False
    shown = reply.get("is_shown")
    return shown is None or str(shown).strip().lower() in ("yes", "true", "1")


def _display_uploaded_art(art, content_id: str, *, wait_after_upload: float, debug: bool) -> Optional[bool]:
    """Select the uploaded image for display.

    Returns True when the TV confirmed the selection (its reply or its current-artwork readback names
    the image), None when the TV took the selection but its readback never moves, and False when the TV
    would not take the selection at all. Only the uploaded image is ever selected: on a failure nothing
    else goes on the screen, because a picture the user did not choose is worse than the old one staying
    up. Until 2026-10-23 a failed verification fell back to the gallery's last entry, which on the second house
    Great Room's 2026 Frame (whose readback never moves) swapped every shuffle back to the previous
    picture 30 s after the right one went up, and the cleanup then deleted the picture on screen.
    """
    before = _current_art_id(art)
    unchanged_reads = 0
    for attempt, delay in enumerate(_DISPLAY_RETRY_DELAYS):
        if attempt and delay:
            _LOGGER.debug("Waiting %ss before retrying display", delay)
            time.sleep(delay)
        try:
            reply = art.select_image(content_id, show=True)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("select_image failed on attempt %s: %s", attempt + 1, err)
            continue

        if _select_reply_confirms(reply, content_id):
            if debug:
                _LOGGER.debug("TV confirmed %s in its select_image reply", content_id)
            return True

        _wait_with_countdown(_POST_DISPLAY_VERIFY_DELAY, "Image selected. Verifying display")
        after = _current_art_id(art)
        if debug:
            _LOGGER.debug("Current art: %s (expected %s)", after, content_id)
        if after == content_id:
            return True
        if after is not None and after == before:
            unchanged_reads += 1
            if unchanged_reads >= 2:
                _LOGGER.info(_READBACK_STALE_NOTE, after, content_id)
                return None

    return False


def _delete_other_images(art, keep_content_id: str, *, debug: bool) -> None:
    try:
        available = art.available() or []
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Could not enumerate TV gallery: {err}") from err

    # Never delete the image the TV says it is showing. When the readback is stale that keeps one extra
    # piece in the gallery; deleting the on-screen image instead drops the TV to its Art Mode menu at
    # the next upload, and the art channel goes silent there (the second house Great Room, 2026-10-22).
    keep = {keep_content_id}
    current = _current_art_id(art)
    if current and current != keep_content_id:
        keep.add(current)
        _log_progress(f"TV reports {current} as current; keeping it alongside {keep_content_id}")

    deletions = [item.get("content_id") for item in available if item.get("content_id") and item.get("content_id") not in keep]

    # Log what we are keeping to help debug duplicate issues
    kept = [item.get("content_id") for item in available if item.get("content_id") == keep_content_id]
    if len(kept) > 1:
        _log_progress(f"Warning: Found {len(kept)} copies of active image {keep_content_id}. Keeping all to avoid accidental deletion.")

    if not deletions:
        _LOGGER.debug("No other images to delete")
        return

    _log_progress(f"Deleting {len(deletions)} old images: {deletions}")
    art.delete_list(deletions)
    if debug:
        _LOGGER.debug("Deleted %s old images", len(deletions))
    time.sleep(_DELETE_SETTLE)


def _set_brightness(art, brightness: int, *, debug: bool) -> None:
    try:
        current = _get_brightness_value(art)
        if debug:
            _LOGGER.debug("Current brightness before set: %s", current)
    except Exception:
        current = None

    _set_brightness_value(art, brightness)
    time.sleep(_BRIGHTNESS_VERIFY_DELAY)

    try:
        confirmed = _get_brightness_value(art)
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to verify brightness after setting {brightness}: {err}") from err

    if confirmed != brightness:
        raise FrameArtUploadError(
            f"Expected brightness {brightness} but TV reported {confirmed}"
        )

    _LOGGER.info("Brightness set to %s", confirmed)


def _ensure_art_mode(art, *, debug: bool) -> None:
    try:
        status = art.get_artmode()
        if debug:
            _LOGGER.debug("Art mode status: %s", status)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Unable to read art mode status: %s", err)
        return

    if status == _ART_MODE_ON:
        return

    try:
        art.set_artmode(True)
        time.sleep(_INITIAL_UPLOAD_SETTLE)
        status = art.get_artmode()
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to enable art mode: {err}") from err

    if status != _ART_MODE_ON:
        raise FrameArtUploadError(f"TV art mode still {status}, expected {_ART_MODE_ON}")


def _log_file_details(file_path: Path, payload: bytes) -> None:
    size_mb = len(payload) / (1024 * 1024)
    _LOGGER.info("Preparing upload of %s (%.2f MB)", file_path.name, size_mb)

    if size_mb > _LARGE_FILE_MB:
        _LOGGER.warning(
            "File %.2f MB is large; Samsung Frame TVs may timeout. Consider resizing to < %.1f MB",
            size_mb,
            _WARN_FILE_MB,
        )
    elif size_mb > _WARN_FILE_MB:
        _LOGGER.info("File %.2f MB; expect longer upload times", size_mb)


def _fit_to_panel(payload: bytes, file_type: str, panel: tuple[int, int] = _PANEL_MAX) -> tuple[bytes, str]:
    """Shrink an image that is larger than the panel to fit inside it; anything that already fits is
    passed through byte for byte. A resized image is re-encoded as a baseline JPEG at quality 92 with
    the EXIF orientation applied (what phones and Samsung's app send). An unreadable image is passed
    through unchanged and the TV decides, as before."""
    try:
        import io
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(payload)) as img:
            width, height = img.size
            if width <= panel[0] and height <= panel[1]:
                return payload, file_type
            img = ImageOps.exif_transpose(img)
            rgb = img.convert("RGB")
            rgb.thumbnail(panel, Image.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=_RESIZED_JPEG_QUALITY, subsampling="4:2:0", progressive=False)
        resized = out.getvalue()
        _log_progress(
            f"Resized {width}x{height} to {rgb.width}x{rgb.height} for the panel "
            f"({len(payload) // 1024} KB -> {len(resized) // 1024} KB)"
        )
        return resized, "JPEG"
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Could not check the image size before upload; sending it as is: %s", err)
        return payload, file_type


def _detect_file_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "JPEG"
    if suffix == ".png":
        return "PNG"
    return "JPEG"


def _extract_content_id(response) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict) and "content_id" in response:
        return response["content_id"]
    raise FrameArtUploadError("Upload response did not contain a content_id")


def _token_path(ip: str) -> Path:
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    # Match flow_utils.safe_token_filename behavior: replace all non-alphanumeric with _
    safe_ip = re.sub(r"[^A-Za-z0-9]+", "_", ip)
    return TOKEN_DIR / f"{safe_ip}.token"


def _ip_control_token_path(ip: str) -> Path:
    """The TV's IP Control token, beside its WebSocket token and named the same way."""
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    safe_ip = re.sub(r"[^A-Za-z0-9]+", "_", ip)
    return TOKEN_DIR / f"{safe_ip}.ipcontrol.token"


def read_ip_control_token(ip: str) -> Optional[str]:
    """The stored IP Control token for this TV, or None."""
    path = _ip_control_token_path(ip)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as err:
        _LOGGER.warning("Could not read the IP Control token for %s (%s)", ip, type(err).__name__)
        return None
    return token or None


def has_ip_control_token(ip: str) -> bool:
    return read_ip_control_token(ip) is not None


def save_ip_control_token(ip: str, token: str) -> None:
    """Write the token atomically, readable by its owner only."""
    path = _ip_control_token_path(ip)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.replace(tmp, path)


def _build_client(ip: str, token_path: Path, timeout: Optional[float] = None) -> SamsungTVWS:
    try:
        return SamsungTVWS(
            host=ip,
            port=DEFAULT_PORT,
            timeout=timeout if timeout is not None else DEFAULT_TIMEOUT,
            token_file=str(token_path),
            name="FrameArtShuffler",
        )
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtConnectionError(f"Unable to connect to TV {ip}: {err}") from err


def _get_brightness_value(art: Any) -> int:
    if hasattr(art, "get_brightness"):
        return int(art.get_brightness())

    try:
        response = art._send_art_request(  # type: ignore[attr-defined]
            {"request": "get_brightness"},
            wait_for_event="d2d_service_message",
        )
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to read brightness: {err}") from err

    if not response:
        raise FrameArtUploadError("TV did not return a brightness response")

    try:
        raw = response.get("data")
        payload = json.loads(raw) if isinstance(raw, str) else raw or {}
        
        # Handle case where payload might not have 'value' key
        if "value" not in payload:
            _LOGGER.debug(f"Brightness response missing 'value' key. Response: {response}, Payload: {payload}")
            raise FrameArtUploadError(f"Brightness response missing 'value' field")
        
        return int(payload["value"])  # type: ignore[index]
    except FrameArtUploadError:
        raise  # Re-raise our own errors
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Malformed brightness payload: {err}") from err


def _set_brightness_value(art: Any, brightness: int) -> None:
    if hasattr(art, "set_brightness"):
        art.set_brightness(brightness)
        return

    try:
        art._send_art_request(  # type: ignore[attr-defined]
            {"request": "set_brightness", "value": brightness}
        )
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to set brightness {brightness}: {err}") from err


def delete_token(ip: str) -> None:
    """Delete the token files (WebSocket, and IP Control if paired) for the given IP address."""
    token_path = _token_path(ip)
    if token_path.exists():
        try:
            token_path.unlink()
            _LOGGER.info("Deleted token file for %s", ip)
        except OSError as err:
            raise FrameArtError(f"Failed to delete token file for {ip}: {err}") from err
    else:
        _LOGGER.info("No token file found for %s", ip)

    ip_token_path = _ip_control_token_path(ip)
    if ip_token_path.exists():
        try:
            ip_token_path.unlink()
            _LOGGER.info("Deleted IP Control token for %s", ip)
        except OSError as err:
            raise FrameArtError(f"Failed to delete the IP Control token for {ip}: {err}") from err


def _upload_chunked(
    art: Any,
    payload: bytes,
    file_type: str,
    matte: Optional[str] = None,
    portrait_matte: Optional[str] = None,
) -> str:
    """Upload image in chunks to avoid timeouts/hangs on large files."""
    file_size = len(payload)
    date = datetime.now().strftime("%Y:%m:%d %H:%M:%S")
    
    # 1. Send 'send_image' request to get connection info
    # Generate a unique request_id for this transaction
    req_id = str(uuid.uuid4())
    
    # Log session details
    _LOGGER.debug("Starting chunked upload. Session ID (art_uuid): %s, Request ID: %s", art.art_uuid, req_id)
    _LOGGER.debug("Image Date: %s, File Size: %s", date, file_size)
    
    request_data = {
        "request": "send_image",
        "file_type": file_type,
        "request_id": req_id,
        "id": art.art_uuid,
        "conn_info": {
            "d2d_mode": "socket",
            "connection_id": random.randrange(4 * 1024 * 1024 * 1024),
            "id": art.art_uuid,
        },
        "image_date": date,
        "matte_id": matte or 'none',
        "portrait_matte_id": portrait_matte or 'none',
        "file_size": file_size,
    }
    
    _LOGGER.debug("Sending send_image request for chunked upload: %s", json.dumps(request_data))
    data = art._send_art_request(request_data, wait_for_event="ready_to_use")
    if not data:
        raise FrameArtUploadError("TV did not return ready_to_use event")
        
    conn_info = json.loads(data["conn_info"])
    
    # 2. Prepare Header
    header = json.dumps({
        "num": 0,
        "total": 1,
        "fileLength": file_size,
        "fileName": "dummy",
        "fileType": file_type,
        "secKey": conn_info["key"],
        "version": "0.0.1",
    })
    
    # 3. Connect to secondary socket
    art_socket_raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    art_socket_raw.settimeout(30)  # Ensure this socket also has a timeout
    
    if conn_info.get('secured', False):
        art_socket = get_ssl_context().wrap_socket(art_socket_raw)
    else:
        art_socket = art_socket_raw
        
    try:
        _LOGGER.debug("Connecting to upload socket %s:%s...", conn_info["ip"], conn_info["port"])
        art_socket.connect((conn_info["ip"], int(conn_info["port"])))
        
        # 4. Send Header
        art_socket.send(len(header).to_bytes(4, "big"))
        art_socket.send(header.encode("ascii"))
        
        # 5. Send Payload in Chunks
        CHUNK_SIZE = 64 * 1024  # 64KB chunks
        total_sent = 0
        _LOGGER.info("Starting chunked upload (%s bytes, chunk size %s)...", file_size, CHUNK_SIZE)
        
        while total_sent < file_size:
            chunk = payload[total_sent : total_sent + CHUNK_SIZE]
            art_socket.send(chunk)
            total_sent += len(chunk)
            # Optional: very brief sleep to allow network buffers to drain if needed
            # time.sleep(0.001)
            
        _LOGGER.info("Chunked upload finished sending %s bytes", total_sent)
            
    except Exception as err:
        _LOGGER.error("Error during chunked upload transmission: %s", err)
        raise FrameArtUploadError(f"Chunked upload transmission failed: {err}") from err
    finally:
        art_socket.close()
        
    # 6. Wait for confirmation
    _LOGGER.debug("Waiting for image_added confirmation...")
    response = art.wait_for_response("image_added")
    
    if not response or "content_id" not in response:
        raise FrameArtUploadError("Upload finished but no content_id returned")
        
    return response["content_id"]


def _wait_with_countdown(seconds: float, msg: str) -> None:
    """Wait for specified seconds while logging a countdown inline."""
    _LOGGER.info(f"{msg} ({seconds}s)")
    
    # Ensure directory exists
    try:
        if not PROGRESS_LOG_FILE.parent.exists():
            if str(PROGRESS_LOG_FILE).startswith("/config"):
                PROGRESS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # If we can't write to file, just sleep
    if not PROGRESS_LOG_FILE.parent.exists():
        time.sleep(seconds)
        return

    try:
        timestamp = datetime.now().strftime("%H:%M:%S")
        with open(PROGRESS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {msg} ")
            f.flush()
            
            remaining = int(seconds)
            while remaining > 0:
                f.write(f"{remaining}... ")
                f.flush()
                time.sleep(1)
                remaining -= 1
            
            f.write("Done.\n")
    except Exception:
        # Fallback if file operations fail
        time.sleep(seconds)

import asyncio
import logging
import os

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_CONFIG_ENTRY_ID
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .const import (
    CCAPI_BASE,
    CCAPI_VER,
    CONF_HOST,
    CONF_PORT,
    DEFAULT_SAVE_PATH,
    DOMAIN,
    KEY_BEST_VER,
)
from .coordinator import CcapiCoordinator, find_endpoint_url

_LOGGER = logging.getLogger(__name__)


def _t() -> float:
    """Monotonic seconds, used for per-step timing of take_photo."""
    return asyncio.get_event_loop().time()


SERVICE_TAKE_PHOTO = "take_photo"

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_TAKE_PHOTO_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("save_path"): cv.string,
        vol.Optional("autofocus", default=True): cv.boolean,
        vol.Optional("delete_from_camera", default=False): cv.boolean,
    }
)

# Deleting every image cannot be undone, so the call demands the literal word
# "DELETE" rather than a boolean: a stray `true` from a template is easy to
# produce by accident, the exact string is not. There is deliberately no
# button entity, so nothing on a dashboard can wipe the card with one tap.
SERVICE_DELETE_ALL_IMAGES = "delete_all_images"
CONFIRM_DELETE_ALL_IMAGES = "DELETE"

SERVICE_DELETE_ALL_IMAGES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required("confirm"): cv.string,
    }
)

PLATFORMS = [
    "binary_sensor",
    "button",
    "camera",
    "select",
    "sensor",
    "switch",
    "text",
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the take_photo action once, for every camera entry."""

    async def handle_take_photo(call: ServiceCall) -> dict:
        entry = _resolve_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        save_path = call.data.get(
            "save_path",
            os.path.join(hass.config.media_dirs.get("local", "media/local"), DEFAULT_SAVE_PATH),
        )
        autofocus = call.data.get("autofocus", True)
        delete_from_camera = call.data.get("delete_from_camera", False)

        try:
            return await _do_take_photo(
                hass,
                entry.data[CONF_HOST],
                entry.data[CONF_PORT],
                save_path,
                autofocus,
                delete_from_camera,
            )
        except HomeAssistantError:
            raise
        except Exception as exc:
            _LOGGER.exception("take_photo failed unexpectedly")
            raise HomeAssistantError(str(exc)) from exc

    hass.services.async_register(
        DOMAIN,
        SERVICE_TAKE_PHOTO,
        handle_take_photo,
        schema=SERVICE_TAKE_PHOTO_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async def handle_delete_all_images(call: ServiceCall) -> dict:
        # Compared exactly - no trim, no case folding. ServiceValidationError
        # so HA answers 400 with the reason, not 500 and a traceback.
        got = call.data["confirm"]
        if got != CONFIRM_DELETE_ALL_IMAGES:
            raise ServiceValidationError(
                f"{SERVICE_DELETE_ALL_IMAGES} is destructive and was not confirmed: "
                f'pass confirm: "{CONFIRM_DELETE_ALL_IMAGES}" to proceed (got {got!r})'
            )
        entry = _resolve_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        return await coordinator.async_delete_all_contents()

    # Admin only: a non-admin user must not be able to wipe the card.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_ALL_IMAGES,
        handle_delete_all_images,
        schema=SERVICE_DELETE_ALL_IMAGES_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


def _resolve_entry(hass: HomeAssistant, entry_id: str | None) -> ConfigEntry:
    """Pick the camera a take_photo call targets.

    config_entry_id may be left out only while a single camera is loaded, so
    automations written before the field existed keep working.
    """
    if entry_id is None:
        loaded = hass.config_entries.async_loaded_entries(DOMAIN)
        if len(loaded) != 1:
            raise ServiceValidationError(
                "Several Canon cameras are set up: pass config_entry_id to pick one."
                if loaded
                else "No Canon camera is loaded."
            )
        return loaded[0]

    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(f"Unknown Canon camera entry: {entry_id}")
    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(f"Canon camera '{entry.title}' is not loaded.")
    return entry


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    coordinator = CcapiCoordinator(
        hass, entry.data[CONF_HOST], entry.data[CONF_PORT], entry.entry_id
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {"coordinator": coordinator}
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded


def _write_file(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


async def _do_take_photo(
    hass: HomeAssistant,
    host: str,
    port: int,
    save_path: str,
    autofocus: bool,
    delete_from_camera: bool,
) -> dict:
    # take_photo is callable by any user, not only admins: never write outside
    # the directories HA allows (media dirs, /config/www, allowlist_external_dirs).
    if not await hass.async_add_executor_job(hass.config.is_allowed_path, save_path):
        raise HomeAssistantError(
            f"Saving to '{save_path}' is not allowed. Use a media folder or add "
            "the directory to allowlist_external_dirs."
        )

    try:
        await hass.async_add_executor_job(
            lambda: os.makedirs(save_path, exist_ok=True)
        )
    except PermissionError:
        raise HomeAssistantError(
            f"Cannot create photo directory '{save_path}': permission denied. "
            "Pass a custom save_path to the take_photo service."
        )

    t_start = _t()
    manifest_url = f"http://{host}:{port}/{CCAPI_BASE}"

    async with aiohttp.ClientSession() as session:
        # Poll GET /ccapi until 200 — activates non-AVF cameras and gives us best_ver.
        # Camera returns 503 while starting up ("Taken in preparation").
        best_ver = CCAPI_VER
        manifest = {}
        deadline = asyncio.get_event_loop().time() + 30
        while True:
            try:
                async with session.get(
                    manifest_url, timeout=aiohttp.ClientTimeout(total=8)
                ) as resp:
                    if resp.status == 200:
                        manifest = await resp.json()
                        for ver_key, endpoints in manifest.items():
                            if isinstance(endpoints, list) and ver_key > best_ver:
                                best_ver = ver_key
                        break
                    if resp.status == 503:
                        _LOGGER.debug("Camera not ready yet (503), retrying...")
                    else:
                        body = await resp.text()
                        raise HomeAssistantError(
                            f"Camera returned HTTP {resp.status}: {body}"
                        )
            except HomeAssistantError:
                raise
            except asyncio.TimeoutError:
                _LOGGER.debug("Camera poll timed out, retrying...")
            except Exception as exc:
                _LOGGER.debug("Camera poll error: %s (%s)", exc, type(exc).__name__)
            if asyncio.get_event_loop().time() >= deadline:
                raise HomeAssistantError("Camera not ready within timeout")
            await asyncio.sleep(2)

        t_manifest = _t()

        base = f"http://{host}:{port}/{CCAPI_BASE}/{best_ver}"

        # Stop live view if active — camera returns 503 "Device busy" otherwise
        liveview_url = find_endpoint_url(manifest, host, port, "/shooting/liveview", method="post")
        if liveview_url:
            was_running = False
            try:
                async with session.post(
                    liveview_url,
                    # Both keys are mandatory, and stopping requires
                    # cameradisplay "on" - the camera answers 400 to off+off.
                    # The old {"liveviewsize": "off"} was rejected every time,
                    # so this never actually stopped anything.
                    json={"liveviewsize": "off", "cameradisplay": "on"},
                    timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    was_running = resp.status == 200
                    _LOGGER.debug("Stop live view before shutter: HTTP %s", resp.status)
            except Exception as exc:
                _LOGGER.debug("Stop live view before shutter failed (non-fatal): %s", exc)
            # Only wait for the stream to tear down if it was actually running.
            # When it is not, the camera answers 400 and there is nothing to
            # settle - this sleep was costing 0.5s on every single photo.
            if was_running:
                await asyncio.sleep(0.5)
        t_liveview = _t()

        # Drain first, then shoot, then poll - the order CCAPI documents. Doing
        # this before the shutter is what makes the post-shutter poll meaningful.
        event_base_url = find_endpoint_url(manifest, host, port, "/event/polling") or f"{base}/event/polling"
        await _drain_events(session, event_base_url)

        # Find the shutter endpoint from the manifest — don't assume it lives under best_ver
        shutter_url = find_endpoint_url(
            manifest, host, port, "/shooting/control/shutterbutton", method="post"
        ) or f"{base}/shooting/control/shutterbutton"
        _LOGGER.debug("Shutter URL: %s (best_ver=%s)", shutter_url, best_ver)

        async with session.post(
            shutter_url,
            json={"af": autofocus},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status not in (200, 202):
                body = await resp.text()
                raise HomeAssistantError(
                    f"Shutter failed: HTTP {resp.status} — {body}"
                )

        t_shutter = _t()
        _LOGGER.debug("Shutter triggered, waiting for image via event polling...")

        # Camera pushes addedcontents once the image is written.
        image_url = await _poll_for_new_image(session, event_base_url, host, port)

        if not image_url:
            # Fallback: sleep then walk storage tree
            _LOGGER.debug("Event polling yielded no image, falling back to storage walk")
            await asyncio.sleep(3)
            contents_base = await _discover_contents_base(session, host, port)
            image_url = await _find_latest_image(session, host, port, contents_base)

        if not image_url:
            raise HomeAssistantError("No image found after shutter trigger")

        t_find = _t()

        filename = image_url.split("/")[-1].split("?")[0]
        dest = os.path.join(save_path, filename)

        download_url = image_url.split("?")[0]
        async with session.get(
            download_url, timeout=aiohttp.ClientTimeout(total=60)
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise HomeAssistantError(
                    f"Image download failed: HTTP {resp.status} — {body}"
                )
            content = await resp.read()

        await hass.async_add_executor_job(_write_file, dest, content)
        t_download = _t()

        _LOGGER.info("Photo saved: %s", dest)

        if delete_from_camera:
            delete_url = image_url.split("?")[0]
            async with session.delete(
                delete_url, timeout=aiohttp.ClientTimeout(total=10)
            ) as del_resp:
                if del_resp.status in (200, 204):
                    _LOGGER.info("Deleted from camera: %s", delete_url)
                else:
                    body = await del_resp.text()
                    _LOGGER.warning(
                        "Delete from camera failed: HTTP %s — %s",
                        del_resp.status,
                        body,
                    )

        t_end = _t()
        # Logged at INFO on purpose: when a shot feels slow this one line says
        # which step ate the time. "locate" is the interesting one - the camera
        # is supposed to push addedcontents, and when that long-poll times out
        # instead the code falls back to a 3 s sleep plus a storage-tree walk,
        # which costs 15 s or more.
        _LOGGER.info(
            "take_photo %s took %.1fs (wake %.1f, liveview-stop %.1f, shutter %.1f, "
            "locate %.1f, download %.1f, delete %.1f)",
            filename,
            t_end - t_start,
            t_manifest - t_start,
            t_liveview - t_manifest,
            t_shutter - t_liveview,
            t_find - t_shutter,
            t_download - t_find,
            t_end - t_download,
        )

        hass.bus.async_fire(
            f"{DOMAIN}_photo_taken",
            {"path": dest, "filename": filename},
        )

        return {"path": dest, "filename": filename}


async def _drain_events(session: aiohttp.ClientSession, event_url: str) -> None:
    """Empty the camera's event queue so the next poll only sees our own shot.

    CCAPI documents the order as: poll once (returns {}), fire the shutter, poll
    again (returns addedcontents). Without the first drain a stale queue entry
    can be mistaken for the new photo, and an already-drained queue is what lets
    the post-shutter poll answer meaningfully instead of instantly-empty.
    """
    try:
        async with session.get(
            event_url, timeout=aiohttp.ClientTimeout(total=5)
        ) as resp:
            await resp.read()
            _LOGGER.debug("Drained event queue before shutter: HTTP %s", resp.status)
    except Exception as exc:
        _LOGGER.debug("Event queue drain failed (non-fatal): %s", exc)


def _image_from_added(added, host: str, port: int) -> str | None:
    """Pick the newest image out of an addedcontents list."""
    image_exts = {".jpg", ".jpeg", ".cr2", ".cr3", ".heif", ".heic"}
    for item in reversed(added):
        path = item if isinstance(item, str) else item.get("path") or item.get("url") or ""
        if os.path.splitext(path.lower().split("?")[0])[1] in image_exts:
            return _to_full_url(path, host, port)
    return None


async def _poll_for_new_image(
    session: aiohttp.ClientSession,
    event_url: str,
    host: str,
    port: int,
    deadline_s: float = 6.0,
) -> str | None:
    """Poll the event endpoint until the camera reports the new image.

    Previously this fired one GET with params={"timeout": "8"}, expecting the
    camera to hold the request open. "timeout" is not a CCAPI parameter - the
    documented long-poll is ?continue=on - so the camera answered immediately
    with an empty queue, the caller treated that as "no image", and every photo
    fell through to a blind 3 s sleep plus a storage-tree walk.

    Short repeated polls get the same answer as soon as the camera actually has
    it, without depending on chunked 100-Continue streaming.
    """
    deadline = asyncio.get_event_loop().time() + deadline_s
    attempt = 0
    while asyncio.get_event_loop().time() < deadline:
        attempt += 1
        try:
            async with session.get(
                event_url, timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                if resp.status == 200:
                    ev = await resp.json()
                    added = ev.get("addedcontents", [])
                    if added:
                        url = _image_from_added(added, host, port)
                        if url:
                            _LOGGER.debug(
                                "Event polling found the image after %d poll(s)", attempt
                            )
                            return url
                else:
                    _LOGGER.debug("Event polling: HTTP %s", resp.status)
        except Exception as exc:
            _LOGGER.debug("Event polling attempt %d failed: %s", attempt, exc)
        await asyncio.sleep(0.25)
    _LOGGER.debug("Event polling gave up after %d poll(s)", attempt)
    return None


async def _wait_until_ready(
    session: aiohttp.ClientSession, base: str, timeout: int = 30
) -> bool:
    """Poll until camera exits 'Taken in preparation' (503) startup state."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            async with session.get(
                f"{base}/deviceinformation",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status == 200:
                    return True
                if resp.status == 503:
                    _LOGGER.debug("Camera not ready yet (503), retrying...")
                    await asyncio.sleep(2)
                else:
                    _LOGGER.warning(
                        "Unexpected status %s from deviceinformation", resp.status
                    )
                    return False
        except aiohttp.ClientConnectorError:
            await asyncio.sleep(2)
    return False


def _extract_items(data: dict) -> list[str]:
    return data.get("path") or data.get("url") or []


def _to_full_url(path_or_url: str, host: str, port: int) -> str:
    if path_or_url.startswith("http"):
        return path_or_url
    return f"http://{host}:{port}{path_or_url}"


async def _get_json(session: aiohttp.ClientSession, url: str) -> dict | None:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                return await resp.json()
            _LOGGER.warning("GET %s returned HTTP %s", url, resp.status)
            return None
    except Exception as exc:
        _LOGGER.error("GET %s failed: %s", url, exc)
        return None


async def _discover_contents_base(
    session: aiohttp.ClientSession, host: str, port: int
) -> str:
    """Return base URL for the highest CCAPI version that exposes GET /contents."""
    url = f"http://{host}:{port}/{CCAPI_BASE}"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                data = await resp.json()
                best = None
                for ver, endpoints in data.items():
                    if not isinstance(endpoints, list):
                        continue
                    for ep in endpoints:
                        if not isinstance(ep, dict):
                            continue
                        raw = ep.get("path") or ep.get("url") or ""
                        if raw.startswith("http"):
                            from urllib.parse import urlparse as _up
                            raw = _up(raw).path
                        if raw.endswith("/contents") and ep.get("get"):
                            if best is None or ver > best:
                                best = ver
                            break
                if best:
                    _LOGGER.debug("Contents API version discovered: %s", best)
                    return f"http://{host}:{port}/{CCAPI_BASE}/{best}"
    except Exception as exc:
        _LOGGER.warning("Version discovery failed: %s", exc)

    for ver in ("ver110", "ver100"):
        probe = f"http://{host}:{port}/{CCAPI_BASE}/{ver}/contents"
        try:
            async with session.get(probe, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status in (200, 201):
                    _LOGGER.debug("Contents found by probe at %s", ver)
                    return f"http://{host}:{port}/{CCAPI_BASE}/{ver}"
        except Exception:
            pass

    _LOGGER.warning("Falling back to %s for contents", CCAPI_VER)
    return f"http://{host}:{port}/{CCAPI_BASE}/{CCAPI_VER}"


async def _find_latest_image(
    session: aiohttp.ClientSession, host: str, port: int, base: str
) -> str | None:
    """Walk CCAPI contents tree and return URL of the newest image."""
    data = await _get_json(session, f"{base}/contents")
    if not data:
        return None
    storage_items = _extract_items(data)
    if not storage_items:
        _LOGGER.error("No storage found on camera")
        return None
    storage_url = _to_full_url(storage_items[0], host, port)

    data = await _get_json(session, storage_url)
    if not data:
        return None
    dir_items = _extract_items(data)
    if not dir_items:
        _LOGGER.error("No directories on storage")
        return None
    dir_items_sorted = sorted(
        dir_items, key=lambda x: x.rstrip("/").split("/")[-1], reverse=True
    )
    latest_dir_url = _to_full_url(dir_items_sorted[0], host, port)

    count_data = await _get_json(session, f"{latest_dir_url}?kind=number")
    last_page = count_data.get("pagenumber", 1) if count_data else 1

    data = await _get_json(session, f"{latest_dir_url}?page={last_page}")
    if not data:
        return None
    file_items = _extract_items(data)
    if not file_items:
        _LOGGER.error("No files in directory %s (page %s)", latest_dir_url, last_page)
        return None

    image_exts = {".jpg", ".jpeg", ".cr2", ".cr3", ".heif", ".heic"}
    image_files = [
        f for f in file_items
        if os.path.splitext(f.lower().split("?")[0])[1] in image_exts
    ]
    if not image_files:
        _LOGGER.warning("No image files on last page, using all files")
        image_files = file_items

    return _to_full_url(image_files[-1], host, port)

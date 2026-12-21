"""Firmware update platform for OpenIPC cameras."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from typing import Any

import aiohttp
import asyncssh
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_SSH_HOST_KEY, CONF_WATCHED_PATHS, DEFAULT_WATCHED_PATHS, DOMAIN

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(hours=6)

GITHUB_API = "https://api.github.com/repos/OpenIPC/firmware"
GITHUB_RAW = "https://raw.githubusercontent.com/OpenIPC/firmware"
GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "homeassistant-openipc",
}
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)
SSH_PORT = 22
SSH_TIMEOUT = 15
INSTALL_TIMEOUT = 900
# After sysupgrade the camera reboots: wait, then poll SSH until it answers again
REBOOT_GRACE = 60
VERIFY_INTERVAL = 15
VERIFY_ATTEMPTS = 60
# os-release carries the build and its platform; ipcinfo names the vendor, SoC and image sensor
OS_INFO_CMD = (
    "cat /etc/os-release; "
    'echo "VENDOR=$(ipcinfo -v 2>/dev/null)"; '
    'echo "CHIP=$(ipcinfo --chip-name 2>/dev/null)"; '
    'echo "SENSOR=$(ipcinfo --short-sensor 2>/dev/null)"'
)
MAX_NOTES_COMMITS = 40
MAX_NOTES_FILES = 10
# GitHub's compare lists at most 300 files; a list that long may hide a relevant one
COMPARE_FILE_LIMIT = 300

BUILD_RE = re.compile(r"^nightly-(\d{8})-([0-9a-f]+)$")


def _relevant_files(
    files: list[str], vendor: str, platform: str, defconfig: str, watched: list[str]
) -> list[str]:
    """Return the changed files made for this camera's SoC or under a watched path.

    Shared scripts and packages change almost every night, mostly for other boards,
    so only these make a build worth offering.
    """
    family = re.search(r'^BR2_OPENIPC_SOC_FAMILY="([^"]+)"', defconfig, re.M)
    prefixes = (
        f"br-ext-chip-{vendor}/configs/{platform}_defconfig",
        *watched,
        *(
            (f"br-ext-chip-{vendor}/board/{family[1]}/", f"general/package/{vendor}-osdrv-{family[1]}/")
            if family
            else ()
        ),
    )
    return sorted({f for f in files if f.startswith(prefixes)})


def _has_artifact(build: dict[str, Any], platform: str | None) -> bool:
    """Whether a nightly ships an image for the platform (sysupgrade aborts otherwise).

    Stock images are stamped {soc}_{variant} and published as
    openipc.{soc}-{nor|nand}-{variant}[-split].tgz. A nightly can miss a variant when
    its build failed. Other platforms (builder images) cannot be checked.
    """
    parts = (platform or "").split("_")
    if len(parts) != 2 or not all(parts):
        return True
    soc, variant = (re.escape(part) for part in parts)
    pattern = re.compile(rf"^openipc\.{soc}-(nor|nand)-{variant}(-split)?\.tgz$")
    return any(pattern.match(asset.get("name", "")) for asset in build.get("assets", []))


def _build_date(build: str | None) -> str | None:
    match = BUILD_RE.match(build or "")
    return match.group(1) if match else None


def _build_sha(build: str | None) -> str | None:
    match = BUILD_RE.match(build or "")
    return match.group(2) if match else None


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the firmware update entity."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    if coordinator.is_beward or coordinator.is_vivotek:
        return
    async_add_entities([OpenIPCFirmwareUpdate(coordinator, entry)])


class OpenIPCFirmwareUpdate(CoordinatorEntity, UpdateEntity):
    """Firmware update entity backed by OpenIPC/firmware nightly builds."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    )
    _attr_title = "OpenIPC firmware"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self.entry = entry
        self._attr_name = f"{entry.data.get('name', 'OpenIPC')} Firmware"
        self._attr_unique_id = f"{entry.entry_id}_firmware_update"
        self._installed: str | None = None
        self._hardware: str | None = None
        self._vendor: str | None = None
        self._platform: str | None = None
        self._latest: dict[str, Any] | None = None
        # Files changed between consecutive nightlies (None: more than GitHub lists)
        self._changed: dict[tuple[str, str], list[str] | None] = {}
        self._defconfig: tuple[str, str] | None = None
        self._relevant: list[str] = []
        self._builds: list[dict[str, Any]] = []

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.entry.add_update_listener(self._async_entry_updated))
        # SSH and GitHub take seconds: check once Home Assistant runs instead of in setup
        self.async_on_remove(async_at_started(self.hass, self._async_first_check))
        self._sync_device()

    async def _async_first_check(self, hass) -> None:
        await self.async_update_ha_state(force_refresh=True)

    async def _async_entry_updated(self, hass, entry) -> None:
        """Judge the known nightlies again, e.g. after the watched paths changed."""
        if not self._builds:
            return
        try:
            self._latest = await self._async_offer(async_get_clientsession(hass), self._builds)
        except Exception as err:
            _LOGGER.debug("Cannot check OpenIPC firmware changes: %s", err)
        self.async_write_ha_state()

    @property
    def device_info(self):
        return {"identifiers": {(DOMAIN, self.entry.entry_id)}}

    @property
    def should_poll(self) -> bool:
        # Release checks hit GitHub and SSH, so they run on their own interval
        return True

    @property
    def installed_version(self) -> str | None:
        if self._installed:
            return self._installed
        data = self.coordinator.data or {}
        return data.get("parsed", {}).get("firmware")

    @property
    def latest_version(self) -> str | None:
        if self._latest:
            return self._latest["tag_name"]
        return self.installed_version

    @property
    def release_url(self) -> str | None:
        return self._latest.get("html_url") if self._latest else None

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        if latest_version == installed_version:
            return False
        latest_date = _build_date(latest_version)
        installed_date = _build_date(installed_version)
        if latest_date and installed_date:
            return latest_date >= installed_date
        # Installed build is not a dated nightly (or unknown): offer the update
        return latest_date is not None

    async def async_update(self) -> None:
        """Check the installed and the latest firmware build."""
        await self._async_read_installed()

        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{GITHUB_API}/releases?per_page=30",
                headers=GITHUB_HEADERS,
                timeout=HTTP_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
                releases = await resp.json()
            self._builds = [r for r in releases if BUILD_RE.match(r.get("tag_name", ""))]
            if self._builds:
                self._latest = await self._async_offer(session, self._builds)
        except Exception as err:
            _LOGGER.debug("Cannot fetch OpenIPC firmware releases: %s", err)

    async def _async_offer(self, session, builds: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the newest build if a change since the installed one reaches this camera."""
        tags = [build["tag_name"] for build in builds]
        # The newest nightly may lack this camera's image: offer the newest that has it
        first = next((i for i, b in enumerate(builds) if _has_artifact(b, self._platform)), None)
        if first is None:
            self._relevant = []
            return None
        newest = builds[first]
        if not (self._vendor and self._platform) or self._installed not in tags:
            # shortcut: unknown platform or a build older than the last 30 nightlies
            # cannot be compared, so the newest build is offered as before
            self._relevant = []
            return newest
        installed_at = tags.index(self._installed)
        if first >= installed_at:  # the installed build is already the newest one
            self._relevant = []
            return None

        # Consecutive nightlies, oldest first: each compare stays under GitHub's file limit
        shas = [_build_sha(tag) for tag in reversed(tags[first : installed_at + 1])]
        cache, self._changed = self._changed, {}
        for pair in zip(shas, shas[1:]):
            self._changed[pair] = (
                cache[pair] if pair in cache else await self._async_changed_files(session, *pair)
            )
        if None in self._changed.values():
            self._relevant = ["(more files changed than GitHub lists)"]
            return newest

        defconfig = await self._async_defconfig(session, newest["tag_name"])
        if defconfig is None:  # e.g. an OpenIPC/builder device image: no defconfig to match
            self._relevant = []
            return newest
        files = [f for changed in self._changed.values() for f in changed]
        watched = self.entry.options.get(CONF_WATCHED_PATHS, DEFAULT_WATCHED_PATHS)
        self._relevant = _relevant_files(files, self._vendor, self._platform, defconfig, watched)
        return newest if self._relevant else None

    async def _async_changed_files(self, session, old: str, new: str) -> list[str] | None:
        async with session.get(
            f"{GITHUB_API}/compare/{old}...{new}", headers=GITHUB_HEADERS, timeout=HTTP_TIMEOUT
        ) as resp:
            resp.raise_for_status()
            files = [f["filename"] for f in (await resp.json()).get("files", [])]
        return None if len(files) >= COMPARE_FILE_LIMIT else files

    async def _async_defconfig(self, session, tag: str) -> str | None:
        """Buildroot defconfig of this camera's image in a build (None if there is none)."""
        if not self._defconfig or self._defconfig[0] != tag:
            path = f"br-ext-chip-{self._vendor}/configs/{self._platform}_defconfig"
            async with session.get(f"{GITHUB_RAW}/{tag}/{path}", timeout=HTTP_TIMEOUT) as resp:
                if resp.status == 404:
                    return None
                resp.raise_for_status()
                self._defconfig = (tag, await resp.text())
        return self._defconfig[1]

    async def async_release_notes(self) -> str | None:
        """Return commits between the installed and the latest build."""
        if not self._latest:
            return None
        latest_tag = self._latest["tag_name"]
        header = f"Build [{latest_tag}]({self._latest.get('html_url', '')})\n\n"
        if self._relevant:
            header += f"Changes for {self._platform}:\n" + "".join(
                f"- `{f}`\n" for f in self._relevant[:MAX_NOTES_FILES]
            )
            if len(self._relevant) > MAX_NOTES_FILES:
                header += f"- ... and {len(self._relevant) - MAX_NOTES_FILES} more files\n"
            header += "\n"
        old_sha = _build_sha(self._installed)
        new_sha = _build_sha(latest_tag)
        if not (old_sha and new_sha) or old_sha == new_sha:
            return header + (self._latest.get("body") or "")
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                f"{GITHUB_API}/compare/{old_sha}...{new_sha}",
                headers=GITHUB_HEADERS,
                timeout=HTTP_TIMEOUT,
            ) as resp:
                resp.raise_for_status()
                compare = await resp.json()
        except Exception as err:
            _LOGGER.debug("Cannot fetch firmware changelog: %s", err)
            return header + (self._latest.get("body") or "")

        commits = compare.get("commits", [])
        lines = [
            f"- {c['commit']['message'].splitlines()[0]} ({c['sha'][:7]})"
            for c in reversed(commits[-MAX_NOTES_COMMITS:])
        ]
        total = compare.get("total_commits", len(commits))
        if total > len(lines):
            lines.append(
                f"- ... and {total - len(lines)} more, see [full comparison]"
                f"({compare.get('html_url', '')})"
            )
        return header + "\n".join(lines)

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Flash a build with sysupgrade; the camera reboots when done."""
        target = version or (self._latest or {}).get("tag_name")
        if not target or not BUILD_RE.match(target):
            raise HomeAssistantError("No OpenIPC firmware build available to install")

        # in_progress is shown by UpdateEntity.async_install_with_progress
        try:
            async with await self._connect() as conn:
                try:
                    result = await asyncio.wait_for(
                        conn.run(f"sysupgrade --build={target}", check=False),
                        INSTALL_TIMEOUT,
                    )
                except (asyncssh.ConnectionLost, asyncssh.DisconnectError):
                    # The camera reboots into the new firmware, dropping the session
                    _LOGGER.info("Camera disconnected during upgrade (expected)")
                else:
                    if result.exit_status not in (0, None):
                        raise HomeAssistantError(
                            f"sysupgrade failed: {(result.stderr or result.stdout or '').strip()[-300:]}"
                        )
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Firmware update failed: {err}") from err

        # Stop offering the build while the camera reboots; the check after the
        # reboot puts the offer back if the camera still runs an older build.
        self._installed = target
        self.entry.async_create_background_task(
            self.hass, self._async_verify_install(target), f"{self.entity_id} verify"
        )

    async def _async_verify_install(self, target: str) -> None:
        """Read the build once the camera is back from the upgrade reboot."""
        await asyncio.sleep(REBOOT_GRACE)
        for _ in range(VERIFY_ATTEMPTS):
            if await self._async_read_installed():
                if self._installed != target:
                    _LOGGER.warning(
                        "%s runs %s after installing %s", self.entity_id, self._installed, target
                    )
                self.async_write_ha_state()
                return
            await asyncio.sleep(VERIFY_INTERVAL)
        # shortcut: camera not back within ~15 min; the 6 h poll verifies later
        _LOGGER.warning("%s did not come back after the firmware update", self.entity_id)

    @property
    def _host_key_issue_id(self) -> str:
        return f"ssh_host_key_changed_{self.entry.entry_id}"

    async def _connect(self):
        """Open an SSH session, trusting only the host key seen on first contact.

        The first connection pins the camera's host key in the config entry
        (trust on first use). Afterwards a different key is refused and raised
        as a repair issue, so the root password is never sent to a device that
        merely took over the camera's address. The key survives a sysupgrade;
        a factory reset of the camera creates a new one.
        """
        host = self.coordinator.host
        pinned = self.entry.data.get(CONF_SSH_HOST_KEY)
        known_hosts = ([asyncssh.import_public_key(pinned)], [], []) if pinned else None
        try:
            conn = await asyncssh.connect(
                host,
                port=SSH_PORT,
                username=self.coordinator.username,
                password=self.coordinator.password,
                known_hosts=known_hosts,
                connect_timeout=SSH_TIMEOUT,
            )
        except asyncssh.HostKeyNotVerifiable as err:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._host_key_issue_id,
                is_fixable=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key="ssh_host_key_changed",
                translation_placeholders={"name": self.entry.title, "host": host},
                data={"entry_id": self.entry.entry_id},
            )
            raise HomeAssistantError(
                f"SSH host key of {host} does not match the pinned key, "
                "see Settings > System > Repairs"
            ) from err

        if pinned:
            ir.async_delete_issue(self.hass, DOMAIN, self._host_key_issue_id)
        elif (key := conn.get_server_host_key()) is not None:
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={
                    **self.entry.data,
                    CONF_SSH_HOST_KEY: key.export_public_key().decode().strip(),
                },
            )
            _LOGGER.info("Pinned SSH host key of %s (%s)", host, key.get_algorithm())
        return conn

    async def _async_read_installed(self) -> bool:
        """Read build and hardware over SSH; False if the camera did not answer."""
        try:
            async with await self._connect() as conn:
                result = await conn.run(OS_INFO_CMD, check=False, timeout=SSH_TIMEOUT)
        except Exception as err:
            _LOGGER.debug("Cannot read firmware build over SSH: %s", err)
            return False
        info = _parse_os_info(result.stdout)
        self._installed = info.get("BUILD_ID")
        self._vendor = info.get("VENDOR")
        self._platform = info.get("BUILD_PLATFORM")
        self._hardware = " / ".join(
            info[key].upper() for key in ("CHIP", "SENSOR") if info.get(key)
        ) or None
        self._sync_device()
        return True

    def _sync_device(self) -> None:
        """Show firmware and hardware on the device page; keep known values otherwise."""
        device_id = self.registry_entry and self.registry_entry.device_id
        versions = {
            key: value
            for key, value in (
                ("sw_version", self.installed_version),
                ("hw_version", self._hardware),
            )
            if value
        }
        if device_id and versions:
            dr.async_get(self.hass).async_update_device(device_id, **versions)


def _parse_os_info(text: str | None) -> dict[str, str]:
    """Parse KEY=value lines (os-release style, values optionally quoted)."""
    info = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and (value := value.strip().strip('"')):
            info[key.strip()] = value
    return info


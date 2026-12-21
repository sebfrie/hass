"""Firmware update entity: the offer disappears on install and comes back if the build did not change.

Run: pip install pytest-homeassistant-custom-component asyncssh aiofiles && pytest
"""
from unittest.mock import MagicMock

import asyncssh
import pytest
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.openipc import update
from custom_components.openipc.config_flow import OpenIPCOptionsFlow
from custom_components.openipc.const import CONF_WATCHED_PATHS, DEFAULT_WATCHED_PATHS, DOMAIN
from custom_components.openipc.update import OpenIPCFirmwareUpdate, _parse_os_info

OLD = "nightly-20261121-7f3c1e9"
NEW = "nightly-20261123-9e6a052"


class FakeConn:
    def __init__(self, stdout=None):
        self.stdout = stdout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def run(self, cmd, **kwargs):
        if self.stdout is None:  # sysupgrade: camera reboots and drops the session
            raise asyncssh.ConnectionLost("reboot")
        return MagicMock(stdout=self.stdout, exit_status=0)


def os_info(build):
    return f'NAME="OpenIPC"\nBUILD_ID="{build}"\nCHIP=ssc338q\nSENSOR=imx415\n'


@pytest.mark.parametrize(("booted", "offered"), [(NEW, False), (OLD, True)])
async def test_install_then_verify(hass, monkeypatch, booted, offered):
    monkeypatch.setattr(update, "REBOOT_GRACE", 0)
    entry = MockConfigEntry(domain="openipc", data={"name": "Cam"})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("openipc", entry.entry_id)}
    )

    entity = OpenIPCFirmwareUpdate(MagicMock(data={"parsed": {}}), entry)
    entity.hass = hass
    entity.entity_id = "update.cam_firmware"
    entity.registry_entry = MagicMock(device_id=device.id)
    entity.async_write_ha_state = MagicMock()
    entity._installed = OLD
    entity._latest = {"tag_name": NEW}
    assert entity.state == "on"

    conns = iter([FakeConn(), FakeConn(os_info(booted))])
    entity._connect = lambda: _ready(next(conns))

    await entity.async_install(NEW, False)
    assert entity.state == "off"  # no offer while the camera reboots

    await hass.async_block_till_done(wait_background_tasks=True)
    assert (entity.state == "on") is offered
    device = dr.async_get(hass).async_get(device.id)
    assert device.sw_version == booted
    assert device.hw_version == "SSC338Q / IMX415"


async def _ready(value):
    return value


def test_parse_os_info_skips_empty_values():
    assert _parse_os_info('BUILD_ID="x"\nCHIP=\nnoise') == {"BUILD_ID": "x"}


DEFCONFIG = 'BR2_OPENIPC_SOC_MODEL="ssc338q"\nBR2_OPENIPC_SOC_FAMILY="infinity6e"\n'
SOC_FILES = [
    "br-ext-chip-sigmastar/configs/ssc338q_lite_defconfig",
    "br-ext-chip-sigmastar/board/infinity6e/infinity6e-ssc012b.config",
    "general/package/sigmastar-osdrv-infinity6e/files/kmod/mi_venc.ko",
    "general/package/majestic/majestic.mk",
]
OTHER_FILES = [
    "br-ext-chip-sigmastar/configs/ssc338q_ultimate_defconfig",
    "br-ext-chip-hisilicon/configs/hi3536dv100_lite_defconfig",
    "general/overlay/usr/sbin/sysupgrade",
    "general/package/majestic-fonts/majestic-fonts.mk",
]


@pytest.mark.parametrize(
    ("watched", "expected"),
    [
        (DEFAULT_WATCHED_PATHS, SOC_FILES),
        ([], SOC_FILES[:3]),
        (["general/package/majestic-fonts/"], SOC_FILES[:3] + OTHER_FILES[3:]),
    ],
)
def test_relevant_files_keeps_this_soc_and_watched_paths(watched, expected):
    found = update._relevant_files(
        SOC_FILES + OTHER_FILES, "sigmastar", "ssc338q_lite", DEFCONFIG, watched
    )
    assert found == sorted(expected)


@pytest.mark.parametrize(
    ("installed", "changed", "offered"),
    [
        (OLD, {("7f3c1e9", "9e6a052"): OTHER_FILES}, False),
        (OLD, {("7f3c1e9", "9e6a052"): OTHER_FILES[:1] + SOC_FILES[:1]}, True),
        (OLD, {("7f3c1e9", "9e6a052"): None}, True),  # more files than GitHub lists
        ("nightly-20261001-0000000", {}, True),  # too old to compare: offered as before
        (NEW, {}, False),
    ],
)
async def test_offer_only_builds_that_reach_the_soc(installed, changed, offered):
    await _check_offer(installed, changed, DEFCONFIG, offered)


async def test_offer_without_defconfig_falls_back_to_newest():
    await _check_offer(OLD, {("7f3c1e9", "9e6a052"): OTHER_FILES}, None, True)


async def test_offer_follows_watched_paths_option():
    options = {CONF_WATCHED_PATHS: ["general/package/majestic-fonts/"]}
    await _check_offer(OLD, {("7f3c1e9", "9e6a052"): OTHER_FILES}, DEFCONFIG, True, options)


async def test_options_flow_edits_watched_paths(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    flow = OpenIPCOptionsFlow()
    flow.hass, flow.handler = hass, entry.entry_id
    form = await flow.async_step_init()
    assert form["data_schema"]({}) == {CONF_WATCHED_PATHS: DEFAULT_WATCHED_PATHS}

    result = await flow.async_step_init(
        {CONF_WATCHED_PATHS: [" /general/package/majestic-af/ ", "general/package/majestic/", " "]}
    )
    assert result["data"] == {
        CONF_WATCHED_PATHS: ["general/package/majestic-af/", "general/package/majestic/"]
    }


async def _check_offer(installed, changed, defconfig, offered, options=None):
    entry = MagicMock(options=options or {})
    entity = OpenIPCFirmwareUpdate(MagicMock(data={"parsed": {}}), entry)
    entity._installed, entity._vendor, entity._platform = installed, "sigmastar", "ssc338q_lite"

    async def changed_files(session, old, new):
        return changed[(old, new)]

    entity._async_changed_files = changed_files
    entity._async_defconfig = lambda session, tag: _ready(defconfig)

    builds = [build(NEW), build(OLD)]
    assert (await entity._async_offer(None, builds) is not None) is offered


def build(tag, *assets):
    names = assets or ("openipc.ssc338q-nor-lite-split.tgz",)
    return {"tag_name": tag, "assets": [{"name": name} for name in names]}


async def test_offer_skips_nightlies_without_an_image_for_the_camera():
    entity = OpenIPCFirmwareUpdate(MagicMock(data={"parsed": {}}), MagicMock(options={}))
    entity._platform = "ssc338q_lite"  # no vendor: offered without comparing changes
    ultimate = "openipc.ssc338q-nor-ultimate-split.tgz"

    builds = [build(NEW, ultimate), build("nightly-20261122-aaaaaaa"), build(OLD)]
    assert await entity._async_offer(None, builds) == builds[1]
    assert await entity._async_offer(None, [build(NEW, ultimate), build(OLD, ultimate)]) is None

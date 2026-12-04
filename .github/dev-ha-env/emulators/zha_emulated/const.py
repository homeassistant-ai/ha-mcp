"""Constants of the emulated ZHA radio (no zigpy imports here)."""

DOMAIN = "zha_emulated"
ZHA_DOMAIN = "zha"

# The serial path the ZHA entry names; only this path gets the emulated radio.
DEVICE_PATH = "/dev/zha_emulated"

ZHA_ENTRY_DATA = {
    "device": {"path": DEVICE_PATH, "baudrate": 115200, "flow_control": None},
    "radio_type": "ezsp",
}
ZHA_ENTRY_VERSION = 5
ZHA_ENTRY_MINOR_VERSION = 2

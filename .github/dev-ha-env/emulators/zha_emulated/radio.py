"""An in-memory Zigbee network that Core's ``zha`` integration runs on.

The radio is a zigpy ``ControllerApplication`` whose serial I/O does nothing, as
Core's own ZHA tests use (``_FakeApp`` in ``tests/components/zha/conftest.py``).
It is handed to ZHA where bellows would open an EZSP stick, but only for the
emulated device path; any other EZSP radio still gets bellows.

Every packet ZHA sends is answered by the device it is addressed to, from state
kept here: attribute reads and writes, cluster commands (On/Off, Level, Groups,
Identify), and the ZDO requests binding, removal, permit, re-interview and the
topology scan send. A command that changes a light reports the new value back.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Any

import bellows.zigbee.application as bellows_app
import zigpy.config as zconf
import zigpy.device
import zigpy.endpoint
import zigpy.exceptions
import zigpy.profiles.zha as zha_profile
import zigpy.state
import zigpy.types as t
import zigpy.zdo
import zigpy.zdo.types as zdo_t
from zigpy.application import ControllerApplication
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import (
    Basic,
    Groups,
    Identify,
    LevelControl,
    OnOff,
    Ota,
)

from .const import DEVICE_PATH

_LOGGER = logging.getLogger(__name__)

_GENERAL = foundation.GeneralCommand
_SUCCESS = foundation.Status.SUCCESS
_ZDO = zdo_t.ZDOCmd
_MAINS_ROUTER = b"\x01\x40\x8e\x34\x12\x52\x52\x00\x00\x2c\x52\x00\x00"
_COORDINATOR = b"\x00\x40\x8f\x34\x12\x52\x52\x00\x00\x2c\x52\x00\x00"


@dataclass(frozen=True)
class EndpointSpec:
    """One endpoint of an emulated device."""

    device_type: int
    inputs: tuple[int, ...]
    outputs: tuple[int, ...] = ()
    profile: int = zha_profile.PROFILE_ID


@dataclass(frozen=True)
class DeviceSpec:
    """One emulated device and the attribute values it starts with."""

    ieee: str
    nwk: int
    manufacturer: str
    model: str
    node_descriptor: bytes
    endpoints: dict[int, EndpointSpec]
    attributes: dict[tuple[int, int], dict[int, Any]] = field(default_factory=dict)
    lqi: int = 200
    rssi: int = -45


def _basic(manufacturer: str, model: str, power_source: int) -> dict[int, Any]:
    return {
        0x0000: 8,  # zcl_version
        0x0001: 1,  # app_version
        0x0002: 0,  # stack_version
        0x0003: 1,  # hw_version
        0x0004: manufacturer,
        0x0005: model,
        0x0006: "20261203",  # date_code
        0x0007: power_source,
        0x0010: "",  # location_desc
        0x4000: "1.0.0",  # sw_build_id
    }


COORDINATOR = DeviceSpec(
    ieee="00:15:8d:00:02:32:4f:32",
    nwk=0x0000,
    manufacturer="Emulated",
    model="Emulated Coordinator",
    node_descriptor=_COORDINATOR,
    endpoints={1: EndpointSpec(0x0005, (Basic.cluster_id, Groups.cluster_id))},
    attributes={(1, Basic.cluster_id): _basic("Emulated", "Emulated Coordinator", 1)},
)

LIGHT = DeviceSpec(
    ieee="00:11:22:33:44:55:66:77",
    nwk=0xB79C,
    manufacturer="Emulated",
    model="Emulated Dimmable Light",
    node_descriptor=_MAINS_ROUTER,
    endpoints={
        1: EndpointSpec(
            zha_profile.DeviceType.DIMMABLE_LIGHT,
            (
                Basic.cluster_id,
                Identify.cluster_id,
                Groups.cluster_id,
                OnOff.cluster_id,
                LevelControl.cluster_id,
            ),
            (Ota.cluster_id,),
        )
    },
    attributes={
        (1, Basic.cluster_id): _basic("Emulated", "Emulated Dimmable Light", 1),
        (1, Identify.cluster_id): {0x0000: 0},
        (1, Groups.cluster_id): {0x0000: 0},
        (1, OnOff.cluster_id): {
            0x0000: False,  # on_off
            0x4000: True,  # global_scene_control
            0x4001: 0,  # on_time
            0x4002: 0,  # off_wait_time
            0x4003: 0xFF,  # start_up_on_off: previous
        },
        (1, LevelControl.cluster_id): {
            0x0000: 254,  # current_level
            0x0001: 0,  # remaining_time
            0x0002: 1,  # min_level
            0x0003: 254,  # max_level
            0x000F: 0,  # options
            0x0010: 0,  # on_off_transition_time
            0x0011: 0xFF,  # on_level
            0x4000: 0xFF,  # start_up_current_level: previous
        },
    },
)

DIMMER_SWITCH = DeviceSpec(
    ieee="00:11:22:33:44:55:66:88",
    nwk=0x1F2E,
    manufacturer="Emulated",
    model="Emulated Dimmer Switch",
    node_descriptor=_MAINS_ROUTER,
    endpoints={
        1: EndpointSpec(
            zha_profile.DeviceType.DIMMER_SWITCH,
            (Basic.cluster_id, Identify.cluster_id),
            (OnOff.cluster_id, LevelControl.cluster_id, Ota.cluster_id),
        )
    },
    attributes={
        (1, Basic.cluster_id): _basic("Emulated", "Emulated Dimmer Switch", 1),
        (1, Identify.cluster_id): {0x0000: 0},
    },
    lqi=170,
    rssi=-60,
)

# A second light: ZHA makes a group's entity, and its device, only once the
# group holds two members of one kind.
LIGHT_B = replace(
    LIGHT,
    ieee="00:11:22:33:44:55:66:99",
    nwk=0x2A3B,
    model="Emulated Dimmable Light B",
    attributes={
        **LIGHT.attributes,
        (1, Basic.cluster_id): _basic("Emulated", "Emulated Dimmable Light B", 1),
    },
)

NETWORK = (COORDINATOR, LIGHT, DIMMER_SWITCH, LIGHT_B)


class EmulatedRadio(ControllerApplication):
    """zigpy's application on a radio that exists only in memory."""

    def __init__(self, config: dict[str, Any]) -> None:
        config = {
            **config,
            zconf.CONF_DATABASE: None,
            zconf.CONF_STARTUP_ENERGY_SCAN: False,
            zconf.CONF_NWK_BACKUP_ENABLED: False,
            zconf.CONF_TOPO_SCAN_ENABLED: False,
            zconf.CONF_OTA: {zconf.CONF_OTA_ENABLED: False},
        }
        super().__init__(config)
        self._specs: dict[t.EUI64, DeviceSpec] = {}
        # (ieee, endpoint, cluster) -> attribute id -> value
        self._attributes: dict[tuple[t.EUI64, int, int], dict[int, Any]] = {}
        # (ieee, endpoint) -> group id -> group name
        self._memberships: dict[tuple[t.EUI64, int], dict[int, str]] = {}
        # ieee -> (src endpoint, cluster, destination) bindings
        self._bindings: dict[t.EUI64, set[tuple[int, int, str]]] = {}
        self._report_tsn = itertools.count(1)

    # The radio's I/O, as Core's ``_FakeApp``: nothing to open or write.

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def start_network(self) -> None:
        pass

    async def load_network_info(self, *, load_devices: bool = False) -> None:
        pass

    async def write_network_info(
        self, *, network_info: zigpy.state.NetworkInfo, node_info: zigpy.state.NodeInfo
    ) -> None:
        self.state.network_info = network_info
        self.state.node_info = node_info

    async def reset_network_info(self) -> None:
        pass

    async def add_endpoint(self, descriptor: zdo_t.SimpleDescriptor) -> None:
        pass

    async def force_remove(self, dev: zigpy.device.Device) -> None:
        pass

    async def permit_ncp(self, time_s: int = 60) -> None:
        pass

    async def permit_with_link_key(
        self, node: t.EUI64, link_key: t.KeyData, time_s: int = 60
    ) -> None:
        pass

    async def _move_network_to_channel(
        self, new_channel: int, new_nwk_update_id: int
    ) -> None:
        self.state.network_info = self.state.network_info.replace(
            channel=t.uint8_t(new_channel),
            nwk_update_id=t.uint8_t(new_nwk_update_id),
        )

    # The network, built where zigpy would load its database.

    async def _load_db(self) -> None:
        coordinator_ieee = t.EUI64.convert(COORDINATOR.ieee)
        node = self.state.node_info
        node.nwk = t.NWK(0x0000)
        node.ieee = coordinator_ieee
        node.logical_type = zdo_t.LogicalType.Coordinator
        node.manufacturer = COORDINATOR.manufacturer
        node.model = COORDINATOR.model
        node.version = "emulated 1.0"
        network = self.state.network_info
        network.pan_id = t.PanId(0x1A62)
        network.extended_pan_id = t.ExtendedPanId(coordinator_ieee)
        network.channel = t.uint8_t(15)
        network.channel_mask = t.Channels.ALL_CHANNELS
        network.nwk_update_id = t.uint8_t(0)
        network.security_level = t.uint8_t(5)
        network.network_key = zigpy.state.Key(
            key=t.KeyData(range(16)), seq=t.uint8_t(0)
        )
        network.tc_link_key = zigpy.state.Key(
            key=t.KeyData(b"ZigBeeAlliance09"), partner_ieee=coordinator_ieee
        )
        network.source = "zha_emulated"
        for spec in NETWORK:
            self._add(spec)

    def _add(self, spec: DeviceSpec) -> None:
        ieee = t.EUI64.convert(spec.ieee)
        device = self.add_device(ieee=ieee, nwk=t.NWK(spec.nwk))
        device.node_desc = zdo_t.NodeDescriptor.deserialize(spec.node_descriptor)[0]
        device.manufacturer = spec.manufacturer
        device.model = spec.model
        device.lqi = spec.lqi
        device.rssi = spec.rssi
        device.last_seen = time.time()
        for endpoint_id, ep_spec in spec.endpoints.items():
            endpoint = device.add_endpoint(endpoint_id)
            endpoint.profile_id = ep_spec.profile
            endpoint.device_type = ep_spec.device_type
            for cluster_id in ep_spec.inputs:
                cluster = endpoint.add_input_cluster(cluster_id)
                values = dict(spec.attributes.get((endpoint_id, cluster_id), {}))
                self._attributes[(ieee, endpoint_id, cluster_id)] = values
                for attrid in (0x0004, 0x0005, 0x0007):
                    if cluster_id == Basic.cluster_id and attrid in values:
                        cluster.update_attribute(attrid, values[attrid])
            for cluster_id in ep_spec.outputs:
                endpoint.add_output_cluster(cluster_id)
            endpoint.status = zigpy.endpoint.Status.ZDO_INIT
            self._memberships[(ieee, endpoint_id)] = {}
        self._specs[ieee] = spec
        self._bindings[ieee] = set()

    # Every packet sent is answered by the device it is addressed to.

    async def send_packet(self, packet: t.ZigbeePacket) -> None:
        assert packet.dst is not None
        mode = packet.dst.addr_mode
        if mode == t.AddrMode.Group:
            self._groupcast(packet)
            return
        if mode == t.AddrMode.Broadcast:
            return
        try:
            device = self.get_device_with_address(packet.dst)
        except KeyError as exc:
            raise zigpy.exceptions.DeliveryError(
                f"No emulated device at {packet.dst}"
            ) from exc
        if device.ieee not in self._specs:
            raise zigpy.exceptions.DeliveryError(f"{device} is not emulated")
        if packet.dst_ep == zigpy.zdo.ZDO_ENDPOINT:
            replies = self._zdo_reply(device, packet)
        else:
            replies = self._zcl_reply(device, packet)
        loop = asyncio.get_running_loop()
        for reply in replies:
            loop.call_soon(self.packet_received, reply)

    def _packet_from(
        self,
        device: zigpy.device.Device,
        *,
        src_ep: int,
        dst_ep: int,
        profile: int,
        cluster_id: int,
        tsn: int,
        data: bytes,
    ) -> t.ZigbeePacket:
        spec = self._specs[device.ieee]
        return t.ZigbeePacket(
            src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
            src_ep=t.uint8_t(src_ep),
            dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=t.NWK(0x0000)),
            dst_ep=t.uint8_t(dst_ep),
            tsn=t.uint8_t(tsn),
            profile_id=t.uint16_t(profile),
            cluster_id=t.uint16_t(cluster_id),
            data=t.SerializableBytes(data),
            lqi=t.uint8_t(spec.lqi),
            rssi=t.int8s(spec.rssi),
        )

    # ZDO

    def _zdo_reply(
        self, device: zigpy.device.Device, packet: t.ZigbeePacket
    ) -> list[t.ZigbeePacket]:
        hdr, args = device.zdo.deserialize(packet.cluster_id, packet.data.serialize())
        command = hdr.command_id
        status = zdo_t.Status.SUCCESS
        if command in (_ZDO.Bind_req, _ZDO.Unbind_req):
            reply = [self._bind(device, command == _ZDO.Bind_req, args)]
        elif command in (_ZDO.Mgmt_Leave_req, _ZDO.Mgmt_Permit_Joining_req):
            reply = [status]
        elif command == _ZDO.Node_Desc_req:
            reply = [status, device.nwk, device.node_desc]
        elif command == _ZDO.Active_EP_req:
            reply = [status, device.nwk, list(self._specs[device.ieee].endpoints)]
        elif command == _ZDO.Simple_Desc_req:
            reply = self._simple_descriptor(device, int(args[1]))
        elif command in (_ZDO.IEEE_addr_req, _ZDO.NWK_addr_req):
            reply = [status, device.ieee, device.nwk, 0, 0, []]
        elif command == _ZDO.Mgmt_Lqi_req:
            neighbors = self._neighbors(device)
            start = int(args[0])
            reply = [
                status,
                zdo_t.Neighbors(
                    Entries=len(neighbors),
                    StartIndex=start,
                    NeighborTableList=neighbors[start:],
                ),
            ]
        elif command == _ZDO.Mgmt_Rtg_req:
            reply = [
                status,
                zdo_t.Routes(Entries=0, StartIndex=int(args[0]), RoutingTableList=[]),
            ]
        else:
            raise zigpy.exceptions.DeliveryError(
                f"{device} does not answer ZDO {command!r}"
            )
        response = _ZDO(command | 0x8000)
        _, schema = zdo_t.CLUSTERS[response]
        data = t.uint8_t(hdr.tsn).serialize() + t.serialize(reply, schema)
        return [
            self._packet_from(
                device,
                src_ep=zigpy.zdo.ZDO_ENDPOINT,
                dst_ep=zigpy.zdo.ZDO_ENDPOINT,
                profile=0x0000,
                cluster_id=response,
                tsn=hdr.tsn,
                data=data,
            )
        ]

    def _bind(
        self, device: zigpy.device.Device, bind: bool, args: list[Any]
    ) -> zdo_t.Status:
        """Keep or drop the binding a Bind or Unbind request names."""
        binding = (int(args[1]), int(args[2]), repr(args[3]))
        bindings = self._bindings[device.ieee]
        if bind:
            bindings.add(binding)
        elif binding in bindings:
            bindings.discard(binding)
        else:
            return zdo_t.Status.NO_ENTRY
        return zdo_t.Status.SUCCESS

    def _simple_descriptor(
        self, device: zigpy.device.Device, endpoint_id: int
    ) -> list[Any]:
        spec = self._specs[device.ieee].endpoints.get(endpoint_id)
        if spec is None:
            return [zdo_t.Status.NOT_ACTIVE, device.nwk, None]
        descriptor = zdo_t.SizePrefixedSimpleDescriptor(
            endpoint=endpoint_id,
            profile=spec.profile,
            device_type=spec.device_type,
            device_version=1,
            input_clusters=list(spec.inputs),
            output_clusters=list(spec.outputs),
        )
        return [zdo_t.Status.SUCCESS, device.nwk, descriptor]

    def _neighbors(self, device: zigpy.device.Device) -> list[zdo_t.Neighbor]:
        """Every other device is heard directly: a one-hop mesh."""
        neighbors = []
        for other in self.devices.values():
            if other is device or other.ieee not in self._specs:
                continue
            desc = other.node_desc
            if desc.is_coordinator:
                device_type, relationship = zdo_t.Neighbor.DeviceType.Coordinator, 0
            elif desc.is_router:
                device_type = zdo_t.Neighbor.DeviceType.Router
                relationship = 1 if device.node_desc.is_coordinator else 2
            else:
                device_type, relationship = zdo_t.Neighbor.DeviceType.EndDevice, 1
            neighbors.append(
                zdo_t.Neighbor(
                    extended_pan_id=self.state.network_info.extended_pan_id,
                    ieee=other.ieee,
                    nwk=other.nwk,
                    device_type=device_type,
                    rx_on_when_idle=zdo_t.Neighbor.RxOnWhenIdle.On,
                    relationship=zdo_t.Neighbor.Relationship(relationship),
                    reserved1=0,
                    permit_joining=zdo_t.Neighbor.PermitJoins.NotAccepting,
                    reserved2=0,
                    depth=0 if desc.is_coordinator else 1,
                    lqi=min(self._specs[other.ieee].lqi, self._specs[device.ieee].lqi)
                    if not desc.is_coordinator
                    else self._specs[device.ieee].lqi,
                )
            )
        return neighbors

    # ZCL

    def _zcl_reply(
        self, device: zigpy.device.Device, packet: t.ZigbeePacket
    ) -> list[t.ZigbeePacket]:
        endpoint_id = int(packet.dst_ep)
        endpoint = device.endpoints.get(endpoint_id)
        if endpoint is None:
            raise zigpy.exceptions.DeliveryError(
                f"{device} has no endpoint {endpoint_id}"
            )
        cluster = endpoint.in_clusters.get(
            packet.cluster_id
        ) or endpoint.out_clusters.get(packet.cluster_id)
        if cluster is None:
            header = foundation.ZCLHeader.deserialize(packet.data.serialize())[0]
            return [
                self._zcl_packet(
                    device,
                    packet,
                    header,
                    _GENERAL.Default_Response,
                    False,
                    foundation.DefaultResponse(
                        command_id=header.command_id,
                        status=foundation.Status.UNSUPPORTED_CLUSTER,
                    ).serialize(),
                )
            ]
        header, request = cluster.deserialize(packet.data.serialize())
        key = (device.ieee, endpoint_id, int(packet.cluster_id))
        answer = self._answer(cluster, key, header, request)
        if answer is None:
            return []
        command_id, is_cluster, payload, changed = answer
        replies = [
            self._zcl_packet(device, packet, header, command_id, is_cluster, payload)
        ]
        return replies + self._change_reports(device, endpoint_id, cluster, changed)

    def _change_reports(
        self,
        device: zigpy.device.Device,
        endpoint_id: int,
        cluster: Any,
        changed: dict[Any, Any],
    ) -> list[t.ZigbeePacket]:
        """Reports for what a command changed: its own cluster's attributes, then OnOff."""
        attributes = {k: v for k, v in changed.items() if k != "on_off"}
        reports = []
        if attributes:
            reports.append(self._report(device, endpoint_id, cluster, attributes))
        on_off_cluster = device.endpoints[endpoint_id].in_clusters.get(OnOff.cluster_id)
        if changed.get("on_off") is not None and on_off_cluster is not None:
            reports.append(
                self._report(
                    device, endpoint_id, on_off_cluster, {0x0000: changed["on_off"]}
                )
            )
        return reports

    def _zcl_packet(
        self,
        device: zigpy.device.Device,
        packet: t.ZigbeePacket,
        header: foundation.ZCLHeader,
        command_id: int,
        is_cluster: bool,
        payload: bytes,
    ) -> t.ZigbeePacket:
        make = (
            foundation.ZCLHeader.cluster if is_cluster else foundation.ZCLHeader.general
        )
        reply_header = make(
            header.tsn, command_id, direction=header.frame_control.direction.flip()
        )
        return self._packet_from(
            device,
            src_ep=int(packet.dst_ep),
            dst_ep=int(packet.src_ep),
            profile=int(packet.profile_id),
            cluster_id=int(packet.cluster_id),
            tsn=header.tsn,
            data=reply_header.serialize() + payload,
        )

    def _report(
        self,
        device: zigpy.device.Device,
        endpoint_id: int,
        cluster: Any,
        changed: dict[int, Any],
    ) -> t.ZigbeePacket:
        """The device reporting attributes a command changed, as reporting does."""
        tsn = next(self._report_tsn) % 256
        header = foundation.ZCLHeader.general(
            tsn,
            _GENERAL.Report_Attributes,
            direction=foundation.Direction.Server_to_Client,
        )
        payload = b"".join(
            foundation.Attribute(
                attrid=t.uint16_t(attrid),
                value=self._type_value(cluster, attrid, value),
            ).serialize()
            for attrid, value in changed.items()
        )
        return self._packet_from(
            device,
            src_ep=endpoint_id,
            dst_ep=1,
            profile=zha_profile.PROFILE_ID,
            cluster_id=cluster.cluster_id,
            tsn=tsn,
            data=header.serialize() + payload,
        )

    @staticmethod
    def _type_value(cluster: Any, attrid: int, value: Any) -> foundation.TypeValue:
        attr = cluster.attributes[attrid]
        return foundation.TypeValue(type=attr.zcl_type, value=attr.type(value))

    def _answer(
        self,
        cluster: Any,
        key: tuple[t.EUI64, int, int],
        header: foundation.ZCLHeader,
        request: Any,
    ) -> tuple[int, bool, bytes, dict[int, Any]] | None:
        """Command id, cluster-specific, payload, attributes changed; None: no reply."""
        store = self._attributes.setdefault(key, {})
        if header.frame_control.is_cluster:
            return self._cluster_command(cluster, key, store, header, request)
        command = header.command_id
        if command == _GENERAL.Read_Attributes:
            records = [self._read(cluster, store, a) for a in request.attribute_ids]
            payload = foundation.ReadAttributesResponse(status_records=records)
            return _GENERAL.Read_Attributes_rsp, False, payload.serialize(), {}
        if command in (_GENERAL.Write_Attributes, _GENERAL.Write_Attributes_Undivided):
            failed = self._write(cluster, store, request.attributes)
            records = failed or [
                foundation.WriteAttributesStatusRecord(status=_SUCCESS)
            ]
            payload = foundation.WriteAttributesResponseSchema(status_records=records)
            return _GENERAL.Write_Attributes_rsp, False, payload.serialize(), {}
        if command == _GENERAL.Write_Attributes_No_Response:
            self._write(cluster, store, request.attributes)
            return None
        if command == _GENERAL.Configure_Reporting:
            record = foundation.ConfigureReportingResponseRecord(status=_SUCCESS)
            payload = foundation.ConfigureReportingResponse([record]).serialize()
            return _GENERAL.Configure_Reporting_rsp, False, payload, {}
        if command in (_GENERAL.Default_Response, _GENERAL.Report_Attributes):
            return None
        payload = foundation.DefaultResponse(
            command_id=command, status=foundation.Status.UNSUP_GENERAL_COMMAND
        )
        return _GENERAL.Default_Response, False, payload.serialize(), {}

    def _read(
        self, cluster: Any, store: dict[int, Any], attrid: int
    ) -> foundation.ReadAttributeRecord:
        if attrid not in store or attrid not in cluster.attributes:
            return foundation.ReadAttributeRecord(
                attrid=t.uint16_t(attrid),
                status=foundation.Status.UNSUPPORTED_ATTRIBUTE,
            )
        return foundation.ReadAttributeRecord(
            attrid=t.uint16_t(attrid),
            status=_SUCCESS,
            value=self._type_value(cluster, attrid, store[attrid]),
        )

    @staticmethod
    def _write(
        cluster: Any, store: dict[int, Any], attributes: list[foundation.Attribute]
    ) -> list[foundation.WriteAttributesStatusRecord]:
        failed = []
        for record in attributes:
            attr = cluster.attributes.get(record.attrid)
            if attr is None or record.attrid not in store:
                status = foundation.Status.UNSUPPORTED_ATTRIBUTE
            elif foundation.ZCLAttributeAccess.Write not in attr.access:
                status = foundation.Status.READ_ONLY
            else:
                store[record.attrid] = record.value.value
                continue
            failed.append(
                foundation.WriteAttributesStatusRecord(
                    status=status, attrid=record.attrid
                )
            )
        return failed

    def _cluster_command(
        self,
        cluster: Any,
        key: tuple[t.EUI64, int, int],
        store: dict[int, Any],
        header: foundation.ZCLHeader,
        request: Any,
    ) -> tuple[int, bool, bytes, dict[int, Any]]:
        cluster_id = cluster.cluster_id
        if cluster_id == Groups.cluster_id:
            return self._groups_command((key[0], key[1]), header, request)
        changed: dict[int, Any] = {}
        if cluster_id == OnOff.cluster_id:
            changed = _on_off(store, header.command_id)
        elif cluster_id == LevelControl.cluster_id:
            changed = _level(store, header.command_id, request)
            if "on_off" in changed:
                on_off_key = (key[0], key[1], OnOff.cluster_id)
                self._attributes.setdefault(on_off_key, {})[0x0000] = changed["on_off"]
        elif cluster_id not in (Identify.cluster_id, Basic.cluster_id):
            status = foundation.Status.UNSUP_CLUSTER_COMMAND
            payload = foundation.DefaultResponse(
                command_id=header.command_id, status=status
            )
            return _GENERAL.Default_Response, False, payload.serialize(), {}
        payload = foundation.DefaultResponse(
            command_id=header.command_id, status=_SUCCESS
        )
        return _GENERAL.Default_Response, False, payload.serialize(), changed

    def _groups_command(
        self,
        member: tuple[t.EUI64, int],
        header: foundation.ZCLHeader,
        request: Any,
    ) -> tuple[int, bool, bytes, dict[int, Any]]:
        groups = self._memberships.setdefault(member, {})
        responses = Groups.ClientCommandDefs
        name = request.command.name
        if name in ("add", "add_if_identifying"):
            groups[int(request.group_id)] = str(request.group_name)
            if name == "add_if_identifying":
                payload = foundation.DefaultResponse(
                    command_id=header.command_id, status=_SUCCESS
                )
                return _GENERAL.Default_Response, False, payload.serialize(), {}
            rsp = responses.add_response
            payload = rsp.schema(status=_SUCCESS, group_id=request.group_id)
        elif name == "view":
            rsp = responses.view_response
            known = int(request.group_id) in groups
            payload = rsp.schema(
                status=_SUCCESS if known else foundation.Status.NOT_FOUND,
                group_id=request.group_id,
                group_name=groups.get(int(request.group_id), ""),
            )
        elif name == "get_membership":
            rsp = responses.get_membership_response
            asked = {int(g) for g in request.groups}
            payload = rsp.schema(
                capacity=0xFE - len(groups),
                groups=[t.Group(g) for g in groups if not asked or g in asked],
            )
        elif name == "remove":
            rsp = responses.remove_response
            known = groups.pop(int(request.group_id), None) is not None
            payload = rsp.schema(
                status=_SUCCESS if known else foundation.Status.NOT_FOUND,
                group_id=request.group_id,
            )
        else:  # remove_all
            groups.clear()
            payload = foundation.DefaultResponse(
                command_id=header.command_id, status=_SUCCESS
            )
            return _GENERAL.Default_Response, False, payload.serialize(), {}
        return rsp.id, True, payload.serialize(), {}

    def _groupcast(self, packet: t.ZigbeePacket) -> None:
        """A group command reaches each member endpoint; members report, no reply."""
        group_id = int(packet.dst.address)
        loop = asyncio.get_running_loop()
        for (ieee, endpoint_id), groups in self._memberships.items():
            if group_id not in groups or ieee not in self.devices:
                continue
            device = self.devices[ieee]
            cluster = device.endpoints[endpoint_id].in_clusters.get(packet.cluster_id)
            if cluster is None:
                continue
            header, request = cluster.deserialize(packet.data.serialize())
            answer = self._answer(
                cluster, (ieee, endpoint_id, int(packet.cluster_id)), header, request
            )
            if answer is None:
                continue
            for report in self._change_reports(device, endpoint_id, cluster, answer[3]):
                loop.call_soon(self.packet_received, report)


def _on_off(store: dict[int, Any], command_id: int) -> dict[int, Any]:
    on = bool(store.get(0x0000))
    if command_id in (0x00, 0x40):  # off, off_with_effect
        on = False
    elif command_id in (0x01, 0x41, 0x42):  # on, on_with_recall..., on_with_timed_off
        on = True
    elif command_id == 0x02:  # toggle
        on = not on
    else:
        return {}
    store[0x0000] = on
    return {0x0000: on}


def _level(store: dict[int, Any], command_id: int, request: Any) -> dict[int, Any]:
    level = int(store.get(0x0000, 254))
    low, high = int(store.get(0x0002, 1)), int(store.get(0x0003, 254))
    if command_id in (0x00, 0x04):  # move_to_level(_with_on_off)
        level = int(request.level)
    elif command_id in (0x01, 0x05):  # move(_with_on_off): to the end at once
        level = high if int(request.move_mode) == 0 else low
    elif command_id in (0x02, 0x06):  # step(_with_on_off)
        step = int(request.step_size)
        level = level + step if int(request.step_mode) == 0 else level - step
    else:
        return {}
    level = max(low, min(high, level))
    store[0x0000] = level
    changed: dict[int, Any] = {0x0000: level}
    if command_id >= 0x04:  # the with-on/off variants: off at the minimum level
        changed["on_off"] = level > low
    return changed


def install() -> None:
    """Hand ZHA the emulated radio where bellows would open the emulated path."""
    cls = bellows_app.ControllerApplication
    if "_zha_emulated_original" in cls.__dict__:
        return
    original = cls.__dict__.get("new")
    bellows_new = cls.new

    async def new(
        klass: type, config: dict[str, Any], *args: Any, **kwargs: Any
    ) -> ControllerApplication:
        if config[zconf.CONF_DEVICE][zconf.CONF_DEVICE_PATH] == DEVICE_PATH:
            _LOGGER.debug("Starting the emulated Zigbee network")
            return await EmulatedRadio.new(config, *args, **kwargs)
        return await bellows_new(config, *args, **kwargs)

    cls._zha_emulated_original = original
    cls.new = classmethod(new)


def uninstall() -> None:
    """Give bellows its own ``new`` back."""
    cls = bellows_app.ControllerApplication
    if "_zha_emulated_original" not in cls.__dict__:
        return
    original = cls.__dict__["_zha_emulated_original"]
    del cls._zha_emulated_original
    if original is None:
        del cls.new
    else:
        cls.new = original

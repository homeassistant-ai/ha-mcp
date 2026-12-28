#!/usr/bin/env python3
"""Fake OpenThread Border Router REST API (standard library only).

Emulates the ot-br-posix REST endpoints that python-otbr-api 3.1.0 calls, so
Home Assistant's `otbr` integration can be set up without a Thread radio.
Behaviour follows ot-br-posix src/rest/rest_web_server.cpp and OpenThread's
dataset handling. State lives in memory only.

Env: OTBR_FAKE_DATASET=1 starts with a fixed active dataset (the app option
`dataset: true` in /data/options.json does the same).
"""

import ipaddress
import json
import os
import random
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TypeGuard

# An operational dataset: MeshCoP TLV type -> value.
Tlvs = dict[int, bytes]

PORT = 8081
API_VERSION = "0.6.0"
COPROCESSOR_VERSION = "OPENTHREAD/otbr-fake; EMULATED; Dec  3 2026 00:00:00"
DEFAULT_BA_ID = bytes.fromhex("4F5442522D46414B452D42412D494421")  # "OTBR-FAKE-BA-ID!"
EXT_ADDRESS = bytes.fromhex("0A1B2C3D4E5F6071")
# A fixed, valid active dataset: channel 15, PAN 0x7A1C, name "ha-fake-7a1c".
FIXED_DATASET = bytes.fromhex(
    "0E080000000000010000"  # active timestamp, seconds=1
    "000300000F"  # channel 15
    "35060004001FFFE0"  # channel mask 11-26
    "02081F2E3D4C5B6A7988"  # extended PAN id
    "0708FD7A1C005E112B00"  # mesh-local prefix
    "05109B3F0C7D21E4A85617F0C2D93B6E4A18"  # network key
    "030C68612D66616B652D37613163"  # network name
    "01027A1C"  # PAN id
    "0410C4E1A9375B20F86D1E3C7A9B05D2F468"  # PSKc
    "0C0402A0F7F8"  # security policy (OpenThread default)
)

# MeshCoP TLV types
T_CHANNEL, T_PANID, T_EXTPANID, T_NETWORKNAME, T_PSKC, T_NETWORKKEY = 0, 1, 2, 3, 4, 5
T_MESHLOCALPREFIX, T_SECURITYPOLICY, T_ACTIVETS, T_PENDINGTS, T_DELAY = (
    7,
    12,
    14,
    51,
    52,
)
T_CHANNELMASK = 53
TLV_ORDER = [
    T_ACTIVETS,
    T_PENDINGTS,
    T_DELAY,
    T_CHANNEL,
    T_CHANNELMASK,
    T_EXTPANID,
    T_MESHLOCALPREFIX,
    T_NETWORKKEY,
    T_NETWORKNAME,
    T_PANID,
    T_PSKC,
    T_SECURITYPOLICY,
]
FIXED_LEN = {
    T_CHANNEL: 3,
    T_PANID: 2,
    T_EXTPANID: 8,
    T_PSKC: 16,
    T_NETWORKKEY: 16,
    T_MESHLOCALPREFIX: 8,
    T_ACTIVETS: 8,
    T_PENDINGTS: 8,
    T_DELAY: 4,
}

DELAY_MIN_MS = 30000  # OPENTHREAD_CONFIG_TMF_PENDING_DATASET_MINIMUM_DELAY
DELAY_DEFAULT_MS = 300000  # used when a pending dataset changes the network key
DELAY_MAX_MS = 72 * 3600 * 1000


class RestError(Exception):
    def __init__(self, status: int, detail: str | None = None) -> None:
        super().__init__(status)
        self.status, self.detail = status, detail


# ---- TLV codec --------------------------------------------------------------


def parse_tlvs(data: bytes) -> Tlvs:
    """bytes -> {type: value}; raises ValueError on a malformed dataset."""
    tlvs: Tlvs = {}
    i = 0
    while i < len(data):
        if i + 2 > len(data):
            raise ValueError("truncated TLV header")
        t, ln = data[i], data[i + 1]
        if ln == 0xFF:
            raise ValueError("extended TLVs not supported")
        val = data[i + 2 : i + 2 + ln]
        if len(val) != ln:
            raise ValueError("truncated TLV value")
        if t in FIXED_LEN and ln < FIXED_LEN[t]:
            raise ValueError(f"TLV {t} too short")
        if t == T_NETWORKNAME and ln > 16:
            raise ValueError("network name too long")
        if t in tlvs:  # OpenThread Dataset::ValidateTlvs
            raise ValueError(f"duplicate TLV {t}")
        tlvs[t] = val
        i += 2 + ln
    return tlvs


def encode_tlvs(tlvs: Tlvs) -> bytes:
    order = [t for t in TLV_ORDER if t in tlvs] + [
        t for t in tlvs if t not in TLV_ORDER
    ]
    return b"".join(bytes([t, len(tlvs[t])]) + tlvs[t] for t in order)


def ts_decode(v: bytes) -> dict[str, Any]:
    secs = int.from_bytes(v[:6], "big")
    low = int.from_bytes(v[6:8], "big")
    return {"seconds": secs, "ticks": low >> 1, "authoritative": bool(low & 1)}


def ts_encode(ts: Mapping[str, Any]) -> bytes:
    low = ((int(ts.get("ticks") or 0) & 0x7FFF) << 1) | (
        1 if ts.get("authoritative") else 0
    )
    return (int(ts.get("seconds") or 0) & 0xFFFFFFFFFFFF).to_bytes(
        6, "big"
    ) + low.to_bytes(2, "big")


def ts_key(v: bytes) -> tuple[int, int, bool]:
    d = ts_decode(v)
    return (d["seconds"], d["ticks"], d["authoritative"])


def policy_decode(v: bytes) -> dict[str, Any]:
    f0 = v[2] if len(v) > 2 else 0xF7
    f1 = v[3] if len(v) > 3 else None
    return {
        "rotationTime": int.from_bytes(v[:2], "big"),
        "obtainNetworkKey": bool(f0 & 0x80),
        "nativeCommissioning": bool(f0 & 0x40),
        "routers": bool(f0 & 0x20),
        "externalCommissioning": bool(f0 & 0x10),
        "commercialCommissioning": not f0 & 0x04,
        "autonomousEnrollment": not f0 & 0x02,
        "networkKeyProvisioning": not f0 & 0x01,
        "tobleLink": True if f1 is None else bool(f1 & 0x80),
        "nonCcmRouters": False if f1 is None else not f1 & 0x40,
    }


def policy_encode(p: Mapping[str, Any]) -> bytes:
    # ot-br-posix Json2SecurityPolicy: a missing flag reads as false.
    f0 = (
        (0x80 if p.get("obtainNetworkKey") is True else 0)
        | (0x40 if p.get("nativeCommissioning") is True else 0)
        | (0x20 if p.get("routers") is True else 0)
        | (0x10 if p.get("externalCommissioning") is True else 0)
        | (0 if p.get("commercialCommissioning") is True else 0x04)
        | (0 if p.get("autonomousEnrollment") is True else 0x02)
        | (0 if p.get("networkKeyProvisioning") is True else 0x01)
    )
    f1 = (
        (0x80 if p.get("tobleLink") is True else 0)
        | (0 if p.get("nonCcmRouters") is True else 0x40)
        | 0x38
    )
    rot = p.get("rotationTime")
    rot = int(rot) if _is_num(rot) else 0
    return (rot & 0xFFFF).to_bytes(2, "big") + bytes([f0, f1])


def mask_decode(v: bytes) -> int:
    """Channel Mask TLV -> otChannelMask (bit n = channel n), page 0 only."""
    i, mask = 0, 0
    while i + 2 <= len(v):
        page, ln = v[i], v[i + 1]
        if page == 0 and ln == 4:
            m = int.from_bytes(v[i + 2 : i + 6], "big")
            mask |= sum(1 << n for n in range(32) if m & (1 << (31 - n)))
        i += 2 + ln
    return mask


def mask_encode(mask: int) -> bytes:
    m = sum(1 << (31 - n) for n in range(32) if mask & (1 << n))
    return bytes([0, 4]) + m.to_bytes(4, "big")


def hexu(b: bytes) -> str:
    return b.hex().upper()


def _mesh_local_prefix(value: bytes) -> str:
    addr = ipaddress.IPv6Address(value[:8] + bytes(8))
    return f"{addr.compressed}/64"


def _network_name_valid(v: bytes) -> bool:
    try:
        v.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return 1 <= len(v) <= 16


# OpenThread Dataset::IsTlvValid, value checks (the lengths are checked on parse).
_TLV_VALID: dict[int, Callable[[bytes], bool]] = {
    T_PANID: lambda v: v[:2] != b"\xff\xff",
    T_EXTPANID: lambda v: v[:8] not in (bytes(8), b"\xff" * 8),
    T_MESHLOCALPREFIX: lambda v: v[0] == 0xFD,  # a locally assigned ULA prefix
    T_CHANNEL: lambda v: v[0] == 0 and 11 <= int.from_bytes(v[1:3], "big") <= 26,
    T_NETWORKNAME: _network_name_valid,
    T_SECURITYPOLICY: lambda v: len(v) >= 3,
    T_CHANNELMASK: lambda v: mask_decode(v) != 0,
}


def validate(tlvs: Tlvs) -> None:
    """Raise ValueError for a dataset OpenThread would not store."""
    for t, v in tlvs.items():
        check = _TLV_VALID.get(t)
        if check is not None and not check(v):
            raise ValueError(f"invalid TLV {t}")


_ACTIVE_JSON: tuple[tuple[int, str, Callable[[bytes], Any]], ...] = (
    (T_ACTIVETS, "activeTimestamp", ts_decode),
    (T_NETWORKKEY, "networkKey", hexu),
    (T_NETWORKNAME, "networkName", lambda v: v.decode("utf-8", "replace")),
    (T_EXTPANID, "extPanId", hexu),
    (T_MESHLOCALPREFIX, "meshLocalPrefix", _mesh_local_prefix),
    (T_PANID, "panId", lambda v: int.from_bytes(v[:2], "big")),
    (T_CHANNEL, "channel", lambda v: int.from_bytes(v[1:3], "big")),
    (T_PSKC, "pskc", hexu),
    (T_SECURITYPOLICY, "securityPolicy", policy_decode),
    (T_CHANNELMASK, "channelMask", mask_decode),
)


def active_json(tlvs: Tlvs) -> dict[str, Any]:
    """ot-br-posix ActiveDataset2Json."""
    return {key: decode(tlvs[tlv]) for tlv, key, decode in _ACTIVE_JSON if tlv in tlvs}


def _next_pending_timestamp(base: Tlvs) -> bytes:
    """OpenThread GeneratePendingTimestamp: now, or one second past the stored one."""
    now = time.time()
    secs, ticks = int(now) & 0xFFFFFFFFFFFF, int((now % 1) * 32768) & 0x7FFF
    if T_PENDINGTS in base:
        b = ts_decode(base[T_PENDINGTS])
        if (secs, ticks) <= (b["seconds"], b["ticks"]):
            secs, ticks = b["seconds"] + 1, 0
    return ts_encode({"seconds": secs, "ticks": ticks})


def _is_num(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _hex_field(v: str, size: int) -> bytes:
    b = bytes.fromhex(v)
    if len(b) != size:
        raise ValueError
    return b


def _network_name(v: str) -> bytes:
    b = v.encode()
    if len(b) > 16:
        raise ValueError
    return b


def _mesh_local_prefix_bytes(v: str) -> bytes:
    return ipaddress.IPv6Address(v.split("/", maxsplit=1)[0]).packed[:8]


def json_to_active_update(obj: object) -> Tlvs:
    """ot-br-posix JsonActiveDataset2Dataset: the TLVs a JSON update sets.

    A null or absent field leaves the stored value as it is (otDatasetUpdateTlvs).
    """
    if not isinstance(obj, dict):
        raise ValueError
    upd: Tlvs = {}

    def field(
        key: str,
        typ: int,
        conv: Callable[[Any], bytes],
        check: Callable[[Any], bool],
    ) -> None:
        v = obj.get(key)
        if v is None:
            return
        if check(v):
            upd[typ] = conv(v)
        elif key == "activeTimestamp":
            raise ValueError

    def is_str(v: object) -> bool:
        return isinstance(v, str)

    field("activeTimestamp", T_ACTIVETS, ts_encode, lambda v: isinstance(v, dict))
    field("networkKey", T_NETWORKKEY, lambda v: _hex_field(v, 16), is_str)
    field("networkName", T_NETWORKNAME, _network_name, is_str)
    field("extPanId", T_EXTPANID, lambda v: _hex_field(v, 8), is_str)
    field("meshLocalPrefix", T_MESHLOCALPREFIX, _mesh_local_prefix_bytes, is_str)
    field("panId", T_PANID, lambda v: (int(v) & 0xFFFF).to_bytes(2, "big"), _is_num)
    field(
        "channel",
        T_CHANNEL,
        lambda v: b"\x00" + (int(v) & 0xFFFF).to_bytes(2, "big"),
        _is_num,
    )
    field("pskc", T_PSKC, lambda v: _hex_field(v, 16), is_str)
    field(
        "securityPolicy", T_SECURITYPOLICY, policy_encode, lambda v: isinstance(v, dict)
    )
    field("channelMask", T_CHANNELMASK, lambda v: mask_encode(int(v)), _is_num)
    return upd


def random_network() -> Tlvs:
    """OpenThread Dataset::Info::GenerateRandom (channel 11-26)."""
    pan = random.randint(0, 0xFFFE)
    return {
        T_ACTIVETS: ts_encode({"seconds": 1}),
        T_CHANNEL: b"\x00" + random.randint(11, 26).to_bytes(2, "big"),
        T_CHANNELMASK: mask_encode(0x07FFF800),
        T_EXTPANID: os.urandom(8),
        T_MESHLOCALPREFIX: b"\xfd" + os.urandom(7),
        T_NETWORKKEY: os.urandom(16),
        T_NETWORKNAME: f"OpenThread-{pan:04x}".encode(),
        T_PANID: pan.to_bytes(2, "big"),
        T_PSKC: os.urandom(16),
        T_SECURITYPOLICY: bytes.fromhex("02A0F7F8"),
    }


def apply_update(base: Tlvs, upd: Tlvs) -> Tlvs:
    """otDatasetUpdateTlvs: the update's TLVs replace or add to the base's."""
    return {**base, **upd}


# ---- state ------------------------------------------------------------------


class State:
    def __init__(self, with_dataset: bool) -> None:
        self.lock = threading.RLock()
        self.ba_id = DEFAULT_BA_ID
        self.ext_address = EXT_ADDRESS
        self.active: Tlvs | None = parse_tlvs(FIXED_DATASET) if with_dataset else None
        self.pending: Tlvs | None = None  # the delay TLV holds the delay as set
        self.pending_deadline: float | None = None
        self.pending_timer: threading.Timer | None = None
        self.thread_enabled = False

    def role(self) -> str:
        if not self.thread_enabled:
            return "disabled"
        return "leader" if self.active else "detached"

    def cancel_pending(self) -> None:
        if self.pending_timer:
            self.pending_timer.cancel()
        self.pending = self.pending_deadline = self.pending_timer = None

    def pending_view(self) -> Tlvs | None:
        if self.pending is None or self.pending_deadline is None:
            return None
        tlvs = dict(self.pending)
        remaining = max(0, int((self.pending_deadline - time.monotonic()) * 1000))
        tlvs[T_DELAY] = remaining.to_bytes(4, "big")
        return tlvs

    def apply_pending(self, expected: Tlvs) -> None:
        with self.lock:
            if self.pending is not expected:
                return
            # OpenThread PendingDatasetManager::HandleDelayTimer
            new_active = {
                t: v for t, v in expected.items() if t not in (T_PENDINGTS, T_DELAY)
            }
            cur = self.active or {}
            replace = (
                T_ACTIVETS not in cur
                or ts_key(new_active[T_ACTIVETS]) > ts_key(cur[T_ACTIVETS])
                or new_active.get(T_NETWORKKEY) != cur.get(T_NETWORKKEY)
            )
            if replace:
                self.active = new_active
            self.pending = self.pending_deadline = self.pending_timer = None
            log(
                f"pending delay expired, {'applied' if replace else 'discarded'}: "
                f"channel {active_json(new_active).get('channel')}"
            )


def log(msg: str) -> None:
    print(f"[otbr_fake] {msg}", flush=True)


# ---- HTTP -------------------------------------------------------------------

ROUTES = {
    "/node": {"GET", "DELETE"},
    "/node/ba-id": {"GET"},
    "/node/state": {"GET", "PUT"},
    "/node/ext-address": {"GET"},
    "/node/dataset/active": {"GET", "PUT", "DELETE"},
    "/node/dataset/pending": {"GET", "PUT", "DELETE"},
    "/node/coprocessor/version": {"GET"},
    "/api/actions": {"GET"},
    "/.well-known/thread/br-rest": {"GET"},
}

REASONS = {
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    412: "Precondition Failed",
    500: "Internal Server Error",
    504: "Gateway Timeout",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "otbr-fake"
    state: State

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(
        self,
        status: int,
        body: str | bytes | None = None,
        ctype: str = "application/json",
    ) -> None:
        data = b""
        if body is not None and status != 204:
            data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        if status != 204:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if data:
            self.wfile.write(data)
        log(f"{self.command} {self.path} -> {status}")

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj))

    def _error(self, status: int, detail: str | None = None) -> None:
        body: dict[str, Any] = {"title": REASONS.get(status, ""), "status": status}
        if detail is not None:
            body["detail"] = detail
        self._json(status, body)

    def _body(self) -> str:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "replace") if n else ""

    def _dispatch(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        body = self._body()
        methods = ROUTES.get(path)
        if methods is None:
            self._error(404)
            return
        if self.command == "OPTIONS":
            self.send_response(204)
            self.send_header("Allow", ", ".join(sorted(methods)) + ", OPTIONS")
            self.end_headers()
            log(f"OPTIONS {self.path} -> 204")
            return
        if self.command not in methods:
            self._error(405)
            return
        try:
            with self.state.lock:
                getattr(
                    self,
                    "h_"
                    + path.strip("/")
                    .replace("/", "_")
                    .replace("-", "_")
                    .replace(".", "_"),
                )(body)
        except RestError as err:
            self._error(err.status, err.detail)

    do_GET = do_PUT = do_POST = do_DELETE = do_OPTIONS = _dispatch

    def _wants_text(self) -> bool:
        return (self.headers.get("Accept") or "").strip() == "text/plain"

    def _is_text(self) -> bool:
        return (self.headers.get("Content-Type") or "").split(";")[
            0
        ].strip() == "text/plain"

    # /api/actions answers 200: python-otbr-api then speaks camelCase.
    def h_api_actions(self, _: str) -> None:
        self._send(
            200,
            json.dumps({"data": [], "meta": {"collection": {"offset": 0, "total": 0}}}),
            "application/vnd.api+json",
        )

    def h__well_known_thread_br_rest(self, _: str) -> None:
        self._json(200, {"api": {"version": API_VERSION, "base": "/api/"}})

    def h_node(self, _: str) -> None:
        st = self.state
        if self.command == "DELETE":  # factory reset: otInstanceErasePersistentInfo
            st.cancel_pending()
            st.active = None
            st.thread_enabled = False
            st.ba_id = os.urandom(16)  # the border agent id lives in erased settings
            log(f"factory reset, new border agent id {hexu(st.ba_id)}")
            self._send(200)
            return
        ds = st.active or {}
        j = active_json(ds)
        self._json(
            200,
            {
                "baId": hexu(st.ba_id),
                "state": st.role(),
                "routerCount": 1 if st.role() == "leader" else 0,
                "extAddress": hexu(st.ext_address),
                "networkName": j.get("networkName", ""),
                "extPanId": j.get("extPanId", "0" * 16),
            },
        )

    def h_node_ba_id(self, _: str) -> None:
        self._json(200, hexu(self.state.ba_id))

    def h_node_ext_address(self, _: str) -> None:
        self._json(200, hexu(self.state.ext_address))

    def h_node_coprocessor_version(self, _: str) -> None:
        self._json(200, COPROCESSOR_VERSION)

    def h_node_state(self, body: str) -> None:
        st = self.state
        if self.command == "GET":
            self._json(200, st.role())
            return
        try:
            want = json.loads(body)
        except ValueError:
            raise RestError(400) from None
        if want == "enable":
            st.thread_enabled = True
        elif want == "disable":
            st.thread_enabled = False
        else:
            raise RestError(400)
        log(f"thread state -> {st.role()}")
        self._send(200)

    def _if_none_match(self) -> bool:
        inm = (self.headers.get("If-None-Match") or "").strip(" \t")
        if inm and inm != "*":
            raise RestError(400)
        return inm == "*"

    def _get_dataset(
        self, tlvs: Tlvs | None, to_json: Callable[[Tlvs], object]
    ) -> None:
        if tlvs is None:
            self._send(204)
            return
        if self._wants_text():
            self._send(200, hexu(encode_tlvs(tlvs)), "text/plain")
            return
        self._json(200, to_json(tlvs))

    def _tlv_update(self, body: str) -> Tlvs | None:
        """The TLVs of a text/plain body, or None for a JSON one."""
        if not self._is_text():
            return None
        try:
            raw = bytes.fromhex(body.strip().strip('"'))
        except ValueError:
            raise RestError(400) from None
        try:
            return parse_tlvs(raw)
        except ValueError:
            raise RestError(500) from None

    @staticmethod
    def _json_body(body: str) -> object:
        try:
            return json.loads(body)
        except ValueError:
            raise RestError(400) from None

    def h_node_dataset_active(self, body: str) -> None:
        st = self.state
        if self.command == "GET":
            self._get_dataset(st.active, active_json)
            return
        if st.role() != "disabled":
            raise RestError(409)
        if self.command == "DELETE":
            st.cancel_pending()
            st.active = None
            self._send(200)
            return
        only_if_absent = self._if_none_match()
        if only_if_absent and st.active is not None:
            raise RestError(412)
        created = st.active is None
        base = random_network() if st.active is None else st.active
        upd = self._tlv_update(body)
        if upd is None:
            try:
                upd = json_to_active_update(self._json_body(body))
            except ValueError, TypeError, OverflowError:
                raise RestError(400) from None
        candidate = apply_update(base, upd)
        try:
            validate(candidate)  # otDatasetSetActiveTlvs refuses it
        except ValueError:
            raise RestError(500) from None
        st.active = candidate
        log(
            f"active dataset {'created' if created else 'updated'}: {json.dumps(active_json(candidate))}"
        )
        self._send(201 if created else 200)

    def _pending_json(self, tlvs: Tlvs) -> dict[str, Any]:
        out: dict[str, Any] = {"activeDataset": active_json(tlvs)}
        if T_PENDINGTS in tlvs:
            out["pendingTimestamp"] = ts_decode(tlvs[T_PENDINGTS])
        if T_DELAY in tlvs:
            out["delay"] = int.from_bytes(tlvs[T_DELAY], "big")
        return out

    def _pending_update_from_json(self, obj: object, base: Tlvs) -> Tlvs:
        """The TLV update a JSON pending dataset asks for (ot-br-posix Json2PendingDataset)."""
        if not isinstance(obj, dict):
            raise RestError(400)
        ad = obj.get("activeDataset")
        try:
            if isinstance(ad, dict):
                upd = json_to_active_update(ad)
            elif isinstance(ad, str):
                upd = parse_tlvs(bytes.fromhex(ad))
            else:
                raise ValueError
            pts = obj.get("pendingTimestamp")
            if isinstance(pts, dict):
                upd[T_PENDINGTS] = ts_encode(pts)
            elif pts is not None:
                raise ValueError
            delay = obj.get("delay")
            if not _is_num(delay):
                raise ValueError
            upd[T_DELAY] = (int(delay) & 0xFFFFFFFF).to_bytes(4, "big")
        # A JSON number too large for a float converts to no integer.
        except ValueError, TypeError, OverflowError:
            raise RestError(400) from None
        if T_PENDINGTS not in upd:
            upd[T_PENDINGTS] = _next_pending_timestamp(base)
        return upd

    def _leader_accepts(self, merged: Tlvs) -> bool:
        """OpenThread DatasetManager::ProcessSetOrReplaceRequest; True on a key change."""
        st = self.state
        active = st.active or {}
        if T_ACTIVETS not in merged or T_PENDINGTS not in merged:
            raise RestError(409, "rejected by leader")
        try:
            validate(merged)
        except ValueError:
            raise RestError(409, "rejected by leader") from None
        if st.pending and ts_key(merged[T_PENDINGTS]) <= ts_key(
            st.pending[T_PENDINGTS]
        ):
            raise RestError(409, "rejected by leader")
        key_change = merged.get(T_NETWORKKEY) != active.get(T_NETWORKKEY)
        current = active.get(T_ACTIVETS)
        if (
            not key_change
            and current is not None
            and ts_key(merged[T_ACTIVETS]) <= ts_key(current)
        ):
            raise RestError(409, "rejected by leader")
        return key_change

    def h_node_dataset_pending(self, body: str) -> None:
        st = self.state
        if self.command == "GET":
            self._get_dataset(st.pending_view(), self._pending_json)
            return
        if self.command == "DELETE":
            if st.role() != "disabled":
                raise RestError(409)
            st.cancel_pending()
            self._send(200)
            return
        only_if_absent = self._if_none_match()
        # The pending dataset is registered with the leader: needs an attached node.
        if st.role() not in ("child", "router", "leader"):
            raise RestError(409)
        if only_if_absent and st.pending is not None:
            raise RestError(412)
        created = st.pending is None
        base = dict(st.pending or st.active or {})
        upd = self._tlv_update(body)
        if upd is None:
            upd = self._pending_update_from_json(self._json_body(body), base)
        merged = apply_update(base, upd)
        if T_DELAY not in merged:
            raise RestError(400)
        key_change = self._leader_accepts(merged)
        delay = min(int.from_bytes(merged[T_DELAY], "big"), DELAY_MAX_MS)
        delay = max(delay, DELAY_DEFAULT_MS if key_change else DELAY_MIN_MS)
        merged[T_DELAY] = delay.to_bytes(4, "big")
        st.cancel_pending()
        st.pending = merged
        st.pending_deadline = time.monotonic() + delay / 1000
        st.pending_timer = threading.Timer(
            delay / 1000, st.apply_pending, args=(merged,)
        )
        st.pending_timer.daemon = True
        st.pending_timer.start()
        log(
            f"pending dataset set: channel {active_json(merged).get('channel')}, delay {delay} ms"
        )
        self._send(201 if created else 200)


def main() -> None:
    with_dataset = os.environ.get("OTBR_FAKE_DATASET") == "1"
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            with_dataset = with_dataset or json.load(f).get("dataset") is True
    except OSError, ValueError:
        pass  # no options file outside an app: the environment decides alone
    Handler.state = State(with_dataset)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log(
        f"listening on 0.0.0.0:{PORT}, active dataset: {'fixed' if with_dataset else 'none'}, "
        f"border agent id {hexu(Handler.state.ba_id)}, extended address {hexu(EXT_ADDRESS)}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass  # stopped from a terminal


if __name__ == "__main__":
    main()

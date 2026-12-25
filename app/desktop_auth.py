"""Original Python implementation of Freecode Desktop OAuth Device Flow + RFC 9449 DPoP (ES256).

Interoperability protocol facts referenced from public documentation and 2951461586/FreeCode2API docs/protocol.md.
No code is copied from any unlicensed source.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from .config import settings

DEVICE_SCOPE = "openid profile email offline_access freecode:inference"
_PLATFORM_LABELS = {
    "win32": "Free Code on Windows",
    "darwin": "Free Code on macOS",
    "linux": "Free Code on Linux",
}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _stable_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _component_hash(kind: str, value: str) -> str:
    digest = hashlib.sha256(f"freecode:machine-component:v1:{kind}\0{value}".encode("utf-8")).digest()
    return _b64url(digest)


def generate_dpop_keypair_pem() -> str:
    """Generate an EC P-256 private key serialized as unencrypted PKCS8 PEM."""
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return pem.decode("ascii")


def _load_ec_key(private_key_pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("DPoP key must be an EC P-256 private key")
    return key


def public_jwk_from_pem(private_key_pem: str) -> dict[str, str]:
    pub = _load_ec_key(private_key_pem).public_key().public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url(pub.x.to_bytes(32, "big")),
        "y": _b64url(pub.y.to_bytes(32, "big")),
    }


def build_dpop_proof(
    private_key_pem: str,
    method: str,
    url: str,
    *,
    access_token: str | None = None,
    now: int | None = None,
) -> str:
    """Create an RFC 9449 ES256 DPoP JWT proof."""
    priv = _load_ec_key(private_key_pem)
    header = {
        "typ": "dpop+jwt",
        "alg": "ES256",
        "jwk": public_jwk_from_pem(private_key_pem),
    }
    payload: dict[str, Any] = {
        "htm": method.upper(),
        "htu": url,
        "iat": int(time.time() if now is None else now),
        "jti": str(uuid.uuid4()),
    }
    if access_token:
        ath = hashlib.sha256(access_token.encode("ascii")).digest()
        payload["ath"] = _b64url(ath)

    signing_input = f"{_b64url(_stable_json(header).encode('utf-8'))}.{_b64url(_stable_json(payload).encode('utf-8'))}".encode("ascii")
    der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input.decode('ascii')}.{_b64url(raw_sig)}"


def _random_mac() -> str:
    # Locally administered unicast MAC address
    octets = [0x02] + [secrets.randbelow(256) for _ in range(5)]
    return ":".join(f"{b:02x}" for b in octets)


def build_machine_identity_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Compute a deterministic strong/medium/weak machine-identity envelope from a normalized snapshot."""
    canonical = _stable_json(snapshot)
    fingerprint = _b64url(hashlib.sha256(f"freecode:machine-fingerprint:v1\0{canonical}".encode("utf-8")).digest())
    machine_id = str(snapshot.get("machineId") or "").strip()
    system = snapshot.get("system") or {}
    hw_uuid = str(system.get("uuid") or "").strip()
    hw_serial = str(system.get("serial") or "").strip()
    os_info = snapshot.get("os") or {}
    hostname = str(os_info.get("hostname") or "").strip()
    network = snapshot.get("network") or {}
    macs = [str(m).strip().lower() for m in (network.get("macAddresses") or []) if str(m).strip()]

    if machine_id or hw_uuid:
        quality = "strong"
    elif macs:
        quality = "medium"
    else:
        quality = "weak"

    components: dict[str, Any] = {}
    if machine_id:
        components["os_machine"] = _component_hash("os_machine", machine_id)
    if hw_uuid:
        components["hardware_uuid"] = _component_hash("hardware_uuid", hw_uuid)
    if hw_serial:
        components["hardware_serial"] = _component_hash("hardware_serial", hw_serial)
    if hostname:
        components["hostname"] = _component_hash("hostname", hostname)
    shape = "|".join(
        str(x)
        for x in (
            system.get("manufacturer") or "",
            system.get("model") or "",
            (snapshot.get("cpu") or {}).get("brand") or "",
            os_info.get("platform") or "",
            os_info.get("arch") or "",
        )
    )
    if shape.strip("|"):
        components["system_shape"] = _component_hash("system_shape", shape)
    if macs:
        components["mac"] = [_component_hash("mac", m) for m in sorted(set(macs))[:8]]

    return {
        "v": 1,
        "f": fingerprint,
        "q": quality,
        "c": components,
    }


def generate_synthetic_identity() -> tuple[str, str]:
    """Create a unique per-account (installation_id, machine_identity_b64) pair with quality=strong."""
    installation_id = "h1_" + hashlib.sha256(secrets.token_bytes(32)).hexdigest()
    machine_guid = str(uuid.uuid4())
    hw_uuid = str(uuid.uuid4()).upper()
    serial = f"FC-{secrets.token_hex(4).upper()}"
    hostname = f"WORKSTATION-{secrets.token_hex(3).upper()}"
    snapshot = {
        "cpu": {
            "brand": "AMD Ryzen 7 7840HS",
            "cores": 16,
            "manufacturer": "AMD",
            "physicalCores": 8,
        },
        "machineId": machine_guid,
        "network": {
            "interfaceCount": 1,
            "macAddresses": [_random_mac()],
        },
        "os": {
            "arch": settings.desktop_arch,
            "distro": "Windows 10.0.22631" if settings.desktop_platform == "win32" else settings.desktop_platform,
            "hostname": hostname,
            "platform": settings.desktop_platform,
        },
        "runtime": {
            "arch": settings.desktop_arch,
            "cpuCount": 16,
            "memoryBucketGiB": 16,
            "nodeVersion": "v22.14.0",
            "platform": settings.desktop_platform,
            "shell": "cmd.exe" if settings.desktop_platform == "win32" else "/bin/sh",
        },
        "system": {
            "manufacturer": "LENOVO",
            "model": "21K5CTO1WW",
            "serial": serial,
            "uuid": hw_uuid,
        },
    }
    envelope = build_machine_identity_from_snapshot(snapshot)
    b64 = _b64url(_stable_json(envelope).encode("utf-8"))
    return installation_id, b64


def desktop_client_headers(
    *,
    installation_id: str,
    machine_identity_b64: str,
    dpop_proof: str | None = None,
    access_token: str | None = None,
    surface: str | None = None,
    conversation_id: str | None = None,
    conversation_created_at: int | None = None,
    funded_catalog: bool = False,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "user-agent": f"FreeCode/{settings.desktop_client_version}",
        "x-freecode-version": settings.desktop_client_version,
        "x-freecode-platform": settings.desktop_platform,
        "x-freecode-architecture": settings.desktop_arch,
        "x-freecode-device-label": _PLATFORM_LABELS.get(settings.desktop_platform, "Free Code Desktop"),
        "x-freecode-timezone": settings.desktop_timezone,
        "x-freecode-installation": installation_id,
        "x-freecode-machine-identity": machine_identity_b64,
    }
    if access_token:
        headers["authorization"] = f"DPoP {access_token}"
    if dpop_proof:
        headers["dpop"] = dpop_proof
    if surface:
        headers["x-freecode-surface"] = surface
    if conversation_id:
        headers["x-freecode-conversation"] = conversation_id
    if conversation_created_at is not None:
        headers["x-freecode-conversation-created-at"] = str(int(conversation_created_at))
    if funded_catalog:
        headers["x-freecode-desktop-funded-catalog"] = "1"
    return headers


@dataclass
class PendingDeviceFlow:
    flow_id: str
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_at: float
    interval: int
    dpop_private_key_pem: str
    installation_id: str
    machine_identity_b64: str
    proxy: str | None = None
    created_at: float = field(default_factory=time.time)


class DeviceFlowManager:
    """In-memory store of active OAuth Device Flow authorizations."""

    def __init__(self) -> None:
        self._flows: dict[str, PendingDeviceFlow] = {}

    def _prune(self) -> None:
        now = time.time()
        expired = [fid for fid, f in self._flows.items() if f.expires_at < now - 60]
        for fid in expired:
            self._flows.pop(fid, None)

    def create(self, flow: PendingDeviceFlow) -> None:
        self._prune()
        self._flows[flow.flow_id] = flow

    def get(self, flow_id: str) -> PendingDeviceFlow | None:
        self._prune()
        return self._flows.get(flow_id)

    def remove(self, flow_id: str) -> None:
        self._flows.pop(flow_id, None)


device_flows = DeviceFlowManager()


async def start_device_flow(*, proxy: str | None = None) -> PendingDeviceFlow:
    url = f"{settings.freecode_auth_base}/api/auth/device/code"
    body = {
        "client_id": settings.desktop_client_id,
        "scope": DEVICE_SCOPE,
        "resource": settings.freecode_api_base,
    }
    async with httpx.AsyncClient(proxy=(proxy or None), timeout=20.0) as client:
        resp = await client.post(
            url,
            json=body,
            headers={"user-agent": f"FreeCode/{settings.desktop_client_version}"},
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"申请设备码失败 (HTTP {resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    device_code = str(data.get("device_code") or "").strip()
    user_code = str(data.get("user_code") or "").strip()
    if not device_code or not user_code:
        raise RuntimeError(f"上游未返回 device_code / user_code: {data}")
    ver_uri = str(data.get("verification_uri") or f"{settings.freecode_origin}/activate").strip()
    ver_complete = str(data.get("verification_uri_complete") or f"{ver_uri}?user_code={user_code}").strip()
    expires_in = int(data.get("expires_in") or 900)
    interval = max(2, int(data.get("interval") or 5))
    priv_pem = generate_dpop_keypair_pem()
    inst_id, mid_b64 = generate_synthetic_identity()
    flow = PendingDeviceFlow(
        flow_id=f"df_{secrets.token_hex(8)}",
        device_code=device_code,
        user_code=user_code,
        verification_uri=ver_uri,
        verification_uri_complete=ver_complete,
        expires_at=time.time() + expires_in,
        interval=interval,
        dpop_private_key_pem=priv_pem,
        installation_id=inst_id,
        machine_identity_b64=mid_b64,
        proxy=(proxy.strip() if proxy else None),
    )
    device_flows.create(flow)
    return flow


async def exchange_device_code(flow: PendingDeviceFlow) -> tuple[str, dict[str, Any]]:
    """Poll oauth2/token for device flow completion.

    Returns (status, payload) where status is "ok" | "pending" | "slow_down" | "expired" | "denied".
    """
    url = f"{settings.freecode_auth_base}/api/auth/oauth2/token"
    proof = build_dpop_proof(flow.dpop_private_key_pem, "POST", url)
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "device_code": flow.device_code,
        "client_id": settings.desktop_client_id,
    }
    headers = {
        "dpop": proof,
        "user-agent": f"FreeCode/{settings.desktop_client_version}",
        "content-type": "application/x-www-form-urlencoded",
    }
    async with httpx.AsyncClient(proxy=(flow.proxy or None), timeout=20.0) as client:
        resp = await client.post(url, data=form, headers=headers)
    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text[:300]}

    if resp.status_code == 200 and isinstance(data, dict) and data.get("access_token"):
        return "ok", data

    err_code = str((data or {}).get("error") or "").strip().lower()
    if err_code == "authorization_pending":
        return "pending", data
    if err_code == "slow_down":
        flow.interval = min(15, flow.interval + 2)
        return "slow_down", data
    if err_code in ("expired_token", "invalid_grant"):
        return "expired", data
    if err_code == "access_denied":
        return "denied", data
    raise RuntimeError(f"兑换令牌失败 (HTTP {resp.status_code}): {data}")


async def refresh_desktop_token(
    *,
    private_key_pem: str,
    refresh_token: str,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Exchange a rotating refresh_token for fresh access_token + refresh_token."""
    url = f"{settings.freecode_auth_base}/api/auth/oauth2/token"
    proof = build_dpop_proof(private_key_pem, "POST", url)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.desktop_client_id,
    }
    headers = {
        "dpop": proof,
        "user-agent": f"FreeCode/{settings.desktop_client_version}",
        "content-type": "application/x-www-form-urlencoded",
    }
    async with httpx.AsyncClient(proxy=(proxy or None), timeout=20.0) as client:
        resp = await client.post(url, data=form, headers=headers)
    try:
        data = resp.json()
    except Exception:
        data = {"error": resp.text[:300]}
    if resp.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
        err_msg = (data or {}).get("error_description") or (data or {}).get("error") or f"HTTP {resp.status_code}"
        raise RuntimeError(f"刷新 Desktop Token 失败: {err_msg}")
    return data

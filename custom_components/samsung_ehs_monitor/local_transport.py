"""Blocking CoAP/DTLS transport; callers serialize it in HA's executor.

Uses the supported smartthings-local API. Samsung EHS resource contracts and
certificate identity follow LocalThings and SmartThings-Local; see NOTICE.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from uuid import UUID

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from smartthings_local.errors import AuthenticationError, SmartThingsLocalError
from smartthings_local.protocol.dtls_probe import probe_dtls_ports
from smartthings_local.protocol.dtls_session import DtlsCoapSession
from smartthings_local.protocol.ocf_discovery import discover_ocf_secure_ports

from .api import SmartThingsAuthError, SmartThingsError
from .decoder import BINARY_ID

# Public Samsung service identity, not a user credential. This is the UUID
# shipped by SmartThings-Local's setup_cert.py (CLIENT_UUID). Keys are generated
# separately for each configured appliance and never downloaded or shared.
CLIENT_UUID = "ab0b0ac4-aae9-4958-a04d-8ec36fe1b2f9"
READ_HREFS = (
    "/information/vs/0", "/ehscycle/vs/0", "/energy/consumption/vs/0",
    "/power/vs/0", "/mode/vs/0", "/temperatures/indoor/vs/0",
    "/ehsfsv/vs/0", "/option/outgoing/vs/0", "/overview/vs/0",
)


def generate_credentials():
    """Mint a private client key and self-signed certificate entirely offline."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, f"uuid:{CLIENT_UUID}"),
        x509.NameAttribute(NameOID.COMMON_NAME, f"urn:uuid:{CLIENT_UUID}"),
    ])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5))
                   .not_valid_after(now + timedelta(days=3650)).sign(key, hashes.SHA256()))
    return (certificate.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode())


class LocalTransport:
    def __init__(self, data):
        self.host = data["local_host"]
        self.port = data.get("local_port", 0)
        self.certificate = data["local_certificate"]
        self.private_key = data["local_private_key"]
        self.expected_id = data.get("local_device_id")
        self.device_id = None
        self._session = None
        self._missing = set()

    def close(self):
        session, self._session = self._session, None
        if session is not None:
            session.close()

    def _find_port(self):
        if self.port:
            return self.port
        advertised = set()
        for discovery_port in (5683, 49153):
            found = discover_ocf_secure_ports(self.host, discovery_port=discovery_port,
                                             timeout=2, retries=1, order="directory-first")
            advertised.update(found.ports)
            if advertised:
                break
        candidates = sorted(advertised) if advertised else [*range(49152, 49161), 5684]
        probe = probe_dtls_ports(self.host, candidates, timeout=2, retries=1)
        if probe.selected_port is None:
            raise SmartThingsError(
                "No unique local DTLS endpoint found; check the IP address or specify its secure UDP port")
        return probe.selected_port

    def _connect(self):
        if self._session is not None:
            return
        session = DtlsCoapSession(self.host, self._find_port(),
                                  cert_pem=self.certificate, key_pem=self.private_key)
        self._session = session
        try:
            session.connect(timeout=12)
            session.start_reader()
            identity = self._read("/oic/d")
            try:
                raw_id = identity.get("di")
                if not isinstance(raw_id, str):
                    raise ValueError
                parsed_id = UUID(raw_id)
                if not parsed_id.int:
                    raise ValueError
                device_id = str(parsed_id)
            except (TypeError, KeyError, ValueError):
                raise SmartThingsError("The local appliance did not report a valid OCF identity") from None
            if self.expected_id and device_id != self.expected_id:
                raise SmartThingsError("The appliance at this IP is not the configured heat pump")
            self.device_id = device_id
            info = self._read("/information/vs/0")
            model = info.get("x.com.samsung.da.modelNum", info.get("x.com.samsung.da.description", ""))
            if not isinstance(model, str) or model.split("|", 1)[0] != BINARY_ID:
                raise SmartThingsError("Local support requires a TP1X_DA_AC_EHS_01001_0000 heat pump")
            self._missing.clear()
        except BaseException:
            self.close()
            raise

    def _get(self, href, query=()):
        code, raw = self._session.get(href.strip("/").split("/"), query=query, timeout=8)
        if code in (0x81, 0x83):
            raise SmartThingsAuthError("The appliance refused local access with the generated certificate")
        if code == 0x84:
            return None
        if code != 0x45:
            raise SmartThingsError("The appliance rejected a local telemetry request")
        try:
            return cbor2.loads(raw)
        except (ValueError, cbor2.CBORDecodeError) as exc:
            raise SmartThingsError("The appliance returned invalid local CBOR data") from exc

    def _read(self, href):
        result = self._get(href)
        if not isinstance(result, dict):
            raise SmartThingsError("The appliance returned an invalid local resource")
        return result

    def _translate_error(self, exc):
        self.close()
        if isinstance(exc, SmartThingsError):
            raise exc
        if isinstance(exc, AuthenticationError):
            raise SmartThingsAuthError("The appliance rejected the local certificate") from exc
        raise SmartThingsError("Unable to communicate with the heat pump locally") from exc

    def read_status(self):
        """Read a fresh batch; fill only missing known resources with direct GETs."""
        try:
            self._connect()
            batch = self._get("/device/0")
            if isinstance(batch, dict) and isinstance(batch.get("links"), list):
                batch = self._get("/device/0", query=("if=oic.if.b",))
            resources = {}
            if isinstance(batch, list):
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    href, rep = item.get("href"), item.get("rep")
                    if href in READ_HREFS and isinstance(rep, dict) and set(rep) != {"href"}:
                        resources[href] = rep
            elif batch is not None:
                raise SmartThingsError("The appliance returned an invalid local resource collection")
            received = datetime.now(timezone.utc).isoformat()
            for href in READ_HREFS:
                if href in resources or href in self._missing:
                    continue
                rep = self._get(href)
                if rep is None:
                    self._missing.add(href)
                elif isinstance(rep, dict):
                    resources[href] = rep
                    if href == "/energy/consumption/vs/0":
                        received = datetime.now(timezone.utc).isoformat()
                else:
                    raise SmartThingsError("The appliance returned an invalid local resource")
            if not {"/ehscycle/vs/0", "/power/vs/0"}.issubset(resources):
                raise SmartThingsError("The appliance is missing EHS cycle or power resources")
            return resources, received
        except (SmartThingsError, SmartThingsLocalError, OSError) as exc:
            self._translate_error(exc)

    def set_power(self, enabled):
        """Set zone-one operating power; do not change mode, setpoints or FSVs."""
        if type(enabled) is not bool:
            raise ValueError("Power must be a boolean")
        try:
            self._connect()
            wanted = "On" if enabled else "Off"
            # Verify that this resource really exposes the EHS power contract.
            before = self._read("/power/vs/0")
            if before.get("x.com.samsung.da.power") not in ("On", "Off"):
                raise SmartThingsError("The appliance does not expose a supported power control")
            if before["x.com.samsung.da.power"] == wanted:
                return
            code, _ = self._session.post(
                ["power", "vs", "0"], cbor2.dumps({"x.com.samsung.da.power": wanted}), timeout=8)
            if code in (0x81, 0x83):
                raise SmartThingsAuthError("The appliance refused the local power command")
            if code >> 5 != 2:
                raise SmartThingsError("The appliance rejected the power command; check remote control")
            # No optimistic state and no automatic write retries. An accepted
            # command can take a moment to appear; only confirmation GETs repeat.
            for attempt in range(3):
                if attempt:
                    time.sleep(0.5)
                rep = self._read("/power/vs/0")
                if rep.get("x.com.samsung.da.power") == wanted:
                    return
            raise SmartThingsError("Power command accepted, but the requested state was not confirmed")
        except (SmartThingsError, SmartThingsLocalError, OSError) as exc:
            self._translate_error(exc)

    def _write_verified(self, href, body, matches, label):
        """One UPDATE followed by confirmation reads; never repeat a write."""
        code, _ = self._session.post(href.strip('/').split('/'), cbor2.dumps(body), timeout=8)
        if code in (0x81, 0x83):
            raise SmartThingsAuthError(f"The appliance refused the local {label} command")
        if code >> 5 != 2:
            raise SmartThingsError(f"The appliance rejected the {label} command")
        for attempt in range(3):
            if attempt:
                time.sleep(0.5)
            if matches(self._read(href)):
                return
        raise SmartThingsError(f"The requested {label} was not confirmed")

    def set_mode(self, mode):
        """Select an advertised mode and enable operation, as LocalThings does."""
        try:
            self._connect()
            wanted = {'heat': 'Heat', 'cool': 'Cool', 'auto': 'Auto'}.get(mode)
            rep = self._read('/mode/vs/0')
            supported = rep.get('x.com.samsung.da.supportedModes')
            if wanted is None or not isinstance(supported, list) or wanted not in supported:
                raise SmartThingsError('The requested operating mode is not supported by this heat pump')
            self.set_power(True)
            if rep.get('x.com.samsung.da.modes') == [wanted]:
                return
            self._write_verified('/mode/vs/0', {'x.com.samsung.da.modes': [wanted]},
                                 lambda after: after.get('x.com.samsung.da.modes') == [wanted],
                                 'operating mode')
        except (SmartThingsError, SmartThingsLocalError, OSError) as exc:
            self._translate_error(exc)

    def set_temperature(self, temperature):
        """Validate the live native-unit range/step before changing the target."""
        from math import isclose, isfinite

        try:
            self._connect()
            rep = self._read('/temperatures/indoor/vs/0')
            unit = rep.get('x.com.samsung.da.unit')
            try:
                if isinstance(temperature, bool):
                    raise ValueError
                value = float(temperature)
                minimum = float(rep['x.com.samsung.da.minimum'])
                maximum = float(rep['x.com.samsung.da.maximum'])
                step = float(rep['x.com.samsung.da.increment'])
                if unit in ('Fahrenheit', 'F', '°F'):
                    value = value * 9 / 5 + 32
                elif unit not in ('Celsius', 'C', '°C'):
                    raise ValueError
                if (not all(isfinite(x) for x in (value, minimum, maximum, step)) or step <= 0
                        or minimum >= maximum or not minimum <= value <= maximum
                        or not isclose((value - minimum) / step, round((value - minimum) / step), abs_tol=1e-6)):
                    raise ValueError
            except (TypeError, KeyError, ValueError, OverflowError):
                raise SmartThingsError('Target temperature must match the heat pump temperature limits and step') from None
            def matches(after):
                try:
                    return isclose(float(after['x.com.samsung.da.desired']), value, abs_tol=1e-5)
                except (KeyError, TypeError, ValueError):
                    return False
            if matches(rep):
                return
            self._write_verified('/temperatures/indoor/vs/0',
                                 {'x.com.samsung.da.desired': str(float(value))}, matches, 'target temperature')
        except (SmartThingsError, SmartThingsLocalError, OSError) as exc:
            self._translate_error(exc)

"""Translate direct local EHS resources into the existing monitoring pipeline."""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite

import asyncio

from .local_transport import LocalTransport, generate_credentials

from .api import SmartThingsError, validate_status

LOCAL_PRESENTATION = "LOCAL_OCF_W"
_PREFIX = "x.com.samsung.da."
_TEMPERATURE_FSV = {1031, 1032, 1051, 1052, 2011, 2012, 2021, 2022, 2031, 2032, 4012}


def _numeric(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if isfinite(value) else None


def _timestamp(value):
    """TP1X's naive cycle clock is UTC, matching LocalThings' parse_iso_utc."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat()


def _settings(rep):
    result = []
    items = rep.get("items")
    for item in items if isinstance(items, list) else []:
        try:
            raw = bytes.fromhex(item["setting"])
        except (TypeError, KeyError, ValueError):
            continue
        if len(raw) != 13 or raw[3] not in (1, 10):
            continue
        code = int.from_bytes(raw[:2], "big")
        result.append({
            "id": str(code),
            "value": int.from_bytes(raw[9:11], "big", signed=True) / raw[3],
            "type": "temperature" if code in _TEMPERATURE_FSV else "number",
        })
    return result


def status_from_resources(resources, received):
    """Translate fresh local GETs into the existing sensor/accounting boundary."""
    main, indoor = {}, {}

    def put(component, capability, name, value, stamp=received):
        component.setdefault(capability, {})[name] = {"value": value, "timestamp": stamp}

    info = resources.get("/information/vs/0", {})
    model = info.get(_PREFIX + "modelNum", info.get(_PREFIX + "description", ""))
    binary = model.split("|", 1)[0] if isinstance(model, str) else None
    put(main, "samsungce.deviceIdentification", "binaryId", binary)
    cycle = resources.get("/ehscycle/vs/0", {})
    for kind in ("indoor", "outdoor"):
        records = cycle.get(kind)
        mapped = [{"data": row.get("cycledata"), "timestamp": _timestamp(row.get("datetime"))}
                  for row in records if isinstance(row, dict)] if isinstance(records, list) else []
        put(main, "samsungce.ehsCycleData", kind, mapped)
    put(main, "samsungce.ehsFsvSettings", "fsvSettings",
        _settings(resources.get("/ehsfsv/vs/0", {})))
    power = resources.get("/power/vs/0", {}).get(_PREFIX + "power")
    put(indoor, "switch", "switch", "on" if power == "On" else "off" if power == "Off" else None)
    modes = resources.get("/mode/vs/0", {}).get(_PREFIX + "modes")
    mode = modes[0] if isinstance(modes, list) and modes and isinstance(modes[0], str) else None
    put(indoor, "airConditionerMode", "airConditionerMode", mode.lower() if mode else None)
    temp = resources.get("/temperatures/indoor/vs/0", {})
    unit = temp.get(_PREFIX + "unit")
    # Existing entities and heat calculations use Celsius. Never relabel °F.
    def celsius(key):
        value = _numeric(temp.get(_PREFIX + key))
        if value is None or unit not in ("Celsius", "C", "°C", "Fahrenheit", "F", "°F"):
            return None
        return (value - 32) * 5 / 9 if unit in ("Fahrenheit", "F", "°F") else value
    put(indoor, "temperatureMeasurement", "temperature", celsius("current"))
    put(indoor, "thermostatCoolingSetpoint", "coolingSetpoint", celsius("desired"))
    put(indoor, "samsungce.ehsTemperatureReference", "temperatureReference", temp.get(_PREFIX + "type"))
    away = resources.get("/option/outgoing/vs/0", {}).get(_PREFIX + "outgoing")
    put(main, "custom.outingMode", "outingMode", away)
    energy = resources.get("/energy/consumption/vs/0", {})
    report = {}
    cumulative = _numeric(energy.get(_PREFIX + "cumulativePower"))
    cumulative_unit = energy.get(_PREFIX + "cumulativeUnit")
    if cumulative is not None and cumulative >= 0 and cumulative_unit in ("Wh", "kWh"):
        report["energy"] = cumulative * (1000 if cumulative_unit == "kWh" else 1)
    watts = _numeric(energy.get(_PREFIX + "instantaneousPower"))
    power_unit = energy.get(_PREFIX + "instantaneousPowerUnit")
    if watts is not None and power_unit in ("W", "kW"):
        report["power"] = watts * (1000 if power_unit == "kW" else 1)
    # Counter timestamps are receipt times of real GETs, never cache rereads.
    put(main, "powerConsumptionReport", "powerConsumption", report)
    supported = resources.get("/mode/vs/0", {}).get(_PREFIX + "supportedModes")
    controls = {
        "supported_modes": [mode.lower() for mode in supported if mode in ("Heat", "Cool", "Auto")]
        if isinstance(supported, list) else [],
        "minimum_temperature": celsius("minimum"),
        "maximum_temperature": celsius("maximum"),
    }
    increment = _numeric(temp.get(_PREFIX + "increment"))
    controls["temperature_step"] = (increment * 5 / 9 if unit in ("Fahrenheit", "F", "°F") else increment)
    status = {"components": {"main": main, "INDOOR1": indoor}, "_source": "Local OCF",
              "_local_controls": controls}
    overview = resources.get("/overview/vs/0", {})
    if _PREFIX + "waterpressure" in overview:
        raw_pressure = overview[_PREFIX + "waterpressure"]
        # The overview reports decimal strings such as "1,6".
        if isinstance(raw_pressure, str):
            raw_pressure = raw_pressure.replace(",", ".")
        pressure = _numeric(raw_pressure)
        status["_local_water_pressure"] = pressure if pressure is not None and pressure >= 0 else None
    return status


class LocalEHSClient:
    """Serialize local I/O off HA's event loop, including cancellation/cleanup."""

    def __init__(self, hass, data):
        self.hass = hass
        self.data = dict(data)
        self._transport = None
        self._lock = asyncio.Lock()
        self._stopped = False

    async def _execute(self, function, *args):
        # Cancellation cannot release the lock while an executor thread still
        # uses the DTLS session. Wait for bounded protocol I/O before unwinding.
        task = asyncio.ensure_future(self.hass.async_add_executor_job(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _get_transport(self):
        if self._stopped:
            raise SmartThingsError("The local connection has been closed")
        if self._transport is None:
            self._transport = LocalTransport(self.data)
        return self._transport

    def _status(self):
        transport = self._get_transport()
        resources, received = transport.read_status()
        return status_from_resources(resources, received)

    async def raw_status(self, device_id):
        async with self._lock:
            return await self._execute(self._status)

    async def status(self, device_id):
        result = await self.raw_status(device_id)
        validate_status(result)
        return result

    async def device(self, device_id):
        return {"presentationId": LOCAL_PRESENTATION}

    async def set_power(self, enabled):
        async with self._lock:
            await self._execute(lambda: self._get_transport().set_power(enabled))

    async def set_mode(self, mode):
        async with self._lock:
            await self._execute(lambda: self._get_transport().set_mode(mode))

    async def set_temperature(self, temperature):
        async with self._lock:
            await self._execute(lambda: self._get_transport().set_temperature(temperature))

    def _close(self):
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    async def async_close(self):
        async with self._lock:
            self._stopped = True
            await self._execute(self._close)

    def _probe(self, candidate):
        self._close()
        data = dict(candidate)
        if not data.get("local_certificate") or not data.get("local_private_key"):
            data["local_certificate"], data["local_private_key"] = generate_credentials()
        transport = LocalTransport(data)
        try:
            resources, received = transport.read_status()
            result = status_from_resources(resources, received)
            validate_status(result)
            data["local_device_id"] = transport.device_id
            return data
        finally:
            transport.close()

    async def async_probe(self, candidate):
        """Validate config without leaving a second connection or reader behind."""
        async with self._lock:
            return await self._execute(self._probe, candidate)

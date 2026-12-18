"""Direct LAN transport, mapping, config migration and verified power commands.

Uses the installed protocol library/CBOR/crypto and simulated appliance I/O;
never contacts a real appliance or reads personal diagnostic files.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
from ipaddress import ip_address
from pathlib import Path
import sys
import threading
from types import ModuleType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives import serialization
import voluptuous as vol

from test_auth import production, FlowBase

BASE = Path(__file__).resolve().parents[1] / 'custom_components/samsung_ehs_monitor'
package = ModuleType('ehs_local_test')
package.__path__ = [str(BASE)]
sys.modules[package.__name__] = package
transport = importlib.import_module('ehs_local_test.local_transport')
local = importlib.import_module('ehs_local_test.local_api')
api = importlib.import_module('ehs_local_test.api')
decoder = importlib.import_module('ehs_local_test.decoder')
DEVICE = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
NOW = '2026-01-01T12:00:00+00:00'


def resources():
    inside, outside = bytearray(31), bytearray(28)
    inside[2], inside[3], inside[8] = 89, 90, 76
    inside[6:8] = (163).to_bytes(2, 'big')
    outside[:2] = (16).to_bytes(2, 'big')
    outside[2:4] = (16).to_bytes(2, 'big')
    outside[5], outside[8] = 102, 64
    return {
        '/information/vs/0': {'x.com.samsung.da.modelNum': decoder.BINARY_ID + '|firmware'},
        '/ehscycle/vs/0': {
            'indoor': [{'datetime': '2026-01-01T12:00:00', 'cycledata': inside.hex()}],
            'outdoor': [{'datetime': '2026-01-01T12:00:00', 'cycledata': outside.hex()}],
            'unit': 'Celsius'},
        '/power/vs/0': {'x.com.samsung.da.power': 'On'},
        '/mode/vs/0': {'x.com.samsung.da.modes': ['Auto'], 'x.com.samsung.da.supportedModes': ['Auto', 'Heat', 'Cool']},
        '/temperatures/indoor/vs/0': {
            'x.com.samsung.da.current': '36.0', 'x.com.samsung.da.desired': '35.5',
            'x.com.samsung.da.type': 'Water', 'x.com.samsung.da.unit': 'Celsius',
            'x.com.samsung.da.minimum': '30.0', 'x.com.samsung.da.maximum': '50.0',
            'x.com.samsung.da.increment': '0.5'},
        '/energy/consumption/vs/0': {'x.com.samsung.da.cumulativePower': '389271',
                                    'x.com.samsung.da.cumulativeUnit': 'Wh'},
        '/ehsfsv/vs/0': {'items': [{'setting': '07DB010A01FF380032FFCE0101'},
                                  {'setting': '07DC010A01006400C800820101'}]},
    }


def config(**kwargs):
    return {'local_host': '192.0.2.1', 'local_port': 49154,
            'local_device_id': DEVICE, 'local_certificate': 'test-cert',
            'local_private_key': 'test-key', **kwargs}


class FakeSession:
    def __init__(self):
        self.resources = resources()
        self.gets = []
        self.posts = []
        self.closed = False
        self.reader = False
        self.identity = DEVICE
        self.batch_mode = 'batch'
        self.write_code = 0x44
        self.apply_write = True
        self.fail_get = None

    def connect(self, **kwargs):
        pass

    def start_reader(self):
        self.reader = True

    def close(self):
        self.closed = True

    def get(self, path, **kwargs):
        assert self.reader, 'session must start its reader before any GET'
        href = '/' + '/'.join(path)
        self.gets.append((href, kwargs))
        if self.fail_get == href:
            raise transport.SmartThingsLocalError()
        if href == '/oic/d':
            return 0x45, cbor2.dumps({'di': self.identity})
        if href == '/device/0':
            if self.batch_mode == 'flat':
                return 0x84, b''
            if self.batch_mode == 'links' and not kwargs.get('query'):
                return 0x45, cbor2.dumps({'links': [{'href': '/ehscycle/vs/0'}]})
            batch = [{'href': h, 'rep': rep} for h, rep in self.resources.items()]
            # Never export unrelated network credentials received in a batch.
            batch.append({'href': '/connectionconfig/vs/0', 'rep': {'password': 'secret'}})
            return 0x45, cbor2.dumps(batch)
        if href in self.resources:
            return 0x45, cbor2.dumps(self.resources[href])
        return 0x84, b''

    def post(self, path, payload, **kwargs):
        body = cbor2.loads(payload)
        self.posts.append((path, body))
        if self.apply_write and self.write_code >> 5 == 2:
            self.resources['/' + '/'.join(path)].update(body)
        return self.write_code, b''


class MappingTests(unittest.TestCase):
    def test_diagnostic_shaped_resources_feed_existing_decoder(self):
        raw = resources()
        original = deepcopy(raw)
        status = local.status_from_resources(raw, NOW)
        api.validate_status(status)
        values = decoder.decode(status, datetime.fromisoformat(NOW))
        self.assertEqual(values['water_flow_temperature'], 35)
        self.assertEqual(values['water_return_temperature'], 34)
        self.assertEqual(values['water_flow_rate'], 16.3)
        self.assertEqual(values['circulation_pump_speed'], 76)
        self.assertEqual(values['compressor_frequency'], 16)
        self.assertEqual(values['outdoor_temperature'], 9)
        self.assertAlmostEqual(values['thermal_power'], 1.138)
        self.assertEqual(decoder.field(status, 'INDOOR1', 'switch', 'switch'), 'on')
        self.assertEqual(decoder.field(status, 'INDOOR1', 'airConditionerMode', 'airConditionerMode'), 'auto')
        self.assertEqual(raw, original)

    def test_signed_fsv_and_no_invented_instantaneous_power(self):
        result = local.status_from_resources(resources(), NOW)
        settings = decoder.field(result, 'main', 'samsungce.ehsFsvSettings', 'fsvSettings')
        self.assertEqual([(r['id'], r['value']) for r in settings], [('2011', -5), ('2012', 13)])
        report = decoder.field(result, 'main', 'powerConsumptionReport', 'powerConsumption')
        self.assertEqual(report, {'energy': 389271})
        self.assertNotIn('deltaEnergy', report)

    def test_energy_and_power_use_explicit_units(self):
        raw = resources()
        energy = raw['/energy/consumption/vs/0']
        energy.update({'x.com.samsung.da.cumulativePower': '12.3', 'x.com.samsung.da.cumulativeUnit': 'kWh',
                       'x.com.samsung.da.instantaneousPower': '1.2', 'x.com.samsung.da.instantaneousPowerUnit': 'kW'})
        report = lambda: decoder.field(local.status_from_resources(raw, NOW), 'main',
                                       'powerConsumptionReport', 'powerConsumption')
        self.assertEqual(report(), {'energy': 12300, 'power': 1200})
        energy['x.com.samsung.da.instantaneousPowerUnit'] = 'unknown'
        energy['x.com.samsung.da.cumulativeUnit'] = 'unknown'
        self.assertEqual(report(), {})
        energy['x.com.samsung.da.cumulativeUnit'] = 'Wh'
        for value in ('NaN', 'Infinity', '-1', True, None):
            energy['x.com.samsung.da.cumulativePower'] = value
            self.assertEqual(report(), {})

    def test_overview_pressure_accepts_decimal_commas_and_missing_values(self):
        raw = resources()
        self.assertNotIn('_local_water_pressure', local.status_from_resources(raw, NOW))
        for value, expected in (('1,6', 1.6), ('1.6', 1.6), (1.6, 1.6), ('0', 0),
                                (None, None), ('Disable', None), ('NaN', None),
                                ('Infinity', None), (True, None), (-1, None)):
            with self.subTest(value=value):
                raw['/overview/vs/0'] = {'x.com.samsung.da.waterpressure': value}
                result = local.status_from_resources(raw, NOW)
                api.validate_status(result)
                self.assertEqual(result['_local_water_pressure'], expected)

    def test_source_time_not_replaced_with_receipt_time(self):
        raw = resources()
        for timestamp, expected in [('2026-01-01T13:00:00+01:00', NOW), ('2026-01-01T12:00:00Z', NOW),
                                    ('bad', None), (None, None)]:
            raw['/ehscycle/vs/0']['indoor'][0]['datetime'] = timestamp
            status = local.status_from_resources(raw, '2026-01-02T12:00:00+00:00')
            row = decoder.field(status, 'main', 'samsungce.ehsCycleData', 'indoor')[0]
            self.assertEqual(row['timestamp'], expected)
        raw = resources()
        status = local.status_from_resources(raw, '2026-01-01T13:00:00+00:00')
        self.assertIsNone(decoder.decode(status, datetime(2026, 1, 1, 13, tzinfo=timezone.utc))['thermal_power'])
        self.assertIsNone(decoder.decode(status, datetime(2026, 1, 1, 11, tzinfo=timezone.utc))['thermal_power'])

    def test_bad_optional_fields_do_not_crash_or_invent_state(self):
        raw = resources()
        raw['/ehsfsv/vs/0']['items'] = [None, {}, {'setting': []}, {'setting': 'bad'}]
        raw['/mode/vs/0']['x.com.samsung.da.modes'] = 'Auto'
        raw['/power/vs/0']['x.com.samsung.da.power'] = 'bad'
        result = local.status_from_resources(raw, NOW)
        api.validate_status(result)
        self.assertIsNone(decoder.field(result, 'INDOOR1', 'switch', 'switch'))
        self.assertEqual(decoder.field(result, 'main', 'samsungce.ehsFsvSettings', 'fsvSettings'), [])

    def test_certificate_is_generated_offline_with_matching_private_key(self):
        cert, key = transport.generate_credentials()
        parsed = x509.load_pem_x509_certificate(cert.encode())
        private = serialization.load_pem_private_key(key.encode(), password=None)
        self.assertEqual(parsed.public_key().public_numbers(), private.public_key().public_numbers())
        self.assertIn(transport.CLIENT_UUID, parsed.subject.rfc4514_string())
        self.assertGreater(parsed.not_valid_after_utc, datetime.now(timezone.utc) + timedelta(days=3000))


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.factory = patch.object(transport, 'DtlsCoapSession', return_value=self.session)
        self.factory_mock = self.factory.start()
        self.addCleanup(self.factory.stop)
        self.client = transport.LocalTransport(config())
        self.addCleanup(self.client.close)

    def test_batch_reads_are_fresh_filtered_and_share_one_session(self):
        result, timestamp = self.client.read_status()
        self.assertEqual(result, resources())
        self.assertIsNotNone(datetime.fromisoformat(timestamp).tzinfo)
        self.assertEqual(self.client.device_id, DEVICE)
        self.client.read_status()
        self.assertEqual(self.factory_mock.call_count, 1)
        self.assertEqual(sum(href == '/device/0' for href, _ in self.session.gets), 2)
        self.assertEqual(self.session.posts, [])
        self.assertNotIn('secret', str(result))
        self.assertFalse(any(href.startswith('/oic/sec') for href, _ in self.session.gets))

    def test_links_collection_requests_batch_interface(self):
        self.session.batch_mode = 'links'
        result, _ = self.client.read_status()
        self.assertEqual(result['/ehscycle/vs/0'], resources()['/ehscycle/vs/0'])
        self.assertTrue(any(href == '/device/0' and options['query'] == ('if=oic.if.b',)
                            for href, options in self.session.gets))

    def test_flat_resources_and_missing_optionals(self):
        self.session.batch_mode = 'flat'
        self.session.resources.pop('/ehsfsv/vs/0')
        result, _ = self.client.read_status()
        self.assertNotIn('/ehsfsv/vs/0', result)
        self.assertIn('/ehscycle/vs/0', result)
        self.assertNotIn('/overview/vs/0', result)

    def test_overview_is_read_in_batch_and_direct_fallback(self):
        self.session.resources['/overview/vs/0'] = {'x.com.samsung.da.waterpressure': '1,6'}
        for mode in ('batch', 'flat'):
            self.session.batch_mode = mode
            result, received = self.client.read_status()
            self.assertEqual(local.status_from_resources(result, received)['_local_water_pressure'], 1.6)
        self.assertIn('/overview/vs/0', [href for href, _ in self.session.gets])

    def test_wrong_device_or_model_is_rejected_and_closed(self):
        self.session.identity = OTHER
        with self.assertRaisesRegex(api.SmartThingsError, 'not the configured'):
            self.client.read_status()
        self.assertTrue(self.session.closed)
        self.assertEqual(self.session.posts, [])
        self.session.identity = DEVICE
        self.session.resources['/information/vs/0']['x.com.samsung.da.modelNum'] = 'another-board'
        with self.assertRaisesRegex(api.SmartThingsError, 'TP1X'):
            self.client.read_status()
        self.assertTrue(self.session.closed)

    def test_missing_required_resource_fails(self):
        del self.session.resources['/ehscycle/vs/0']
        with self.assertRaisesRegex(api.SmartThingsError, 'missing EHS'):
            self.client.read_status()
        self.assertTrue(self.session.closed)

    def test_invalid_identity_is_rejected_without_writing(self):
        for value in (None, 42, 'not-a-uuid', '00000000-0000-0000-0000-000000000000'):
            self.session.identity = value
            with self.assertRaisesRegex(api.SmartThingsError, 'valid OCF identity'):
                self.client.read_status()
            self.assertTrue(self.session.closed)
            self.assertEqual(self.session.posts, [])

    def test_failed_read_closes_and_next_poll_reconnects(self):
        self.session.fail_get = '/device/0'
        with self.assertRaises(api.SmartThingsError):
            self.client.read_status()
        self.assertTrue(self.session.closed)
        replacement = FakeSession()
        self.factory_mock.return_value = replacement
        self.client.read_status()
        self.assertEqual(self.factory_mock.call_count, 2)

    def test_power_write_contract_and_readback(self):
        self.client.set_power(False)
        self.assertEqual(self.session.posts, [(['power', 'vs', '0'], {'x.com.samsung.da.power': 'Off'})])
        self.assertEqual(self.session.gets[-1][0], '/power/vs/0')
        self.client.set_power(True)
        self.assertEqual(self.session.posts[-1][1], {'x.com.samsung.da.power': 'On'})
        self.assertFalse(any('mode' in path for path, _ in self.session.posts))

    def test_already_in_requested_state_does_not_write(self):
        self.client.set_power(True)
        self.assertEqual(self.session.posts, [])

    def test_rejected_and_unconfirmed_commands_are_not_retried(self):
        self.session.write_code = 0x80
        with self.assertRaisesRegex(api.SmartThingsError, 'rejected'):
            self.client.set_power(False)
        self.assertEqual(len(self.session.posts), 1)
        self.session.write_code, self.session.apply_write = 0x44, False
        with patch.object(transport.time, 'sleep'), self.assertRaisesRegex(api.SmartThingsError, 'not confirmed'):
            self.client.set_power(False)
        self.assertEqual(len(self.session.posts), 2)

    def test_auth_failure_does_not_fall_back_to_cloud(self):
        self.session.write_code = 0x83
        with self.assertRaises(api.SmartThingsAuthError):
            self.client.set_power(False)
        self.assertTrue(self.session.closed)

    def test_auto_port_uses_advertised_and_verified_endpoint(self):
        self.client.port = 0
        with patch.object(transport, 'discover_ocf_secure_ports', return_value=NS(ports=(46060,))) as discover, \
             patch.object(transport, 'probe_dtls_ports', return_value=NS(selected_port=46061)) as probe:
            self.client.read_status()
        self.assertEqual(probe.call_args.args[1], [46060])
        self.assertEqual(self.factory_mock.call_args.args, ('192.0.2.1', 46061))
        discover.assert_called_once()

    def test_ambiguous_endpoint_requires_explicit_port(self):
        self.client.port = 0
        with patch.object(transport, 'discover_ocf_secure_ports', return_value=NS(ports=())), \
             patch.object(transport, 'probe_dtls_ports', return_value=NS(selected_port=None)):
            with self.assertRaisesRegex(api.SmartThingsError, 'unique local DTLS'):
                self.client.read_status()
        self.factory_mock.assert_not_called()


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = NS(async_add_executor_job=lambda f, *args: asyncio.get_running_loop().run_in_executor(None, f, *args))
        self.client = local.LocalEHSClient(self.hass, config())
        self.mock_transport = Mock()
        self.mock_transport.read_status.return_value = (resources(), NOW)
        self.patcher = patch.object(local, 'LocalTransport', return_value=self.mock_transport)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_poll_and_switch_share_transport_and_cleanup(self):
        status = await self.client.status(DEVICE)
        self.assertEqual(status['_source'], 'Local OCF')
        await self.client.set_power(False)
        self.mock_transport.set_power.assert_called_once_with(False)
        await self.client.async_close()
        self.mock_transport.close.assert_called_once()
        self.assertIsNone(self.client._transport)
        with self.assertRaisesRegex(api.SmartThingsError, 'closed'):
            await self.client.status(DEVICE)

    async def test_auth_factory_selects_direct_local_client_without_http(self):
        scope = production('auth.py', {'LocalEHSClient': local.LocalEHSClient})
        client = await scope['async_create_client'](self.hass, config())
        self.assertIsInstance(client, local.LocalEHSClient)

    async def test_probe_closes_even_on_failure_and_preserves_existing_credentials(self):
        self.mock_transport.device_id = DEVICE
        result = await self.client.async_probe(config())
        self.assertEqual(result['local_certificate'], 'test-cert')
        self.assertEqual(result['local_device_id'], DEVICE)
        self.mock_transport.close.assert_called_once()
        self.mock_transport.read_status.side_effect = api.SmartThingsError('offline')
        with self.assertRaises(api.SmartThingsError):
            await self.client.async_probe(config())
        self.assertEqual(self.mock_transport.close.call_count, 2)

    async def test_cancelled_poll_keeps_session_locked_until_worker_exits(self):
        entered, finish = threading.Event(), threading.Event()
        def blocked():
            entered.set()
            finish.wait(timeout=3)
            return resources(), NOW
        self.mock_transport.read_status.side_effect = blocked
        poll = asyncio.create_task(self.client.status(DEVICE))
        await asyncio.to_thread(entered.wait, 2)
        poll.cancel()
        command = asyncio.create_task(self.client.set_power(False))
        await asyncio.sleep(0)
        self.mock_transport.set_power.assert_not_called()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await poll
        await command
        self.mock_transport.set_power.assert_called_once()


class LocalFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        class ProbeClient:
            async_probe = AsyncMock(return_value=config())
            def __init__(self, *args):
                pass
        self.probe_class = ProbeClient
        scope = production('config_flow.py', dict(
            vol=vol, ip_address=ip_address, LocalEHSClient=ProbeClient,
            config_entries=NS(ConfigFlow=FlowBase, OptionsFlow=FlowBase), callback=lambda f: f,
            DOMAIN='samsung_ehs_monitor', CONF_TOKEN='token', CONF_DEVICE_ID='device_id',
            CONF_SMARTTHINGS_ENTRY='smartthings_entry',
            SmartThingsError=api.SmartThingsError, SmartThingsAuthError=api.SmartThingsAuthError))
        self.flow = scope['SamsungEHSConfigFlow']()
        self.hass = NS(data={}, config_entries=NS(async_schedule_reload=Mock()))
        self.flow.hass = self.hass

    async def test_new_local_entry_needs_only_address_and_saves_generated_credentials(self):
        result = await self.flow.async_step_local({'local_host': '192.0.2.1'})
        self.assertEqual(result['data']['local_device_id'], DEVICE)
        self.assertEqual(result['data']['device_id'], DEVICE)
        self.assertEqual(result['data']['local_certificate'], 'test-cert')
        self.assertNotIn('token', result['data'])

    async def test_cloud_to_local_preserves_entity_and_storage_identity(self):
        entry = NS(entry_id='ours', data={'device_id': 'cloud-id', 'token': 'secret'},
                   options={'power_sensor': 'sensor.shelly', 'create_dashboard': True})
        self.flow._entry_to_update = entry
        result = await self.flow.async_step_local({'local_host': '192.0.2.1', 'local_port': 0})
        self.assertEqual(result['data']['device_id'], 'cloud-id')
        self.assertEqual(result['data']['local_device_id'], DEVICE)
        self.assertNotIn('token', result['data'])
        self.assertEqual(entry.options['power_sensor'], 'sensor.shelly')
        self.hass.config_entries.async_schedule_reload.assert_called_once_with('ours')

    async def test_local_reconfigure_probes_under_existing_client_lock(self):
        entry = NS(entry_id='ours', data={'device_id': DEVICE, **config()})
        self.flow._entry_to_update = entry
        client = self.probe_class()
        self.hass.data = {'samsung_ehs_monitor': {'ours': NS(client=client)}}
        await self.flow.async_step_local({'local_host': '192.0.2.2'})
        candidate = client.async_probe.call_args.args[0]
        self.assertEqual(candidate['local_device_id'], DEVICE)
        self.assertEqual(candidate['local_certificate'], 'test-cert')

    async def test_invalid_address_and_connection_errors_do_not_modify_entry(self):
        for user_input in ({'local_host': 'bad'}, {'local_host': '192.0.2.1', 'local_port': -1}):
            result = await self.flow.async_step_local(user_input)
            self.assertEqual(result['errors']['base'], 'invalid_local_address')
        for exception, error in ((api.SmartThingsError('private'), 'local_unavailable'),
                                 (api.SmartThingsAuthError('private'), 'local_auth')):
            self.probe_class.async_probe.side_effect = exception
            result = await self.flow.async_step_local({'local_host': '192.0.2.1'})
            self.assertEqual(result['errors']['base'], error)
            self.assertNotIn('private', str(result))
        self.hass.config_entries.async_schedule_reload.assert_not_called()


class SwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        class CoordinatorEntity:
            def __init__(self, coordinator):
                self.coordinator = coordinator
            @property
            def available(self):
                return self.coordinator.last_update_success
        self.coordinator = NS(device_id='old-cloud-id', client=NS(set_power=AsyncMock()),
                              data=local.status_from_resources(resources(), NOW),
                              last_update_success=True, async_refresh=AsyncMock(), record_failure=Mock())
        scope = production('switch.py', dict(CoordinatorEntity=CoordinatorEntity, SwitchEntity=object,
                                             DOMAIN='samsung_ehs_monitor', field=decoder.field,
                                             SmartThingsError=api.SmartThingsError, HomeAssistantError=RuntimeError))
        self.setup = scope['async_setup_entry']
        self.switch = scope['SamsungEHSPowerSwitch'](self.coordinator)

    async def test_control_uses_existing_identity_and_refreshed_state(self):
        self.assertEqual(self.switch._attr_unique_id, 'old-cloud-id_heating_power')
        self.assertTrue(self.switch.is_on)
        self.assertTrue(self.switch.available)
        await self.switch.async_turn_off()
        self.coordinator.client.set_power.assert_awaited_once_with(False)
        self.coordinator.async_refresh.assert_awaited_once()
        # A command never changes the reported state optimistically.
        self.assertTrue(self.switch.is_on)
        self.coordinator.client.set_power.reset_mock()
        await self.switch.async_turn_on()
        self.coordinator.client.set_power.assert_awaited_once_with(True)

    async def test_control_failure_propagates_and_never_toggles_state(self):
        self.coordinator.client.set_power.side_effect = api.SmartThingsError('not confirmed')
        with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
            await self.switch.async_turn_off()
        self.coordinator.async_refresh.assert_not_awaited()
        self.coordinator.record_failure.assert_called_once()
        self.assertTrue(self.switch.is_on)
        self.coordinator.last_update_success = False
        self.assertFalse(self.switch.available)

    async def test_only_local_entries_get_power_control(self):
        add = Mock()
        hass = NS(data={'samsung_ehs_monitor': {'ours': self.coordinator}})
        await self.setup(hass, NS(entry_id='ours', data={'token': 'secret'}), add)
        add.assert_not_called()
        await self.setup(hass, NS(entry_id='ours', data={'local_host': '192.0.2.1'}), add)
        self.assertEqual(len(add.call_args.args[0]), 1)


class LocalDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_reuses_live_session_and_excludes_credentials(self):
        from test_download import redact
        client = NS(raw_status=AsyncMock(return_value=local.status_from_resources(resources(), NOW)))
        create = AsyncMock()
        scope = production('diagnostics.py', dict(
            async_create_client=create, async_redact_data=redact,
            CONF_DEVICE_ID='device_id', DOMAIN='samsung_ehs_monitor'))
        hass = NS(data={'samsung_ehs_monitor': {'ours': NS(client=client)}})
        entry = NS(entry_id='ours', data={'device_id': DEVICE, **config()})
        result = await scope['async_get_config_entry_diagnostics'](hass, entry)
        create.assert_not_awaited()
        client.raw_status.assert_awaited_once_with(DEVICE)
        self.assertNotIn('test-key', str(result))
        self.assertNotIn('test-cert', str(result))
        self.assertNotIn('192.0.2.1', str(result))

    async def test_temporary_download_session_is_closed_on_failure(self):
        from test_download import redact
        client = NS(raw_status=AsyncMock(side_effect=api.SmartThingsError('offline')), async_close=AsyncMock())
        scope = production('diagnostics.py', dict(
            async_create_client=AsyncMock(return_value=client), async_redact_data=redact,
            CONF_DEVICE_ID='device_id', DOMAIN='samsung_ehs_monitor'))
        with self.assertRaises(api.SmartThingsError):
            await scope['async_get_config_entry_diagnostics'](
                NS(data={}), NS(entry_id='ours', data={'device_id': DEVICE, **config()}))
        client.async_close.assert_awaited_once()


class ExtendedControlTests(unittest.TestCase):
    setUp = TransportTests.setUp
    def test_mode_contract_and_power_on(self):
        self.session.resources['/power/vs/0']['x.com.samsung.da.power'] = 'Off'
        self.client.set_mode('heat')
        self.assertEqual(self.session.posts, [
            (['power', 'vs', '0'], {'x.com.samsung.da.power': 'On'}),
            (['mode', 'vs', '0'], {'x.com.samsung.da.modes': ['Heat']})])
        self.assertEqual(self.session.gets[-1][0], '/mode/vs/0')

    def test_unadvertised_mode_never_writes(self):
        self.session.resources['/mode/vs/0']['x.com.samsung.da.supportedModes'] = ['Heat']
        with self.assertRaisesRegex(api.SmartThingsError, 'not supported'):
            self.client.set_mode('cool')
        self.assertEqual(self.session.posts, [])

    def test_target_temperature_contract_and_limits(self):
        self.client.set_temperature(36)
        self.assertEqual(self.session.posts, [
            (['temperatures', 'indoor', 'vs', '0'], {'x.com.samsung.da.desired': '36.0'})])
        for value in (29, 51, 35.6, float('nan'), float('inf'), True):
            with self.assertRaisesRegex(api.SmartThingsError, 'limits and step'):
                self.client.set_temperature(value)
        self.assertEqual(len(self.session.posts), 1)

    def test_unknown_temperature_bounds_never_write(self):
        del self.session.resources['/temperatures/indoor/vs/0']['x.com.samsung.da.minimum']
        with self.assertRaisesRegex(api.SmartThingsError, 'limits and step'):
            self.client.set_temperature(36)
        self.assertEqual(self.session.posts, [])

    def test_temperature_uses_native_fahrenheit_units(self):
        rep = self.session.resources['/temperatures/indoor/vs/0']
        rep.update({'x.com.samsung.da.unit': 'Fahrenheit', 'x.com.samsung.da.minimum': '68',
                    'x.com.samsung.da.maximum': '122', 'x.com.samsung.da.increment': '0.5'})
        self.client.set_temperature(35)
        self.assertEqual(self.session.posts[-1][1], {'x.com.samsung.da.desired': '95.0'})
        controls = local.status_from_resources(self.session.resources, NOW)['_local_controls']
        self.assertEqual(controls['minimum_temperature'], 20)
        self.assertEqual(controls['maximum_temperature'], 50)
        self.assertAlmostEqual(controls['temperature_step'], 0.5 * 5 / 9)

    def test_ignored_mode_and_target_commands_are_not_repeated(self):
        self.session.apply_write = False
        with patch.object(transport.time, 'sleep'):
            for call in (lambda: self.client.set_mode('heat'), lambda: self.client.set_temperature(36)):
                with self.assertRaisesRegex(api.SmartThingsError, 'not confirmed'):
                    call()
        self.assertEqual(len(self.session.posts), 2)


class ClimateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from enum import StrEnum
        class HVACMode(StrEnum):
            OFF = 'off'
            HEAT = 'heat'
            COOL = 'cool'
            AUTO = 'auto'
        class CoordinatorEntity:
            def __init__(self, coordinator):
                self.coordinator = coordinator
            @property
            def available(self):
                return self.coordinator.last_update_success
        self.coordinator = NS(device_id='old-cloud-id', client=NS(set_power=AsyncMock(),
                              set_mode=AsyncMock(), set_temperature=AsyncMock()),
                              data=local.status_from_resources(resources(), NOW),
                              last_update_success=True, async_refresh=AsyncMock(), record_failure=Mock())
        scope = production('climate.py', dict(
            CoordinatorEntity=CoordinatorEntity, ClimateEntity=object, HVACMode=HVACMode,
            ClimateEntityFeature=NS(TARGET_TEMPERATURE=1, TURN_ON=2, TURN_OFF=4),
            UnitOfTemperature=NS(CELSIUS='°C'), ATTR_TEMPERATURE='temperature',
            DOMAIN='samsung_ehs_monitor', field=decoder.field,
            number=lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            SmartThingsError=api.SmartThingsError, HomeAssistantError=RuntimeError))
        self.entity = scope['SamsungEHSClimate'](self.coordinator)
        self.setup = scope['async_setup_entry']
        self.modes = HVACMode
        self.scope = scope

    async def test_native_temperature_api_does_not_override_deprecated_properties(self):
        class NativeClimateEntity:
            @property
            def native_temperature_unit(self):
                return self._attr_native_temperature_unit
        self.scope['ClimateEntity'] = NativeClimateEntity
        updated = production('climate.py', self.scope)['SamsungEHSClimate']
        entity = updated(self.coordinator)
        self.assertEqual(entity.native_temperature_unit, '°C')
        self.assertEqual(entity.native_current_temperature, 36)
        self.assertEqual(entity.native_target_temperature, 35.5)
        self.assertNotIn('current_temperature', updated.__dict__)
        self.assertNotIn('target_temperature', updated.__dict__)
        self.assertNotIn('_attr_temperature_unit', updated.__dict__)

    async def test_reported_limits_modes_temperature_and_existing_device_identity(self):
        self.assertEqual(self.entity._attr_unique_id, 'old-cloud-id_heating_control')
        self.assertEqual(self.entity.hvac_modes, ['off', 'auto', 'heat', 'cool'])
        self.assertEqual(self.entity.hvac_mode, 'auto')
        self.assertEqual((self.entity.min_temp, self.entity.max_temp, self.entity.target_temperature_step), (30, 50, 0.5))
        self.assertEqual(self.entity.current_temperature, 36)
        self.assertEqual(self.entity.target_temperature, 35.5)
        self.assertTrue(self.entity.available)
        self.coordinator.data['_local_controls']['minimum_temperature'] = None
        self.assertFalse(self.entity.available)

    async def test_set_mode_temperature_and_power_delegate_and_refresh(self):
        await self.entity.async_set_hvac_mode(self.modes.HEAT)
        self.coordinator.client.set_mode.assert_awaited_once_with('heat')
        await self.entity.async_set_temperature(temperature=36)
        self.coordinator.client.set_temperature.assert_awaited_once_with(36)
        await self.entity.async_turn_on()
        await self.entity.async_set_hvac_mode(self.modes.OFF)
        self.assertEqual([c.args for c in self.coordinator.client.set_power.call_args_list], [(True,), (False,)])
        self.assertEqual(self.coordinator.async_refresh.await_count, 4)
        self.assertEqual(self.entity.target_temperature, 35.5)  # No optimistic setpoint.

    async def test_rejected_command_refreshes_partial_state_and_reports_error(self):
        self.coordinator.client.set_mode.side_effect = api.SmartThingsError('mode rejected')
        with self.assertRaisesRegex(RuntimeError, 'mode rejected'):
            await self.entity.async_set_hvac_mode(self.modes.HEAT)
        self.coordinator.async_refresh.assert_awaited_once()
        self.coordinator.record_failure.assert_called_once()

    async def test_cloud_entries_do_not_get_climate_controls(self):
        add = Mock()
        hass = NS(data={'samsung_ehs_monitor': {'ours': self.coordinator}})
        await self.setup(hass, NS(entry_id='ours', data={'token': 'secret'}), add)
        add.assert_not_called()
        await self.setup(hass, NS(entry_id='ours', data={'local_host': '192.0.2.1'}), add)
        self.assertEqual(len(add.call_args.args[0]), 1)


if __name__ == '__main__':
    unittest.main()

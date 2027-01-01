'''Run with: python3 -m unittest discover -s tests'''
import importlib.util
import json
import os
import pathlib
import pty
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tty
import unittest
import unittest.mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'usr/local/bin/magnum-serial2mqtt.py'
SPEC = ROOT / 'etc/magnum/magnum-spec.yml'
_modspec = importlib.util.spec_from_file_location('magnum-serial2mqtt', SCRIPT)
serial2mqtt = importlib.util.module_from_spec(_modspec)
_modspec.loader.exec_module(serial2mqtt)

INVERTER = '40 00 00 FA FF F6 78 78 01 00 0B 19 14 14 67 00 FB 00 02 58'
REMOTE = '00 00 28 91 64 14 28 06 00 C0 9B 84 0C 14'


def load_fixture():
    '''The capture splits the remote's 21 bytes in 14 + 7. Undo that.'''
    frames = []
    for line in (ROOT / 'tests/fixtures/msh4024m_pt100_bmk.txt').read_text().splitlines():
        parts = [bytes.fromhex(p) for p in line.strip().strip('|').split('|')]
        if len(parts) > 2 and len(parts[1]) == 14:
            parts[1:3] = [parts[1] + parts[2]]
        frames.append(parts)
    return frames


def frame(*parts):
    return [bytes.fromhex(p) for p in parts]


class DecodeTest(unittest.TestCase):
    def setUp(self):
        self.decoder_spec = serial2mqtt.load_spec(SPEC)
        # Most tests are about decoding a single frame, so accept it at once
        self.decoder = serial2mqtt.Decoder(self.decoder_spec, model_confirm=1, segment_confirm=1)

    def decode(self, *parts):
        return self.decoder.decode_frame(frame(*parts))

    def acc(self, data):
        return self.decode(INVERTER, REMOTE + ' 00 00 00 00 00 00 00', data)

    def test_capture(self):
        merged = {}
        for f in load_fixture():
            merged.update(self.decoder.decode_frame(f))
        for key in ('inverter', 'remote_base', 'remote_11', 'remote_80', 'bmk', 'remote_a0', 'remote_a1',
                    'remote_c1', 'remote_c2', 'remote_c3', 'pt1/0', 'pt1/1', 'pt1/2', 'pt2/0', 'pt3/0', 'pt3/1', 'pt3/2'):
            self.assertIn(key, merged)
        json.dumps(merged)
        self.assertEqual(merged['bmk']['bmk_ah_net']['value'], -2992)
        self.assertIsNone(merged['bmk']['state_of_charge']['value'])
        self.assertEqual(merged['remote_11']['shore_current']['value'], 20)

    def test_pt3(self):
        r = self.acc('C3 02 00 5E 1E 91 4D 7E 56 79 1B 36 0B 0D 59')['pt3/2']
        got = {k: v['value'] for k, v in r.items() if isinstance(v, dict)}
        self.assertEqual(got, {
            'pt_address': 2, 'pt_record_number': 94, 'pt_daily_energy': 3.0,
            'pt_max_daily_pv_volts': 145, 'pt_max_daily_pv_volts_time': 7.7,
            'pt_max_daily_battery_volts': 25.2, 'pt_max_daily_battery_volts_time': 8.6,
            'pt_min_daily_battery_volts': 24.2, 'pt_min_daily_battery_volts_time': 2.7,
            'pt_daily_time_operational': 5.4, 'pt_daily_ah': 110,
            'pt_peak_daily_power': 1300, 'pt_peak_daily_power_time': 8.9})

    def test_pt1_mode_bits(self):
        r = self.acc('C1 01 F3 00 00 F8 02 2D 03 5C 00 7B 10 FF 23 2C')['pt1/1']
        self.assertEqual(r['pt_off_on']['value'], 1)
        self.assertEqual(r['pt_off_on']['value_desc'], 'On')
        self.assertEqual(r['pt_mode']['value'], 1)
        self.assertEqual(r['pt_regulation']['value_desc'], 'MPPT On')
        self.assertEqual(r['pt_battery_temperature'], {
            'name': 'PT Battery Temperature', 'unit': '°C', 'value_desc': 'Shorted', 'value': None})
        self.assertEqual(r['pt_battery_power']['value'], round(24.8 * 55.7, 2))

    def test_rtr(self):
        self.assertEqual(self.acc('91 28')['rtr']['rtr_revision']['value'], 4.0)

    def test_poll_packet_number(self):
        r = self.decode(INVERTER, REMOTE + ' 00 00 00 1A 00 00 C0')['remote_c0/2']
        self.assertEqual(r['pt_packet_number']['value'], 3)

    def test_signed(self):
        r = self.decode(INVERTER)['inverter']
        self.assertEqual(r['inverter_dc_current']['value'], -10)
        self.assertEqual(r['inverter_ac_input_current']['value'], -5)
        bmk = '81 50 04 C4 {} 00 00 00 00 80 00 00 00 00 00 0A 01'
        r = self.acc(bmk.format('FF FF'))['bmk']
        self.assertEqual(r['bmk_dc_current']['value'], -0.1)
        self.assertEqual(r['bmk_ah_net']['value'], -32768)
        self.assertEqual(self.acc(bmk.format('80 00'))['bmk']['bmk_dc_current']['value'], -3276.8)

    def test_voltage_factor(self):
        names = next(p for p in self.decoder.inverter['parameters'] if p['name'] == 'Inverter Model')['values']
        special = {'MSH4024M': 2, 'MM612': 1, 'MMS912E': 1, 'MS4448PAE': 4, 'RD1824': 2}
        for model, name in names.items():
            inv = bytearray.fromhex(INVERTER)
            inv[14] = model
            r = self.decoder.decode_frame([inv, bytes.fromhex(REMOTE)])['remote_base']
            # The voltage is the last two digits of each model name
            digits = ''.join(filter(str.isdigit, name))[-2:]
            factor = int(digits) / 12
            self.assertEqual(r['float_voltage']['value'], round(13.2 * factor, 1), name)
            if name in special:
                self.assertEqual(factor, special[name])
            self.assertEqual(r['low_battery_cut_out']['value'], 38.4 if factor == 4 else 19.2, name)

    def test_unknown_model_omits_scaled(self):
        with self.assertLogs('magnum-serial2mqtt', 'WARNING'):
            r = self.decode(INVERTER.replace(' 67 ', ' C8 '), REMOTE)['remote_base']
        self.assertNotIn('float_voltage', r)
        self.assertIn('shore_current', r)

    def test_battery_type(self):
        r = self.decode(INVERTER, REMOTE)['remote_base']
        self.assertEqual(r['battery_type']['value'], 'Custom')
        self.assertEqual(r['absorb_voltage']['value'], 29.0)
        r = self.decode(INVERTER, REMOTE.replace(' 91 ', ' 04 '))['remote_base']
        self.assertEqual(r['battery_type']['value_desc'], 'Flooded')

    def test_16_byte_inverter(self):
        r = self.decode(INVERTER[:47], REMOTE + ' 00 00')
        self.assertEqual(r['inverter']['inverter_dc_voltage']['value'], 25.0)
        self.assertNotIn('inverter_stack_mode', r['inverter'])
        self.assertNotIn('inverter_ac_frequency', r['inverter'])
        self.assertIn('remote_base', r)

    def test_delays(self):
        r = self.decode(INVERTER, REMOTE + ' 00 5A 05 78 05 8A A2')['remote_a2']
        self.assertEqual(r['gen_amps_start_delay']['value'], 120)
        self.assertEqual(r['gen_amps_stop_delay']['value'], 600)

    def test_accessory_is_not_a_remote(self):
        bmk = '81 50 04 C4 00 00 00 00 00 00 00 00 00 00 00 00 0A 01'
        self.assertEqual(set(self.decode(INVERTER, bmk)), {'inverter', 'bmk'})

    def test_merged_bursts(self):
        self.decode(INVERTER)
        remote = REMOTE + ' 00 00 00 08 00 00 C0'
        pt1 = 'C1 00 11 00 00 FB 00 C5 05 04 00 7D 10 98 23 2C'
        want = {'inverter', 'remote_base', 'remote_c0/0', 'pt1/0'}
        self.assertEqual(set(self.decode(INVERTER, remote + pt1)), want)
        self.assertEqual(set(self.decode(INVERTER + remote, pt1)), want)

    def test_noise_dropped(self):
        self.assertEqual(self.decode('00 01 02'), {})
        self.assertEqual(set(self.decode(INVERTER, '00 01 02')), {'inverter'})
        self.assertEqual(set(self.acc('C1 00 11')), {'inverter', 'remote_base'})

    def established(self):
        self.decoder = serial2mqtt.Decoder(self.decoder_spec)
        for _ in range(12):
            result = self.decode(INVERTER, REMOTE)
        self.assertEqual(set(result), {'inverter', 'remote_base'})

    def test_model_must_repeat(self):
        self.decoder = serial2mqtt.Decoder(self.decoder_spec)
        for _ in range(9):
            self.assertEqual(self.decode(INVERTER, REMOTE), {})
        self.established()
        # Frames with another model, known or not, are dropped
        for model in ('C1', 'FF', 'F3', '69'):
            self.assertEqual(self.decode(INVERTER.replace(' 67 ', f' {model} '), REMOTE), {})
            self.assertEqual(set(self.decode(INVERTER, REMOTE)), {'inverter', 'remote_base'})
        # ...unless the inverter was really replaced
        for _ in range(10):
            result = self.decode(INVERTER.replace(' 67 ', ' 73 '), REMOTE)
        self.assertEqual(result['inverter']['inverter_model']['value_desc'], 'MS4448PAE')
        self.assertEqual(result['remote_base']['float_voltage']['value'], 52.8)

    def test_new_segment_must_repeat(self):
        self.established()
        ags = 'A1 20 00 00 F5 00'
        with unittest.mock.patch.object(serial2mqtt.time, 'monotonic') as clock:
            # Too far apart
            for clock.return_value in (1000, 1100, 1200):
                self.assertNotIn('ags1', self.decode(INVERTER, REMOTE, ags))
            # A real one, and it then stays accepted
            clock.return_value = 1210
            self.assertIn('ags1', self.decode(INVERTER, REMOTE, ags))
            clock.return_value = 9000
            self.assertIn('ags1', self.decode(INVERTER, REMOTE, ags))

    def test_frame_starts_with_inverter(self):
        self.assertEqual(self.decode('A1 20 00 00 F5 00'), {})
        self.assertEqual(self.decode('A1 20 00 00 F5 00', INVERTER), {})

    def test_16_bit_fields(self):
        self.assertEqual(serial2mqtt.get_raw(b'\x12\x34', {'byte': '0-1', 'bit': '3-15', 'type': 'uint16'}), 0x1234 >> 3)

    def test_spec_validation(self):
        def spec(**change):
            s = serial2mqtt.load_spec(SPEC)
            s[0]['parameters'][0].update(change)
            return s
        for change in ({'type': 'unit8'}, {'byte': 40}, {'name': 'Inverter Fault'}, {'bit': '3-9'}):
            with self.assertRaises(serial2mqtt.SpecError):
                serial2mqtt.check_spec(spec(**change))
        bad = serial2mqtt.load_spec(SPEC)
        bad[2][11] = bad[2].pop('11')
        with self.assertRaises(serial2mqtt.SpecError):
            serial2mqtt.check_spec(bad)

    def test_no_text_reads_as_unknown(self):
        # HomeAssistant takes the text "None" to mean that the state is unknown
        for _, segment in serial2mqtt.spec_segments(self.decoder_spec):
            for param in segment.get('parameters', []):
                self.assertNotIn('None', param.get('values', {}).values(), param['name'])

    def test_pt_battery_sensor_missing(self):
        for raw, desc in (('98', 'Not Connected'), ('97', 'Shorted')):
            r = self.acc(f'C1 01 F3 00 00 F8 02 2D 03 5C 00 7B 10 {raw} 98 97')['pt1/1']
            self.assertIsNone(r['pt_battery_temperature']['value'])
            self.assertEqual(r['pt_battery_temperature']['value_desc'], desc)
            # The other sensors can really be this hot
            self.assertEqual(r['pt_inductor_temperature']['value'], 152)
            self.assertEqual(r['pt_fet_temperature']['value'], 151)
        r = self.acc('C1 01 F3 00 00 F8 02 2D 03 5C 00 7B 10 19 23 2C')['pt1/1']
        self.assertEqual(r['pt_battery_temperature']['value'], 25)

    def test_discovery(self):
        r = self.acc('C1 01 F3 00 00 F8 02 2D 03 5C 00 7B 10 FF 23 2C')
        path, c = serial2mqtt.discovery_config('MAGNUM', 'MAGNUM/status', 'pt1/1', 'PT1', 'pt_battery_power', r['pt1/1']['pt_battery_power'])
        self.assertEqual(path, 'magnum/magnum_pt1_1_pt_battery_power')
        self.assertEqual(c['unique_id'], 'magnum_pt1_1_pt_battery_power')
        self.assertEqual(c['state_topic'], 'MAGNUM/pt1/1')
        self.assertEqual(c['device_class'], 'power')
        self.assertEqual(c['value_template'], '{{ (value_json.pt_battery_power | default({})).value }}')


class Bus:
    '''A simulated RS-485 network on a pty.'''

    def __init__(self):
        self.master, self.slave = pty.openpty()
        tty.setraw(self.master)
        tty.setraw(self.slave)
        self.port = os.ttyname(self.slave)
        self.quiet = threading.Event()
        self.done = threading.Event()
        self.frames = [f for f in load_fixture() if len(f) == 3]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        count = 0
        while not self.done.wait(0.075):
            if self.quiet.is_set():
                continue
            for index, burst in enumerate(self.frames[count % len(self.frames)]):
                if index:
                    time.sleep(0.012)
                os.write(self.master, burst)
            count += 1

    def close(self):
        self.done.set()
        self.thread.join()
        os.close(self.master)
        os.close(self.slave)


class SerialTest(unittest.TestCase):
    def test_survives_silence(self):
        bus = Bus()
        self.addCleanup(bus.close)
        frames, stop = queue.Queue(), threading.Event()
        watcher = serial2mqtt.SerialWatcher(bus.port, frames, stop, silence=0.5, retry=0.1)
        bus.quiet.set()
        with self.assertLogs('magnum-serial2mqtt', 'INFO') as logs:
            watcher.start()
            time.sleep(1.2)         # silent at startup, long enough to re-open
            for _ in range(2):
                bus.quiet.clear()
                time.sleep(1.5)
                bus.quiet.set()
                time.sleep(0.3)     # shorter than the re-open limit
                self.assertTrue(watcher.is_alive())
                got = [frames.get() for _ in range(frames.qsize())]
                self.assertGreater(len(got), 8)
                good = [f for f in got if len(f) == 3 and len(f[0]) == 20 and len(f[1]) == 21]
                self.assertGreater(len(good), len(got) * 0.8)
            stop.set()
            watcher.join(2)
        self.assertFalse(watcher.is_alive())
        self.assertTrue(any('No serial data' in line for line in logs.output))


@unittest.skipUnless(shutil.which('mosquitto') and shutil.which('mosquitto_sub'), 'needs mosquitto')
class MqttTest(unittest.TestCase):
    def start_broker(self):
        proc = subprocess.Popen(['mosquitto', '-c', str(self.conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        return proc

    def collect(self, seconds, *extra):
        out = subprocess.run(['mosquitto_sub', '-h', '127.0.0.1', '-p', str(self.port), '-u', 'magnum-serial2mqtt', '-P', 'secret', '-t', '#',
                              '-W', str(seconds), '-F', '%r %t %p', *extra], capture_output=True, text=True).stdout
        return [line.split(' ', 2) for line in out.splitlines()]

    def test_end_to_end(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        subprocess.run(['mosquitto_passwd', '-b', '-c', str(tmp / 'pw'), 'magnum-serial2mqtt', 'secret'], check=True, capture_output=True)
        self.conf = tmp / 'm.conf'
        self.conf.write_text(f'listener {self.port} 127.0.0.1\nallow_anonymous false\npassword_file {tmp}/pw\n')
        bus = Bus()
        self.addCleanup(bus.close)

        # The broker isn't up yet: the first connection must be retried too
        app = subprocess.Popen([sys.executable, str(SCRIPT), '-b', '127.0.0.1', '--mqtt-port', str(self.port), '-r', '-s', str(SPEC),
                                '-p', bus.port, '--username', 'magnum-serial2mqtt', '--ha-discovery', '--stale', '2'],
                               env={**os.environ, 'MAGNUM_MQTT_PASSWORD': 'secret'}, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (app.kill(), app.wait(), app.stderr.close()))
        time.sleep(1.5)
        broker = self.start_broker()
        time.sleep(4)

        live = [m for m in self.collect(3) if m[0] == '0']
        topics = [m[1] for m in live]
        self.assertIn('MAGNUM/inverter', topics)
        for unit in '012':          # no unit may starve another
            self.assertIn(f'MAGNUM/pt1/{unit}', topics)
        self.assertLessEqual(topics.count('MAGNUM/inverter'), 4)

        broker.terminate()
        broker.wait()
        time.sleep(1)
        self.start_broker()
        time.sleep(5)
        after = {m[1]: m[2] for m in self.collect(2)}
        self.assertIn('MAGNUM/inverter', after)
        self.assertEqual(after['MAGNUM/status'], 'online')
        self.assertIn('homeassistant/sensor/magnum/magnum_bmk_bmk_dc_power/config', after)

        bus.quiet.set()
        time.sleep(3)
        self.assertEqual({m[1]: m[2] for m in self.collect(1)}['MAGNUM/status'], 'offline')
        bus.quiet.clear()
        time.sleep(1)
        self.assertEqual({m[1]: m[2] for m in self.collect(1)}['MAGNUM/status'], 'online')

        app.send_signal(signal.SIGTERM)
        self.assertEqual(app.wait(5), 0)
        self.assertEqual({m[1]: m[2] for m in self.collect(1)}['MAGNUM/status'], 'offline')


if __name__ == '__main__':
    unittest.main()

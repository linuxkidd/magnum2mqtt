#!/usr/bin/env python3
'''
Magnum Energy Inverter/Charger Network Decoder
by Michael J. Kidd
https://github.com/linuxkidd/

- Provides decoded packet data to MQTT in JSON format.
- Optional HomeAssistant MQTT Discovery ( --ha-discovery ).

Includes decode capacity for:
    Magnum inverter/chargers
    Magnum Remote ( RC, ARC, RTR, ARTR )
    Magnum Battery Monitor Kit ( BMK )
    Magnum Auto Gen Start ( AGS )
    Magnum Solar Charger ( PT-100 )
    Magnum AC Load Distributor ( ACLD-40 )
      - but not the remote config protocol for ACLD
      - The ACLD remote config segment is not documented

For command line option help, please run with --help.

Magnum Packet Details:
    RS-485, 19.2kbaud, No parity, 8 data bits, 1 stop bit
    Packet format:
        1: Inverter/Charger is primary and sends its data segment once
           every 100ms
        2: After Inverter/Charger segment + ~10ms, remote sends its
           segment, along with any accessory specific settings that need
           transmitting.
        3: Next, accessories will send a segment. Timing and frequency
           depend on the accessory.
    Scope view of a sample packet:
               10ms gap                 8 to 14ms gap
      _________   v  ____________________   v   __________________________
    _|inverter |____|remote + acc config |_____|AGS, BMK, RTR, PT or ACLD |__

'''
import argparse
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time

import serial
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

log = logging.getLogger('magnum-serial2mqtt')

# Gap between bytes ( ms ) which starts a new segment within a frame.
SEGMENT_GAP = 7
# Gap between bytes ( ms ) which starts a new frame.  The longest documented
# gap inside a frame is 18ms ( RTR ).  A full frame with a BMK or PT reply
# only leaves ~45ms idle, so this must sit well below that.
FRAME_GAP = 30
# Longest possible sane frame.  Anything longer is line noise.
MAX_FRAME_BYTES = 256

# The protocol has no checksum, so a misaligned burst can look valid.  Only
# trust what repeats: consecutive frames needed to accept an inverter model...
MODEL_CONFIRM = 10
# ...and sightings needed, within this many seconds, to accept a new segment.
# The slowest known ones repeat about every 20 seconds.
SEGMENT_CONFIRM = 3
SEGMENT_WINDOW = 120

REMOTE_BASE_LEN = 14
REMOTE_FULL_LEN = 21
REMOTE_OLD_LEN = 16

UINT = re.compile(r'uint(\d+)$')


class SpecError(Exception):
    pass


def parameterize_string(string):
    return string.translate(str.maketrans(' /-', '___', '()')).lower()


def parse_range(value):
    '''Turn 4 or "4-5" into (4, 4) or (4, 5).'''
    first, _, last = str(value).partition('-')
    return int(first), int(last or first)


def load_spec(path):
    with open(path, 'r', encoding='utf-8') as specfile:
        try:
            spec = YAML(typ='safe', pure=True).load(specfile)
        except YAMLError as err:
            raise SpecError(str(err)) from err
    check_spec(spec)
    return spec


def spec_segments(spec):
    for section in spec:
        if 'keyfield' in section:
            for key, segment in section.items():
                if key != 'keyfield':
                    yield key, segment
        else:
            yield None, section


def check_spec(spec):
    '''Fail at startup, rather than publish bad data from a bad spec.'''
    if not isinstance(spec, list) or len(spec) != 4:
        raise SpecError('expected 4 sections: inverter, remote, remote accessory, accessory')
    for key, segment in spec_segments(spec):
        name = segment['name']
        if key is not None and not (isinstance(key, str) and re.fullmatch('[0-9A-F]{2}', key)):
            raise SpecError(f'{name}: key {key!r} must be a quoted 2 digit hex string')
        size = max(segment.get('lengths', [segment.get('bytes', 0)]))
        seen = set()
        for param in segment.get('parameters', []):
            pname = param['name']
            if pname in seen:
                raise SpecError(f'{name}: duplicate parameter {pname}')
            seen.add(pname)
            ptype = param['type']
            if not (UINT.match(ptype) or ptype in ('int8', 'int16', 'bit', 'delay')):
                raise SpecError(f'{name}: {pname}: unknown type {ptype}')
            first, last = parse_range(param['byte'])
            if last < first or last >= size:
                raise SpecError(f'{name}: {pname}: byte {param["byte"]} is outside the segment')
            if 'bit' in param:
                low, high = parse_range(param['bit'])
                if high < low or high >= (last - first + 1) * 8:
                    raise SpecError(f'{name}: {pname}: bad bit range {param["bit"]}')


def get_raw(data, param):
    first, last = parse_range(param['byte'])
    raw = int.from_bytes(data[first:last + 1], 'big')
    if 'bit' in param:
        low, high = parse_range(param['bit'])
        raw = (raw >> low) & ((1 << (high - low + 1)) - 1)
    elif param['type'] in ('int8', 'int16'):
        bits = (last - first + 1) * 8
        if raw >= 1 << (bits - 1):
            raw -= 1 << bits
    elif param['type'] == 'delay':
        # Top bit set: remaining bits are minutes.  Clear: seconds.
        raw = (raw & 0x7f) * 60 if raw & 0x80 else raw
    return raw


def decimal_places(scale):
    text = str(scale)
    return len(text.partition('.')[2]) if '.' in text else 0


def voltage_factor(model):
    '''System voltage as a multiple of 12V.  Ranges are from the protocol doc.'''
    if model <= 50:
        return 1
    if model <= 107:
        return 2
    if model < 150:
        return 4
    return None


class Decoder:
    def __init__(self, spec, model_confirm=MODEL_CONFIRM, segment_confirm=SEGMENT_CONFIRM):
        self.inverter, self.remote, self.remote_acc, self.accessory = spec
        self.model_confirm = model_confirm
        self.segment_confirm = segment_confirm
        self.inverter_len = None
        self.factor = None
        self.model = None
        self.candidate = None       # a model which isn't accepted yet...
        self.candidate_count = 0    # ...and its number of consecutive frames
        self.confirmed = set()
        self.sightings = {}         # times at which unconfirmed segments were seen

    # -- plausibility ------------------------------------------------------

    def _check_model(self, model):
        '''True if this is the established inverter model.'''
        if model == self.model:
            self.candidate = None
            return True
        if model != self.candidate:
            self.candidate = model
            self.candidate_count = 0
        self.candidate_count += 1
        if self.candidate_count < self.model_confirm:
            log.debug('Dropped frame: inverter model %d is not confirmed', model)
            return False
        self.model = model
        self.candidate = None
        self.factor = voltage_factor(model)
        if self.factor is None:
            log.warning('Unknown inverter model %d: system voltage dependent values are omitted', model)
        return True

    def _check_segment(self, key):
        '''True once a segment has been seen often enough to be real.'''
        if key in self.confirmed:
            return True
        now = time.monotonic()
        seen = [t for t in self.sightings.get(key, []) if now - t < SEGMENT_WINDOW] + [now]
        if len(seen) < self.segment_confirm:
            self.sightings[key] = seen
            return False
        self.sightings.pop(key, None)
        self.confirmed.add(key)
        return True

    # -- framing -----------------------------------------------------------

    def _accessory_len(self, buf):
        segment = self.accessory.get('{0:02X}'.format(buf[0]))
        return segment['bytes'] if segment else None

    def _split(self, buf, first):
        '''
        Split one on-the-wire burst into (kind, bytes) segments, or return
        None if it's not entirely made of valid ones.  USB buffering can hide
        the gap between two senders, so a burst may hold more than one.
        '''
        if not buf:
            return []
        options = []
        length = self._accessory_len(buf)
        if first:
            # A frame always starts with the inverter
            if len(buf) in self.inverter['lengths']:
                options.append(('inverter', len(buf)))
            elif self.inverter_len and len(buf) > self.inverter_len:
                options.append(('inverter', self.inverter_len))
        elif length and len(buf) >= length:
            options.append(('accessory', length))
        elif buf[0] & 0xf0 == 0:
            # Only the low 4 bits of the first remote byte are ever used
            options.extend(('remote', length) for length in (REMOTE_FULL_LEN, REMOTE_OLD_LEN, REMOTE_BASE_LEN)
                           if len(buf) >= length)
        for kind, length in options:
            rest = self._split(buf[length:], False)
            if rest is not None:
                return [(kind, buf[:length])] + rest
        return None

    # -- decoding ----------------------------------------------------------

    def decode_frame(self, bursts):
        '''Return {"segment" or "segment/unit": data} for one frame.'''
        result = {}
        for index, burst in enumerate(bursts):
            segments = self._split(bytes(burst), index == 0)
            if segments is None:
                log.debug('Dropped invalid data: %s', bytes(burst).hex(' '))
                if index == 0:
                    # Without a good first segment, the rest can't be trusted
                    return result
                continue
            if index == 0 and not self._check_model(segments[0][1][14]):
                return result
            for kind, data in segments:
                self._decode_segment(kind, data, result)
        return {key: data for key, data in result.items() if self._check_segment(key)}

    def _decode_segment(self, kind, data, result):
        if kind == 'inverter':
            self.inverter_len = len(data)
            self._add(result, self.inverter, data)
        elif kind == 'remote':
            self._add(result, self.remote, data[:REMOTE_BASE_LEN])
            if len(data) == REMOTE_FULL_LEN:
                extra = data[REMOTE_BASE_LEN:]
                segment = self.remote_acc.get('{0:02X}'.format(extra[self.remote_acc['keyfield']]))
                if segment:
                    self._add(result, segment, extra)
        else:
            self._add(result, self.accessory['{0:02X}'.format(data[0])], data)

    def _add(self, result, segment, data):
        decoded = {'name': segment['name'], 'pkttime': time.time()}
        for param in segment.get('parameters', []):
            self._decode_param(param, data, decoded)
        add_calculated(decoded)

        key = parameterize_string(segment['name'])
        for unit in ('pt_address', 'pt_unit_number'):
            if unit in decoded:
                key += '/{0}'.format(decoded[unit]['value'])
                break
        result[key] = decoded

    def _decode_param(self, param, data, decoded):
        last = parse_range(param['byte'])[1]
        if len(data) <= last or len(data) < param.get('minlen', 0):
            return

        raw = get_raw(data, param)
        alt = param.get('alt')
        if alt and raw > alt['level']:
            # This field holds a different parameter above the given level
            decoded[parameterize_string(param['name'])] = {
                'name': param['name'], 'value_desc': alt['value'], 'value': alt['value']}
            param = alt

        entry = {'name': param['name']}
        if 'unit' in param:
            entry['unit'] = param['unit']

        if raw in param.get('special', {}):
            # A status, not a measurement
            entry['value_desc'] = param['special'][raw]
            entry['value'] = None
        else:
            value = raw
            places = 0
            if 'scale' in param:
                places = decimal_places(param['scale'])
                value = round(value * param['scale'], places)
            if param.get('scaled'):
                if self.factor is None:
                    return
                # Low Battery Cut Out isn't scaled to 12V numbers, but
                # its 48V values are sent as half of the real one.
                factor = self.factor
                if param['scaled'] == 'lbco':
                    factor = 2 if factor == 4 else 1
                value = round(value * factor, places)
            if value in param.get('values', {}):
                entry['value_desc'] = param['values'][value]
            entry['value'] = value
        decoded[parameterize_string(param['name'])] = entry


def add_calculated(decoded):
    '''Add power values which are the product of two others.'''
    for name, unit, volts, amps in (
            ('BMK DC Power',      'W',  'bmk_dc_voltage',      'bmk_dc_current'),
            ('PT Battery Power',  'W',  'pt_battery_voltage',  'pt_battery_current'),
            ('Inverter DC Power', 'W',  'inverter_dc_voltage', 'inverter_dc_current'),
            ('Inverter AC In VA', 'VA', 'ac_input_voltage',    'inverter_ac_input_current')):
        if volts in decoded and amps in decoded:
            decoded[parameterize_string(name)] = {
                'name': name, 'unit': unit,
                'value': round(decoded[volts]['value'] * decoded[amps]['value'], 2)}


class SerialWatcher(threading.Thread):
    '''Collects frames, as lists of bursts, from the serial port.'''

    def __init__(self, port, frames, stop, silence=10, retry=5):
        super().__init__(name='serial', daemon=True)
        self.port = port
        self.frames = frames
        self.stop = stop
        self.silence = silence
        self.retry = retry

    def run(self):
        while not self.stop.is_set():
            try:
                # exclusive: a second reader would steal bytes from this one
                with serial.Serial(port=self.port, baudrate=19200, bytesize=8,
                                   timeout=0.05, exclusive=True) as ser:
                    log.info('Opened %s', self.port)
                    self.read_frames(ser)
            except (serial.SerialException, OSError) as err:
                log.error('Serial port %s: %s. Retrying in %s seconds', self.port, err, self.retry)
            self.stop.wait(self.retry)

    def read_frames(self, ser):
        '''Read until stopped, or until the line has gone silent.'''
        frame = None        # None until the first gap between frames is seen
        last = time.monotonic()
        while not self.stop.is_set():
            data = ser.read(1)
            now = time.monotonic()
            gap = (now - last) * 1000

            if gap > FRAME_GAP:
                if frame:
                    self.emit(frame)
                frame = []

            if not data:
                if now - last > self.silence:
                    log.warning('No serial data received in %s seconds. Re-opening %s', self.silence, self.port)
                    return
                continue

            last = now
            if frame is None:
                continue
            if not frame or gap > SEGMENT_GAP:
                frame.append(bytearray())
            frame[-1] += data
            if sum(map(len, frame)) > MAX_FRAME_BYTES:
                log.warning('No gaps in serial data, resynchronizing')
                frame = None

    def emit(self, frame):
        try:
            self.frames.put_nowait(frame)
        except queue.Full:
            log.warning('Decoder is not keeping up, dropped a frame')


class Publisher:
    def __init__(self, args, password):
        import paho.mqtt.client as mqtt
        self.topic = args.topic
        self.retain = args.retain
        self.interval = args.interval
        self.discovery = args.discovery_prefix if args.ha_discovery else None
        self.status_topic = f'{args.topic}/status'
        self.last = {}
        self.discovered = set()
        self.online = False
        self.reset = threading.Event()

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.will_set(self.status_topic, 'offline', qos=1, retain=True)
        self.client.reconnect_delay_set(1, 30)
        if args.username:
            self.client.username_pw_set(args.username, password)
        if args.tls or args.ca_file:
            self.client.tls_set(ca_certs=args.ca_file)
        # connect_async + loop_start: retries the first connection as well as
        # any lost later on
        self.client.connect_async(args.broker, port=args.mqtt_port or (8883 if args.tls or args.ca_file else 1883))
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error('MQTT connection refused: %s', reason_code)
        else:
            log.info('MQTT connected')
            self.reset.set()

    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning('MQTT disconnected: %s', reason_code)

    def ready(self):
        '''True if connected.  Starts from scratch after each new connection.'''
        if self.reset.is_set():
            self.reset.clear()
            self.last.clear()
            self.discovered.clear()
            self.online = None
        return self.client.is_connected()

    def set_online(self, online):
        '''Online means decoded data is arriving, not just that we're running.'''
        if self.ready() and online != self.online:
            self.client.publish(self.status_topic, 'online' if online else 'offline', qos=1, retain=True)
            self.online = online

    def due(self, key, interval):
        now = time.monotonic()
        if key in self.last and now - self.last[key] < interval:
            return False
        self.last[key] = now
        return True

    def send(self, decoded):
        if not self.ready():
            return
        for key, data in decoded.items():
            if self.due(key, self.interval):
                if self.discovery:
                    self.send_discovery(key, data)
                self.client.publish(f'{self.topic}/{key}', json.dumps(data), retain=self.retain)

    def send_system(self):
        try:
            import psutil
        except ImportError:
            return
        if self.ready() and self.due('sys', 60):
            self.client.publish(f'{self.topic}/sys', json.dumps({
                'name': 'sysdata',
                'pkttime': int(time.time()),
                'cpu_usage': psutil.cpu_percent(),
                'memory': psutil.virtual_memory()._asdict()}), retain=self.retain)

    def send_discovery(self, key, data):
        # Remote C0 is the remote polling every possible PT address in turn
        if key.startswith('remote_c0'):
            return
        for field, entry in data.items():
            if not isinstance(entry, dict) or (key, field) in self.discovered:
                continue
            # The remote's clock, and the address already in the device name
            if field.startswith('remote_time') or field == 'pt_address':
                continue
            self.discovered.add((key, field))
            path, config = discovery_config(self.topic, self.status_topic, key, data['name'], field, entry)
            self.client.publish(f'{self.discovery}/sensor/{path}/config', json.dumps(config), retain=True)

    def close(self):
        self.set_online(False)
        self.client.disconnect()
        self.client.loop_stop()


UNIT_CLASSES = {'V': 'voltage', 'A': 'current', 'W': 'power', 'VA': 'apparent_power', 'Hz': 'frequency',
                '°C': 'temperature', '°F': 'temperature', 'kWh': 'energy',
                'h': 'duration', 'min': 'duration', 's': 'duration'}


def discovery_config(topic, status_topic, key, segment, field, entry):
    '''Return the discovery topic path ( node/object ) and config of one field.'''
    base = re.sub(r'[^a-zA-Z0-9_]+', '_', topic).lower()
    slug = key.replace('/', '_')
    uid = f'{base}_{slug}_{field}'
    unit = key.partition('/')[2]
    config = {
        'name': entry['name'],
        'unique_id': uid,
        'state_topic': f'{topic}/{key}',
        'availability_topic': status_topic,
        'origin': {'name': 'magnum-serial2mqtt', 'support_url': 'https://github.com/linuxkidd/magnum2mqtt'},
        'device': {
            'identifiers': [f'{base}_{slug}'],
            'name': f'Magnum {segment}' + (f' {unit}' if unit else ''),
            'manufacturer': 'Magnum Energy'}}
    if 'unit' in entry:
        config['value_template'] = f"{{{{ (value_json.{field} | default({{}})).value }}}}"
        config['unit_of_measurement'] = entry['unit']
        if entry['unit'] in UNIT_CLASSES:
            config['device_class'] = UNIT_CLASSES[entry['unit']]
        elif field == 'state_of_charge':
            config['device_class'] = 'battery'
        # HomeAssistant doesn't allow 'measurement' for energy
        config['state_class'] = 'total_increasing' if entry['unit'] == 'kWh' else 'measurement'
    else:
        config['value_template'] = (f"{{% set f = value_json.{field} | default({{}}) %}}"
                                    "{{ f.value_desc | default(f.value) }}")
    if key.startswith('remote_'):
        config['entity_category'] = 'diagnostic'
    return f'{base}/{uid}', config


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Publish Magnum Energy network data to MQTT')
    parser.add_argument("-b", "--broker",   default="",                            help="MQTT Broker to publish to")
    parser.add_argument("-d", "--debug",    default=0, type=int, choices=[0, 1, 2], help="debug data: 1 = raw frames, 2 = also decoded")
    parser.add_argument("-i", "--interval", default=1, type=float,                 help="MQTT update interval ( default 1 second )")
    parser.add_argument("-p", "--port",     default="/dev/ttyUSB0",                help="communications port descriptor, e.g /dev/ttyUSB0 or COM1")
    parser.add_argument("-r", "--retain",   action='store_true',                   help="MQTT Retain?")
    parser.add_argument("-s", "--specfile", default="/etc/magnum/magnum-spec.yml", help="Magnum Protocol Spec File")
    parser.add_argument("-t", "--topic",    default="MAGNUM",                      help="MQTT topic prefix")
    parser.add_argument("--mqtt-port",      type=int,                              help="MQTT Broker port ( default 1883, or 8883 with TLS )")
    parser.add_argument("--username",       default=os.environ.get('MAGNUM_MQTT_USERNAME'),
                        help="MQTT username ( or MAGNUM_MQTT_USERNAME in the environment ). "
                             "The password is only read from MAGNUM_MQTT_PASSWORD or --password-file")
    parser.add_argument("--password-file",                                         help="file holding the MQTT password")
    parser.add_argument("--tls",            action='store_true',                   help="connect to the MQTT Broker with TLS")
    parser.add_argument("--ca-file",                                               help="CA certificate for the MQTT Broker, implies --tls")
    parser.add_argument("--stale",          default=30, type=float,                help="report offline after this many seconds without valid data ( default 30 )")
    parser.add_argument("--ha-discovery",   action='store_true',                   help="publish HomeAssistant MQTT Discovery messages")
    parser.add_argument("--discovery-prefix", default="homeassistant",             help="HomeAssistant discovery topic prefix")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format='%(levelname)s: %(message)s', stream=sys.stderr)

    try:
        decoder = Decoder(load_spec(args.specfile))
        password = os.environ.get('MAGNUM_MQTT_PASSWORD')
        if args.password_file:
            with open(args.password_file, 'r', encoding='utf-8') as pwfile:
                password = pwfile.read().rstrip('\r\n')
    except (OSError, SpecError) as err:
        log.error('%s', err)
        return 1

    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())

    try:
        publisher = Publisher(args, password) if args.broker else None
    except (OSError, ValueError) as err:
        log.error('MQTT setup failed: %s', err)
        return 1

    frames = queue.Queue(maxsize=100)
    watcher = SerialWatcher(args.port, frames, stop)
    watcher.start()

    status = 0
    last_good = None
    while not stop.is_set():
        if not watcher.is_alive():
            log.error('Serial reader died, exiting')
            status = 1
            break
        try:
            frame = frames.get(timeout=0.5)
        except queue.Empty:
            decoded = {}
        else:
            if args.debug > 0:
                print("|".join(burst.hex(' ').upper() for burst in frame), flush=True)
            decoded = decoder.decode_frame(frame)
            if args.debug > 1:
                print(json.dumps(decoded), flush=True)

        now = time.monotonic()
        if decoded:
            last_good = now
        if publisher:
            publisher.set_online(last_good is not None and now - last_good < args.stale)
            publisher.send(decoded)
            publisher.send_system()

    stop.set()
    if publisher:
        publisher.close()
    return status


if __name__ == "__main__":
    sys.exit(main())

# Magnum 2 MQTT
A tool for monitoring a Magnum inverter using Python3 and a RS-485 to serial converter, then publishing that data to an MQTT broker.

### Credits
Prior work in this arena from:
* Chris (aka user cpfl) Midnightsolar forum.
* Paul Alting van Geusau
* [Liam O'Brien](https://github.com/finderman2/MagnasineMagPy)

### Backstory
Code from earlier versions of the repostiory based heavily on work by Liam O'Brien and others noted above.

This version is a complete rewrite:
* Now uses a protocol definition file and interpreter model.
* Changed the Serial data collection to provide better synchronization to the on-the-wire protocol
* Moved the Serial collection a separate thread.
* Added better 'junk' packet rejection.

### Known issues
* PT-100 `mode` ( Accessory segment `0xC1`, byte 2 ): values 0 and 1 are seen in practice, but aren't documented.
  The bit positions used are the documented order ( on/off, mode, regulation ), which matches captured data.
* PT-100 settings `PT Power Save Time` and `PT Charge Rate` ( Remote `0xC1` / `0xC2`, byte 5 ): the top bits appear to hold something else
  ( possibly the PT unit number ), so these values may be wrong.
* `PT Nominal Battery Voltage` reads 1 on a 24V system. Its encoding isn't documented.
* ACLD Remote packet ( remote `0xD0` ) is not documented in the spec PDF file I have, thus not provided for in the spec file.

### Requirements
Python 3.8 or newer, and the packages in `requirements.txt`:
~~~
# apt install python3-serial python3-ruamel.yaml python3-paho-mqtt python3-psutil
~~~
or `pip install -r requirements.txt`. paho-mqtt must be version 2. psutil is optional.

### Usage
* Copy files from `/etc` and `/usr` to system with an RS-485 serial converter.
* Reload the systemd daemon:
  ~~~
  # systemctl daemon-reload
  ~~~
* Modify options in `/etc/default/magnum-serial2mqtt`. All options are shown by `magnum-serial2mqtt.py --help`. The main ones:

  | Option | Use |
  |---|---|
  | `-b BROKER` | MQTT Broker to publish to |
  | `-r` | Retain messages |
  | `-i INTERVAL` | Update interval in seconds, default 1 |
  | `-t TOPIC` | Topic prefix, default `MAGNUM` |
  | `--username`, `--password-file` | MQTT login. The username and password can also be set with `MAGNUM_MQTT_USERNAME` and `MAGNUM_MQTT_PASSWORD` in `/etc/default/magnum-serial2mqtt` |
  | `--tls`, `--ca-file` | Use TLS |
  | `--ha-discovery` | Publish HomeAssistant MQTT Discovery messages |
  | `--stale SECONDS` | Report offline after this long without valid data, default 30 |
  | `-d 1`, `-d 2` | Print raw frames, or raw and decoded frames |

* If you set a password there, protect the file: `chmod 600 /etc/default/magnum-serial2mqtt`
* Enable & Start the service, specifying the proper RS-485 serial device ( e.g. `ttyUSB0` )
  ~~~
  # systemctl enable --now magnum-serial2mqtt@ttyUSB0
  ~~~
  or, to use a name which doesn't change between boots:
  ~~~
  # systemctl enable --now "magnum-serial2mqtt@$(systemd-escape serial/by-id/usb-1a86_USB_Serial-if00-port0)"
  ~~~

The service runs as a temporary, unprivileged user in the `dialout` group. If serial ports belong to another group on your system, change `SupplementaryGroups` in the unit.

### Topics
* `MAGNUM/<segment>`, e.g. `MAGNUM/inverter`, `MAGNUM/bmk`
* `MAGNUM/<segment>/<unit>` for PT-100 segments, e.g. `MAGNUM/pt1/0`
* `MAGNUM/status`: `online` while valid data is arriving, otherwise `offline`. This is plain text, not JSON.
* `MAGNUM/sys`: host statistics, every 60 seconds, if psutil is installed

A `null` value means the device sent a status in place of a measurement. `value_desc` has the reason, e.g. `Think'n` or `Shorted`.

### HomeAssistant
Add `--ha-discovery` to `MAGNUM_SERIAL2MQTT_OPTS`, and connect HomeAssistant's MQTT integration to the same broker. Each segment ( and each PT-100 ) becomes a device,
with a sensor for each of its values. Sensors show as unavailable while `MAGNUM/status` is `offline`.

* Configs are retained at `homeassistant/sensor/magnum/magnum_<segment>_<field>/config`.
* The remote's clock and its PT-100 polls ( Remote `0xC0` ) aren't announced.
* If something else already announces these sensors, disable it first. Two publishers will overwrite each other.

### Upgrading from `magpi`
This project's script and service were named `magpi` before. To switch:
* Stop and disable the old service, e.g. `systemctl disable --now magpi@ttyUSB0`. Two services can't share a serial port.
* Move your options from `/etc/default/magpi` to `/etc/default/magnum-serial2mqtt`, and rename the variables:
  `MAGPIOPTS` is now `MAGNUM_SERIAL2MQTT_OPTS`, and `MAGPI_MQTT_*` is now `MAGNUM_MQTT_*`.
* Enable the new service as shown above, then remove the old `magpi.py`, `magpi@.service` and `/etc/default/magpi`.

MQTT topics and HomeAssistant entities are unchanged.

### Upgrading from the 2021 version
* The last part of each topic is no longer the serial port number, e.g. `MAGNUM/inverter/0` is now `MAGNUM/inverter`.
* Some fields were renamed, e.g. `dc_voltage` is now `inverter_dc_voltage`.
* On/off bits are now the numbers 0 and 1, not strings.
* Old retained topics stay on the broker until they're cleared.

### Tests
~~~
$ python3 -m unittest discover -s tests
~~~
These use a simulated serial network, and a private mosquitto broker if it's installed.

### Inverter Remote / Network port pinout:
Holding a 6 Pin RJ-11 connector with the tab facing away from you, cable dropping out of that connector toward you, here is the pin-out from left to right:
* 1 = NC
* 2 = (A+ 0-5V)
* 3 = (GND)
* 4 = NC
* 5 = (B- 7-12V)
* 6 = (14V w/respect to 3 as GND)

NOTE: Magnum cautions that Pin 6 voltage should NOT be used to power any accessories.

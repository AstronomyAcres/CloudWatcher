# CloudWatcher
Python code for sending Lunatico CloudWatcher data over MQTT

# Why?
There are a couple of other CloudWatcher python libraries available. However,
each of them I tried either didn't work at all, or were so strict in their
application of the protocol spec that they crashed at the first variation in
response from the CloudWatcher device, whether that was due to communication
error, or due to a different configuration from the original authors own unit.

The approach of this library is to process the received bytes based on the 
leading character of each block, and ignoring anything that is unexpected
or unknown.  This approach, in my opinion, is especially critical since
the CloudWatcher device may be responsible for the safety of your 
( potentially expensive ) equipment.

## Syntax Help:
```
usage: cw2mqtt.py [-h] [-b BROKER] [-e ELEVATION] [-i INTERVAL] [-p PORT] [-r] [-t TOPIC]
                  [-a {black,gray}] [-s SQM_REFERENCE]

options:
  -h, --help            show this help message and exit
  -b, --broker BROKER   MQTT Broker to publish to ( none: print to stdout )
  -e, --elevation ELEVATION
                        Elevation above Sea Level in Meters ( for relative atmospheric pressure
                        calculation )
  -i, --interval INTERVAL
                        MQTT update interval ( default 15 second )
  -p, --port PORT       Comm port descriptor, e.g /dev/ttyUSB0 or COM1
  -r, --retain          MQTT Retain?
  -t, --topic TOPIC     MQTT topic prefix
  -a, --anemometer {black,gray}
                        Anemometer model ( default black; gray is the original model )
  -s, --sqm-reference SQM_REFERENCE
                        SQReference for the MPSAS light sensor ( default 22; Lunatico's default is
                        19.6 )
```

Sensors that never answer ( e.g. no pressure sensor fitted ) are polled less
often, so they do not slow down every update.

## Installation:
```
git clone https://github.com/AstronomyAcres/CloudWatcher.git
cd CloudWatcher
make install
```

## Configuration:
1. Edit `/etc/default/cloudwatcher` with your favorite editor
  ( `make install` keeps this file once it exists )
2. Set the `OPTS=` parameters, excluding the Port ( `-p` ) option
3. Reload the SystemD daemon:
```
systemctl daemon-reload
```
4. Enable and start the SystemD unit file:
```
systemctl enable --now cloudwatcher@ttyUSB0
```
  - Note: Adjust the `ttyUSB0` port to match the port on which your CloudWatcher is connected
5. Check `systemctl` for any reported errors:
```
systemctl status cloudwatcher@ttyUSB0
```
  - Note: Again, use the correct port, in place of `ttyUSB0`



## Tests:
The tests use a simulated CloudWatcher on a fake serial port, so no hardware
is needed:
```
make test
```

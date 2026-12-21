all: distribution install

distribution: setup.py CloudWatcher/*
	python setup.py check
	python setup.py sdist
	python setup.py bdist_wheel

install:
	apt -y update
	apt -y install python3-serial python3-paho-mqtt
	pip3 install . --break-system-packages
	install -m 644 etc/systemd/system/cloudwatcher@.service /etc/systemd/system/
	# keep an existing configuration
	[ -e /etc/default/cloudwatcher ] || install -m 644 etc/default/cloudwatcher /etc/default/

test:
	python3 -m unittest discover -s tests -t .

clean:
	pip3 uninstall --yes CloudWatcher

"""Packaging for the CloudWatcher library and cw2mqtt"""
import re
from setuptools import setup

with open('CloudWatcher/__init__.py', encoding='utf-8') as init:
    VERSION = re.search(r'^__version__ = "([^"]+)"', init.read(), re.M).group(1)

setup(
    name='CloudWatcher',
    version=VERSION,
    description='CloudWatcher API to MQTT Publisher',
    url='https://github.com/AstronomyAcres/cloudwatcher-serial2mqtt-py',
    author='Michael J. Kidd',
    license='GPL-3.0',
    scripts=['CloudWatcher/cw2mqtt.py'],
    packages=['CloudWatcher'],
    install_requires=['pyserial', 'paho-mqtt'],
    python_requires='>=3.9',

    classifiers=[
        'Development Status :: 4 - Beta',
        'Intended Audience :: Science/Research',
        'Topic :: Scientific/Engineering :: Astronomy',
        'License :: OSI Approved :: GNU General Public License v3 (GPLv3)',
        'Operating System :: POSIX :: Linux',
        'Programming Language :: Python :: 3',
    ],
)

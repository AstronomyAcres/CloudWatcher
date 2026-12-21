"""Packaging for the CloudWatcher library and cw2mqtt"""
from setuptools import setup

setup(
    name='CloudWatcher',
    version='1.0.0',
    description='CloudWatcher API to MQTT Publisher',
    url='https://github.com/AstronomyAcres/CloudWatcher',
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

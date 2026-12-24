"""Small helpers shared by the core: lists, the mood quadrant, the configuration file."""

import os
import configparser
import time
from os import path
from pathlib import Path


def flatten_list(_2d_list):
    flat_list = []
    for element in _2d_list:
        if type(element) is list:
            for item in element:
                flat_list.append(item)
        else:
            flat_list.append(element)
    return flat_list


def mood_from_energy_valence(energy, valence):
    """Derive the categorical mood from (energy, valence) on Russell's circumplex.
    happy = high energy + high valence, energetic = high energy + low valence,
    calm = low energy + high valence, dark = low energy + low valence.
    Returns None if energy is None (can't place the point)."""
    if energy is None:
        return None
    v = valence if valence is not None else 0.5
    if energy > 0.5 and v > 0.5:
        return 'happy'
    if energy > 0.5:
        return 'energetic'
    if v > 0.5:
        return 'calm'
    return 'dark'


def get_config_file(filename):
    """Read a Mopidy configuration file from its Linux or macOS place."""
    config = configparser.ConfigParser()

    linux_path = "/etc/mopidy/" + filename
    mac_path = str(Path.home()) + "/.config/mopidy/" + filename
    config_path = None

    # Named by whoever starts the service: the Mopidy extension writes one per install.
    named = os.environ.get('O2M_CONF')
    if named and filename == 'o2m.conf':
        config_path = named
    elif path.exists(linux_path):
        config_path = linux_path
    elif path.exists(mac_path):
        config_path = mac_path
    else:
        print("not found")
        return None

    config.read(config_path)
    return config


def RateLimited(maxPerSecond):
    minInterval = 1.0 / float(maxPerSecond)

    def decorate(func):
        lastTimeCalled = [0.0]

        def rateLimitedFunction(*args, **kargs):
            elapsed = time.clock() - lastTimeCalled[0]
            leftToWait = minInterval - elapsed
            if leftToWait > 0:
                time.sleep(leftToWait)
            ret = func(*args, **kargs)
            lastTimeCalled[0] = time.clock()
            return ret

        return rateLimitedFunction

    return decorate

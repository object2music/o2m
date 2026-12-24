from __future__ import print_function
from pathlib import Path
from os import path
import configparser, sys, time
import os
#import lib.spotipy as spotipy
import spotipy


__all__ = ["CLIENT_CREDS_ENV_VARS", "prompt_for_user_token"]


CLIENT_CREDS_ENV_VARS = {
    "client_id": "SPOTIPY_CLIENT_ID",
    "client_secret": "SPOTIPY_CLIENT_SECRET",
    "client_username": "SPOTIPY_CLIENT_USERNAME",
    "redirect_uri": "SPOTIPY_REDIRECT_URI",
}

'''
    Util
'''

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

"""
    Get mopidy config file for mac or linux paths
"""

def get_config_file(filename):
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


if __name__ == "__main__":
    config = get_config_file()
    print(config["spotify"])

# -*- coding: utf-8 -*-

""" Shows a user's playlists (need to be authenticated via oauth) """


def prompt_for_user_token(
    username,
    scope=None,
    client_id=None,
    client_secret=None,
    redirect_uri=None,
    cache_path=None,
    oauth_manager=None,
    show_dialog=False
):
    """ prompts the user to login if necessary and returns
        the user token suitable for use with the spotipy.Spotify
        constructor

        Parameters:

         - username - the Spotify username
         - scope - the desired scope of the request
         - client_id - the client id of your app
         - client_secret - the client secret of your app
         - redirect_uri - the redirect URI of your app
         - cache_path - path to location to save tokens
         - oauth_manager - Oauth manager object.

    """
    if not oauth_manager:
        if not client_id:
            client_id = os.getenv("SPOTIPY_CLIENT_ID")

        if not client_secret:
            client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")

        if not redirect_uri:
            redirect_uri = os.getenv("SPOTIPY_REDIRECT_URI")

        if not client_id:
            print(
                """
                You need to set your Spotify API credentials.
                You can do this by setting environment variables like so:

                export SPOTIPY_CLIENT_ID='your-spotify-client-id'
                export SPOTIPY_CLIENT_SECRET='your-spotify-client-secret'
                export SPOTIPY_REDIRECT_URI='your-app-redirect-url'

                Get your credentials at
                    https://developer.spotify.com/my-applications
            """
            )
            raise spotipy.SpotifyException(550, -1, "no credentials set")

        cache_path = cache_path or ".cache-" + username

    sp_oauth = oauth_manager or spotipy.SpotifyOAuth(
        client_id,
        client_secret,
        redirect_uri,
        scope=scope,
        cache_path=cache_path,
        show_dialog=show_dialog
    )

    # try to get a valid token for this user, from the cache,
    # if not in the cache, the create a new (this will send
    # the user to a web page where they can authorize this app)

    token_info = sp_oauth.get_cached_token()

    if not token_info:
        url = sp_oauth.get_auth_response()
        code = sp_oauth.parse_response_code(url)
        token = sp_oauth.get_access_token(code, as_dict=False)
    else:
        return token_info["access_token"]

    # Auth'ed API request
    if token:
        return token
    else:
        return None


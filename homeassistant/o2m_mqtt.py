#!/usr/bin/env python3
"""O2M in Home Assistant, over MQTT.

Announces O2M as one device (MQTT discovery): a switch per pinned box and per kind of
content, the discovery, energy and ambiance dials, the mood, playback, volume and what is
playing. It is a client of O2M's HTTP API like the page is: it knows nothing of Mopidy or
of the database, runs anywhere that reaches both O2M and the broker, and O2M does not know
it exists.

Settings are environment variables, see README.md beside this file.
"""

import json
import logging
import os
import queue
import re
import signal
import threading
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("o2m-mqtt")

# As in o2m_core/boxdirectives.py: the Basic view's detents.
MOODS = {"Intense": (0.85, 0.25), "Calm": (0.20, 0.55), "Normy": (0.50, 0.50),
         "Happy": (0.55, 0.90), "Energetic": (0.90, 0.75)}
KINDS = {"music": ("Music", "mdi:music"), "podcast": ("Podcasts", "mdi:podcast"),
         "info": ("News", "mdi:newspaper-variant-outline"), "radio": ("Radio", "mdi:radio")}
DIALS = ("discovery", "energy", "ambiance", "mood")

FILL_TIMEOUT = 600      # a box is answered once filled, and waits behind another fill
BUSY_WAIT, BUSY_TRIES = 2, 90


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "x"


def tag_uid(text):
    """A tag as O2M's reader spells it: ESPHome writes 04-A3-1B, the reader 04A31B."""
    text = text.strip()
    return text.replace("-", "").upper() if re.fullmatch(r"(?i)([0-9a-f]{2}-)+[0-9a-f]{2}", text) else text


class O2m:
    """The few calls the bridge makes."""

    def __init__(self, url):
        self.url = url.rstrip("/")

    def call(self, path, body=None, timeout=10, **params):
        url = self.url + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode()
        try:
            return json.loads(text or "null")
        except ValueError:
            return text             # some routes answer a sentence

    def player(self, *calls):
        """Several questions to the player in one request; their answers, in order."""
        body = [{"jsonrpc": "2.0", "id": i, "method": f"core.{m}", "params": p}
                for i, (m, p) in enumerate(calls)]
        rows = {r.get("id"): r.get("result") for r in self.call("/api/mopidy_rpc", body) or []}
        return [rows.get(i) for i in range(len(calls))]


class Bridge:
    """What Home Assistant is told, and what it asks. `publish(topic, payload)` is the
    only thing it needs from MQTT: every message is retained."""

    def __init__(self, o2m, publish, node="o2m", name="O2M", prefix="homeassistant", page=None):
        self.page = (page or o2m.url).rstrip("/")
        self.o2m, self._publish = o2m, publish
        self.node, self.name, self.prefix = slug(node), name, prefix
        self.base = f"o2m/{self.node}"
        self.sent = {}              # topic -> last payload, so that only changes leave
        self.boxes = {}             # slug -> (uid, name)
        self.announced = set()      # config topics on the broker, ours or a former run's
        self.active = {"boxes": [], "kinds": {}}
        self.cover = (None, "")

    # ---- to Home Assistant ----

    def publish(self, topic, payload):
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if self.sent.get(topic) != payload:
            self.sent[topic] = payload
            self._publish(topic, payload)

    def entity(self, platform, key, name, icon=None, entity=None, command=True, **more):
        state = f"{self.base}/{key}"
        conf = {"name": name, "unique_id": f"{self.node}_{slug(key)}",
                "default_entity_id": f"{platform}.{self.node}_{entity or slug(key)}",
                "availability_topic": f"{self.base}/status",
                "device": {"identifiers": [f"o2m_{self.node}"], "name": self.name,
                           "manufacturer": "Object 2 Music", "model": "O2M",
                           "configuration_url": f"{self.page}/mood"},
                "origin": {"name": "o2m-mqtt", "support_url": "https://github.com/object2music/o2m"}}
        if platform not in ("button", "image"):
            conf["state_topic"] = state
        if command:
            conf["command_topic"] = f"{state}/set"
        if icon:
            conf["icon"] = icon
        return f"{self.prefix}/{platform}/{self.node}/{slug(key)}/config", {**conf, **more}

    def entities(self):
        yield self.entity("switch", "all", "All", "mdi:all-inclusive")
        for kind, (name, icon) in KINDS.items():
            yield self.entity("switch", f"kind/{kind}", name, icon)
        for key, (_uid, name) in self.boxes.items():
            yield self.entity("switch", f"box/{key}", name, "mdi:package-variant-closed",
                              entity=f"box_{slug(name)}")
        yield self.entity("number", "discovery", "Discovery", "mdi:compass-outline",
                          min=0, max=10, step=1, mode="slider")
        for key, icon in (("energy", "mdi:lightning-bolt-outline"), ("ambiance", "mdi:weather-partly-cloudy")):
            yield self.entity("number", key, key.capitalize(), icon, min=0, max=100, step=1,
                              mode="slider", unit_of_measurement="%")
        yield self.entity("select", "mood", "Mood", "mdi:emoticon-outline", options=list(MOODS))
        yield self.entity("switch", "playing", "Playing", "mdi:play-pause")
        yield self.entity("number", "volume", "Volume", "mdi:volume-high", min=0, max=100, step=1,
                          mode="slider", unit_of_measurement="%")
        yield self.entity("button", "next", "Next", "mdi:skip-next")
        yield self.entity("button", "previous", "Previous", "mdi:skip-previous")
        yield self.entity("sensor", "track", "Now playing", "mdi:music-note", command=False,
                          json_attributes_topic=f"{self.base}/track/details")
        yield self.entity("image", "cover", "Cover", command=False, url_topic=f"{self.base}/cover")

    def announce(self):
        """Every entity as it should be now; those of boxes no longer pinned go away."""
        self.boxes = {slug(b["uid"]): (b["uid"], b.get("description") or b["uid"])
                      for b in self.o2m.call("/api/box_favorites") or [] if b.get("uid")}
        now = dict(self.entities())
        for topic, conf in now.items():
            self.publish(topic, conf)
        for topic in self.announced - set(now):
            self.sent.pop(topic, None)
            self._publish(topic, "")
        self.announced = set(now)

    def refresh(self):
        """Where everything stands."""
        on, kinds = self.o2m.call("/api/active_objects"), self.o2m.call("/api/basic_boxes")
        mood = self.o2m.call("/api/mood", light=1)
        self.active = {"boxes": on.get("boxes") or [], "kinds": kinds.get("on") or {},
                       "items": on.get("items") or [], "has": [k for k in KINDS if kinds.get(k)]}
        lit = [k for k, v in self.active["kinds"].items() if v]
        flag = lambda yes: "ON" if yes else "OFF"       # noqa: E731
        self.publish(f"{self.base}/all", flag(self.all_on()))
        for kind in KINDS:
            self.publish(f"{self.base}/kind/{kind}", flag(kind in lit))
        for key, (uid, _name) in self.boxes.items():
            self.publish(f"{self.base}/box/{key}", flag(uid in self.active["boxes"]))
        self.publish(f"{self.base}/discovery", str(mood.get("discover_level")))
        here = (mood.get("energy") or 0, mood.get("valence") or 0)
        for key, value in zip(("energy", "ambiance"), here):
            self.publish(f"{self.base}/{key}", str(round(value * 100)))
        near = [n for n, at in MOODS.items() if max(abs(a - b) for a, b in zip(at, here)) < 0.02]
        self.publish(f"{self.base}/mood", near[0] if near else "None")

        state, volume, track = self.o2m.player(("playback.get_state", []), ("mixer.get_volume", []),
                                               ("playback.get_current_track", []))
        self.publish(f"{self.base}/playing", flag(state == "playing"))
        if volume is not None:
            self.publish(f"{self.base}/volume", str(volume))
        self.track(track or {}, state)
        self.publish(f"{self.base}/status", "online")

    def track(self, track, state):
        uri = track.get("uri") or ""
        if uri != self.cover[0]:
            info = self.o2m.call("/api/track_info", uri=uri) if uri else {}
            images = (self.o2m.player(("library.get_images", [[uri]]))[0] or {}).get(uri) if uri else []
            url = next((i["uri"] for i in images or [] if str(i.get("uri")).startswith("http")), "")
            self.cover, self.info = (uri, url), info if isinstance(info, dict) else {}
        info = self.info if uri else {}
        title = info.get("name") or track.get("name") or ""
        self.publish(f"{self.base}/track", title[:255] if title else "None")
        self.publish(f"{self.base}/cover", self.cover[1] if uri else "")
        self.publish(f"{self.base}/track/details", {
            "artist": ", ".join(a.get("name") or "" for a in track.get("artists") or []),
            "album": (track.get("album") or {}).get("name") or "",
            "status": info.get("option_type") or "", "source": info.get("source") or "",
            "uri": uri, "state": state or ""})

    def all_on(self):
        has = self.active.get("has") or []
        return bool(has) and all(self.active["kinds"].get(k) for k in has)

    # ---- from Home Assistant ----

    def command(self, key, value):
        """One request. `key` is the topic's middle: `box/<slug>`, `kind/radio`, `energy`…"""
        on = value.upper() == "ON"
        add = "add" if on else "remove"
        if key.startswith("box/"):
            uid = self.boxes[key[4:]][0]
            self.o2m.call("/api/box", uid=uid, mode=add, timeout=FILL_TIMEOUT)
        elif key.startswith("kind/"):
            self.kind(key[5:], add)
        elif key == "all":
            # Kind by kind: O2M's own ALL is a toggle, and a switch states what it wants.
            for kind in (self.active.get("has") or []) if on else list(KINDS):
                if bool(self.active["kinds"].get(kind)) != on:
                    self.kind(kind, add)
        elif key == "tag":
            wanted = json.loads(value) if value.lstrip().startswith("{") else {"uid": value}
            self.o2m.call("/api/box", uid=tag_uid(wanted["uid"]), mode=wanted.get("mode") or "toogle",
                          timeout=FILL_TIMEOUT)
        elif key in DIALS:
            self.dial(key, value)
        elif key == "volume":
            self.o2m.player(("mixer.set_volume", [round(float(value))]))
        elif key == "playing":
            state = self.o2m.player(("playback.get_state", []))[0]
            what = ("resume" if state == "paused" else "play") if on else "pause"
            if on != (state == "playing"):
                self.o2m.player((f"playback.{what}", []))
        elif key in ("next", "previous"):
            self.o2m.player((f"playback.{key}", []))
        else:
            log.warning("nothing answers to %s", key)

    def kind(self, kind, mode):
        self.o2m.call("/api/basic_toggle", cat=kind, mode=mode, timeout=FILL_TIMEOUT)
        if mode == "add":
            self.command("playing", "ON")

    def dial(self, key, value):
        if key == "discovery":
            wanted = {"discover_level": round(float(value))}
        elif key == "mood":
            wanted = dict(zip(("energy", "valence"), MOODS[value]))
        else:
            wanted = {"energy" if key == "energy" else "valence": float(value) / 100}
        # Nothing on: the value is kept for the next box. A scene that sets a dial must
        # never be what starts the music.
        active = self.o2m.call("/api/active_objects")
        wanted["apply"] = bool(active.get("boxes") or active.get("items"))
        for _ in range(BUSY_TRIES):
            try:
                self.o2m.call("/api/mood", wanted, timeout=FILL_TIMEOUT)
                return
            except urllib.error.HTTPError as e:
                e.close()
                if e.code != 409:       # 409: a box is filling, the dials wait for its end
                    raise
            threading.Event().wait(BUSY_WAIT)
        log.warning("%s not set: O2M is still filling", key)


class Runner:
    """MQTT on one side, a clock on the other. One request at a time, in order."""

    def __init__(self, env):
        import paho.mqtt.client as mqtt
        self.every = float(env.get("O2M_POLL") or 5)
        self.queue = queue.Queue()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"o2m-mqtt-{slug(env.get('O2M_ID') or 'o2m')}")
        self.bridge = Bridge(O2m(env.get("O2M_URL") or "http://127.0.0.1:6681"),
                             lambda t, p: self.client.publish(t, p, qos=1, retain=True),
                             env.get("O2M_ID") or "o2m", env.get("O2M_NAME") or "O2M",
                             env.get("MQTT_DISCOVERY_PREFIX") or "homeassistant",
                             env.get("O2M_PUBLIC_URL"))
        if env.get("MQTT_USERNAME"):
            self.client.username_pw_set(env["MQTT_USERNAME"], env.get("MQTT_PASSWORD"))
        if (env.get("MQTT_TLS") or "").lower() in ("1", "true", "yes"):
            self.client.tls_set()
        self.client.will_set(f"{self.bridge.base}/status", "offline", qos=1, retain=True)
        self.client.on_connect, self.client.on_message = self.connected, self.message
        host, port = env.get("MQTT_HOST") or "127.0.0.1", int(env.get("MQTT_PORT") or 1883)
        self.client.on_connect_fail = lambda *_: log.warning("no broker at %s:%s, trying again", host, port)
        self.client.connect_async(host, port)
        self.over = threading.Event()

    def connected(self, client, _data, _flags, reason, _props):
        if reason.is_failure:
            log.error("the broker refused the connection: %s", reason)
            return
        log.info("connected to the broker")
        b = self.bridge
        b.sent.clear()              # the broker may have been emptied meanwhile
        client.subscribe([(f"{b.base}/+/set", 1), (f"{b.base}/+/+/set", 1), (f"{b.base}/tag", 1),
                          (f"{b.prefix}/+/{b.node}/+/config", 1)])

    def message(self, _client, _data, msg):
        b, topic, value = self.bridge, msg.topic, msg.payload.decode(errors="replace")
        if topic.startswith(b.prefix + "/"):
            if value and msg.retain:
                b.announced.add(topic)      # announced by a former run: to clear if no longer true
        elif not msg.retain and value:      # a retained command would be obeyed at every start
            self.queue.put((topic[len(b.base) + 1:].removesuffix("/set"), value))

    def stop(self, *_):
        self.over.set()
        self.queue.put(None)

    def step(self, request):
        """One request, or none: then see where things stand."""
        b = self.bridge
        try:
            if request:
                log.info("%s: %s", *request)
                b.command(*request)
        except Exception as e:
            log.warning("%s: %s", request, e)
        if not self.queue.empty():
            return
        try:
            if self.turn % 12 == 0 or not b.boxes:
                b.announce()
            b.refresh()
            self.turn += 1
        except Exception as e:
            if b.sent.get(f"{b.base}/status") != "offline":     # said once, not at every look
                log.warning("O2M does not answer: %s", e)
            b.publish(f"{b.base}/status", "offline")
            self.turn = 0

    def run(self):
        self.turn = 0
        self.client.loop_start()
        self.over.wait(1)           # the former announcements arrive first
        request = None
        while not self.over.is_set():
            if self.client.is_connected():
                self.step(request)
            try:
                request = self.queue.get(timeout=self.every)
                # A dial turned quickly: only its last position counts.
                while request and request[0] in DIALS + ("volume",) and not self.queue.empty() \
                        and self.queue.queue[0] and self.queue.queue[0][0] == request[0]:
                    request = self.queue.get_nowait()
            except queue.Empty:
                request = None
        if self.client.is_connected():
            self.client.publish(f"{self.bridge.base}/status", "offline", qos=1, retain=True).wait_for_publish(3)
        self.client.disconnect()
        self.client.loop_stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    runner = Runner(os.environ)
    signal.signal(signal.SIGTERM, runner.stop)
    signal.signal(signal.SIGINT, runner.stop)
    runner.run()

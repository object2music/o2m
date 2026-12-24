"""The bridge without a broker nor an O2M: what it announces, what it asks.

Run from this folder:  python3 -m unittest test_o2m_mqtt      (paho-mqtt not needed)
"""

import json
import unittest
import urllib.error

import o2m_mqtt
from o2m_mqtt import Bridge, slug, tag_uid


class FakeO2m:
    url = "http://o2m:6681"

    def __init__(self):
        self.asked, self.busy = [], 0
        self.boxes = [{"uid": "04AB", "description": "Auto morning"}, {"uid": "x-1", "description": None}]
        self.on = {"boxes": ["04AB"], "items": []}
        self.kinds = {"music": [{}], "podcast": [{}], "info": [], "radio": [],
                      "on": {"music": True, "podcast": False, "info": False, "radio": False}}
        self.state, self.uri = "playing", "spotify:track:1"

    def call(self, path, body=None, timeout=10, **params):
        if path in ("/api/box", "/api/basic_toggle") or body is not None:
            self.asked.append((path, body or params))
        if path == "/api/mood" and body and self.busy:
            self.busy -= 1
            raise urllib.error.HTTPError(path, 409, "busy", {}, None)
        return {"/api/box_favorites": self.boxes, "/api/active_objects": self.on,
                "/api/basic_boxes": self.kinds, "/api/track_info": {"name": "Song", "option_type": "new"},
                "/api/mood": {"energy": .2, "valence": .55, "discover_level": 3}}.get(path)

    def player(self, *calls):
        self.asked += [c for c in calls if ".get_" not in c[0]]
        answers = {"playback.get_state": self.state, "mixer.get_volume": 40,
                   "playback.get_current_track": {"uri": self.uri, "name": "file", "artists": [{"name": "A"}]},
                   "library.get_images": {self.uri: [{"uri": "/local/x.jpg"}, {"uri": "https://i/x.jpg"}]}}
        return [answers.get(m) for m, _ in calls]


class TestBridge(unittest.TestCase):

    def setUp(self):
        o2m_mqtt.BUSY_WAIT = 0
        self.o2m, self.out = FakeO2m(), []
        self.b = Bridge(self.o2m, lambda t, p: self.out.append((t, p)))
        self.b.announce()
        self.b.refresh()

    def last(self, topic):
        return [p for t, p in self.out if t == topic][-1]

    def test_every_pinned_box_is_a_switch(self):
        conf = json.loads(self.last("homeassistant/switch/o2m/box_04ab/config"))
        self.assertEqual((conf["name"], conf["default_entity_id"], conf["command_topic"], conf["state_topic"]),
                         ("Auto morning", "switch.o2m_box_auto_morning", "o2m/o2m/box/04ab/set", "o2m/o2m/box/04ab"))
        ids = [json.loads(p)["unique_id"] for t, p in self.out if t.endswith("/config")]
        self.assertEqual(len(ids), len(set(ids)))

    def test_the_state(self):
        self.assertEqual([self.last(f"o2m/o2m/{k}") for k in (
            "box/04ab", "box/x_1", "all", "kind/music", "kind/radio", "discovery", "energy", "ambiance", "mood",
            "playing", "volume", "track", "cover", "status")],
            ["ON", "OFF", "OFF", "ON", "OFF", "3", "20", "55", "Calm", "ON", "40", "Song", "https://i/x.jpg", "online"])
        self.assertEqual(json.loads(self.last("o2m/o2m/track/details"))["artist"], "A")

    def test_only_what_changed_is_sent_again(self):
        self.out.clear()
        self.b.announce(), self.b.refresh()
        self.assertEqual(self.out, [])
        self.o2m.on = {"boxes": [], "items": []}
        self.b.refresh()
        self.assertEqual(self.out, [("o2m/o2m/box/04ab", "OFF")])

    def test_a_box_no_longer_pinned_leaves(self):
        self.b.announced.add("homeassistant/switch/o2m/box_old/config")     # from a former run
        self.o2m.boxes = self.o2m.boxes[:1]
        self.out.clear()
        self.b.announce()
        self.assertEqual(sorted(self.out), [("homeassistant/switch/o2m/box_old/config", ""),
                                            ("homeassistant/switch/o2m/box_x_1/config", "")])

    def test_switches_state_what_they_want(self):
        self.b.command("box/04ab", "OFF")
        self.b.command("kind/podcast", "ON")
        self.assertEqual(self.o2m.asked, [("/api/box", {"uid": "04AB", "mode": "remove"}),
                                          ("/api/basic_toggle", {"cat": "podcast", "mode": "add"})])

    def test_all_turns_on_what_is_off_and_off_what_is_on(self):
        self.b.command("all", "ON")
        self.b.command("all", "OFF")
        self.assertEqual([a[1] for a in self.o2m.asked],
                         [{"cat": "podcast", "mode": "add"}, {"cat": "music", "mode": "remove"}])

    def test_a_dial_with_nothing_on_is_only_kept(self):
        self.b.command("energy", "80")
        self.o2m.on = {"boxes": [], "items": []}
        self.b.command("mood", "Happy")
        self.assertEqual([a[1] for a in self.o2m.asked],
                         [{"energy": .8, "apply": True}, {"energy": .55, "valence": .9, "apply": False}])

    def test_a_dial_waits_for_the_fill(self):
        self.o2m.busy = 2
        self.b.command("discovery", "7.0")
        self.assertEqual(self.o2m.asked, [("/api/mood", {"discover_level": 7, "apply": True})] * 3)

    def test_playing(self):
        self.b.command("playing", "ON")
        self.b.command("playing", "OFF")
        self.o2m.state = "paused"
        self.b.command("playing", "ON")
        self.o2m.state = "stopped"
        self.b.command("playing", "ON")
        self.assertEqual([c[0] for c in self.o2m.asked], ["playback.pause", "playback.resume", "playback.play"])

    def test_a_tag(self):
        self.b.command("tag", "04-a3-1B")
        self.b.command("tag", '{"uid": "04AB", "mode": "remove"}')
        self.assertEqual([a[1] for a in self.o2m.asked],
                         [{"uid": "04A31B", "mode": "toogle"}, {"uid": "04AB", "mode": "remove"}])
        self.assertEqual(tag_uid("a1b2c3d4-0000-1111-2222-333344445555"), "a1b2c3d4-0000-1111-2222-333344445555")
        self.assertEqual(slug("Été, P Cool!"), "t_p_cool")


if __name__ == "__main__":
    unittest.main()

# O2M in Home Assistant

A small bridge that shows O2M in Home Assistant as one device, through MQTT. It is a client
of O2M's HTTP API, like the page: O2M does not change and does not know the bridge is there.

You need the [MQTT integration](https://www.home-assistant.io/integrations/mqtt/) in Home
Assistant (2025.10 or later) and its broker, for example the Mosquitto add-on.

## What appears

| Entity | |
|---|---|
| a **switch per pinned box**, `switch.o2m_box_<name>` | plays it, stops it |
| switches **All**, **Music**, **Podcasts**, **News**, **Radio** | the Basic view's buttons |
| numbers **Discovery** (0 to 10), **Energy**, **Ambiance** (%) and select **Mood** | the dials |
| switch **Playing**, buttons **Next** and **Previous**, number **Volume** | the player |
| sensor **Now playing** | title; artist, album, status and source as attributes |
| image **Cover** | when the cover has a public address (Spotify does, a local file does not) |

A box pinned or unpinned in O2M appears or leaves within a minute. A dial moved while nothing
plays is kept for the next box: a scene never starts the music by itself.

## Install

The settings, wherever the bridge runs:

| Variable | Default | |
|---|---|---|
| `MQTT_HOST`, `MQTT_PORT` | `127.0.0.1`, `1883` | the broker |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | | if the broker asks |
| `MQTT_TLS` | | `true` for an encrypted broker |
| `O2M_URL` | `http://127.0.0.1:6681` | O2M, as the bridge reaches it |
| `O2M_PUBLIC_URL` | same | O2M's page, as your browser reaches it: the *Visit* link in Home Assistant |
| `O2M_NAME`, `O2M_ID` | `O2M`, `o2m` | give each its own when several O2M share a broker |
| `O2M_POLL` | `5` | seconds between two looks at O2M |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | if you changed it in Home Assistant |

**With Docker**, put them in `.env` (`O2M_URL` is set for you; `MQTT_HOST` is required), then:

```bash
docker compose -f docker-compose.yml -f homeassistant/docker-compose.yml --profile prod up -d homeassistant-bridge
```

**On a Raspberry Pi** installed with [INSTALL-PI.md](../INSTALL-PI.md):

```bash
cd /home/pi/o2m
venv/bin/pip install "paho-mqtt>=2,<3"
printf 'MQTT_HOST=192.168.1.10\nMQTT_USERNAME=o2m\nMQTT_PASSWORD=change-me\n' | sudo tee /etc/o2m-mqtt.env >/dev/null
sudo chmod 600 /etc/o2m-mqtt.env
sudo cp homeassistant/o2m-mqtt.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now o2m-mqtt
```

## Ideas

**Your phone as the NFC reader.** Every tag scanned with the Home Assistant app, or by an
ESPHome reader, is handed to O2M as if it had been put on its own reader. A tag O2M has never
seen becomes a new box, ready to be filled in the page.

```yaml
automation:
  - alias: Tags play O2M boxes
    triggers:
      - trigger: event
        event_type: tag_scanned
    actions:
      - action: mqtt.publish
        data:
          topic: o2m/o2m/tag
          payload: "{{ trigger.event.data.tag_id }}"
```

Scanning again stops the box. To choose, send
`{"uid": "...", "mode": "add"}` or `"remove"` instead.

**The house goes quiet when everybody leaves.**

```yaml
automation:
  - alias: Music stops when the house is empty
    triggers:
      - trigger: numeric_state
        entity_id: zone.home
        below: 1
    actions:
      - action: switch.turn_off
        target: {entity_id: switch.o2m_all}
```

**A dinner scene**: known music, calm, not too loud.

```yaml
scene:
  - name: Dinner
    entities:
      switch.o2m_kind_music: "on"
      number.o2m_discovery: 2
      select.o2m_mood: Calm
      number.o2m_volume: 35
```

**By voice**, once the switches are exposed to Assist: "turn on Auto morning".

## Good to know

- With several O2M, the topics are `o2m/<O2M_ID>/…` and the entities `switch.<O2M_ID>_…`.
- Other systems that read Home Assistant's discovery (openHAB, Domoticz…) should see the
  same entities. Not tried.
- Whoever can write to the broker can control the music, as whoever reaches O2M's port can.
- To remove everything: stop the bridge, then delete the device in Home Assistant.
- Tests, with neither broker nor O2M: `python3 -m unittest test_o2m_mqtt` in this folder.

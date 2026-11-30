from gatewatch.scan import name_error, new_streams

NVR = "10.0.0.5"


def found(host, ch):
    return {"host": host, "channel": ch, "label": f"{host} channel {ch}"}


def test_new_streams_skips_configured_ones():
    configured = [{"name": "car", "channel": 1, "host": None},         # on the NVR (default host)
                  {"name": "gate", "channel": 3, "host": NVR},          # explicit NVR host
                  {"name": "porch", "channel": 1, "host": "10.0.0.9"},
                  {"name": "x", "url": "rtsp://whatever", "channel": None, "host": None}]
    seen = [found(NVR, 1), found(NVR, 3), found(NVR, 4), found("10.0.0.9", 1), found("10.0.0.12", 1)]
    new = new_streams(configured, seen, NVR)
    assert [(n["host"], n["channel"]) for n in new] == [(NVR, 4), ("10.0.0.12", 1)]


def test_new_streams_when_nothing_configured_or_found():
    assert new_streams([], [], NVR) == []
    assert len(new_streams([], [found(NVR, 2)], NVR)) == 1


def test_name_validation():
    assert name_error("porch", ["car"]) is None
    assert name_error("back-door_2", ["car"]) is None
    assert name_error("", ["car"])
    assert name_error("x" * 21, ["car"])
    assert name_error("my camera", ["car"])            # space
    assert name_error("Porch", ["car"])                # must already be lowercase
    assert name_error("café", ["car"])
    assert name_error("car", ["car"])                  # duplicate
    for reserved in ("always", "default", "off", "yes", "cancel", "all", "24h"):
        assert name_error(reserved, [])

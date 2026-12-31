import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

from wnoise.library import Track
from wnoise.media_state import PlayerState, clamp_volume, now_playing, playback_position_us
from wnoise.mpris import (
    BUS_NAME,
    IFACE_PLAYER,
    IFACE_ROOT,
    OBJECT_PATH,
    MediaService,
    metadata_fields,
)
from wnoise.native_mpris import NativeMediaService, find_native_mpris
from wnoise.player import LayerControls

try:
    import dbus
except ImportError:  # pragma: no cover
    dbus = None


class StubLayer(LayerControls):
    def __init__(self, track: Track, volume: int = 80):
        super().__init__(track, volume)
        self.synced = 0

    def sync_volume(self) -> None:
        self.synced += 1

    def toggle_pause(self) -> None:
        self.paused = not self.paused

    def switch_track(self, track: Track, *, gain_db: float = 0.0) -> None:
        self.track = track


def make_track(index: int, name: str, *, duration: float | None = None, tags: list[str] | None = None) -> Track:
    return Track(
        index=index,
        filename=f"track{index}.m4a",
        path=Path(f"/music/track{index}.m4a"),
        name=name,
        size=1024,
        duration=duration,
        volume=75,
        tags=tags or [],
    )


class MprisMetadataTests(unittest.TestCase):
    def test_single_track_metadata(self):
        track = make_track(1, "冬夜", duration=60.0, tags=["雪夜", "壁炉"])
        info = now_playing([StubLayer(track, 75)], track_number=3)
        self.assertEqual(info.title, "冬夜")
        self.assertEqual(info.artists, ("wnoise",))
        self.assertEqual(info.album, "雪夜 · 壁炉")
        self.assertEqual(info.url, "file:///music/track1.m4a")
        self.assertEqual(info.length_us, 60_000_000)
        self.assertEqual(info.track_id, "/org/wnoise/track/3")
        fields = metadata_fields(info)
        self.assertEqual(fields["mpris:trackid"], "/org/wnoise/track/3")
        self.assertEqual(fields["xesam:title"], "冬夜")
        self.assertEqual(fields["xesam:artist"], ["wnoise"])
        self.assertEqual(fields["xesam:album"], "雪夜 · 壁炉")
        self.assertEqual(fields["xesam:url"], "file:///music/track1.m4a")
        self.assertEqual(fields["mpris:length"], 60_000_000)

    def test_single_track_without_duration_or_tags_omits_optional_fields(self):
        info = now_playing([StubLayer(make_track(1, "雨声"))], track_number=1)
        self.assertEqual(info.length_us, 0)
        fields = metadata_fields(info)
        self.assertNotIn("mpris:length", fields)
        self.assertNotIn("xesam:album", fields)
        self.assertEqual(fields["xesam:title"], "雨声")

    def test_mix_title_joins_layer_names_without_length(self):
        layers = [StubLayer(make_track(1, "冬夜")), StubLayer(make_track(2, "雨声", duration=30.0))]
        info = now_playing(layers, track_number=2)
        self.assertEqual(info.title, "冬夜 + 雨声")
        self.assertEqual(info.album, "混音")
        self.assertIsNone(info.url)
        self.assertEqual(info.length_us, 0)
        self.assertNotIn("mpris:length", metadata_fields(info))

    def test_position_wraps_with_loop_length(self):
        self.assertEqual(playback_position_us(5.5, 0), 5_500_000)
        self.assertEqual(playback_position_us(65.5, 60_000_000), 5_500_000)
        self.assertEqual(playback_position_us(-1.0, 60_000_000), 0)

    def test_volume_clamped_to_mpris_range(self):
        self.assertEqual(clamp_volume(2.0), 1.5)
        self.assertEqual(clamp_volume(-0.5), 0.0)
        self.assertEqual(clamp_volume(0.8349), 0.835)

    def test_service_queue_and_snapshot_without_bus(self):
        service = MediaService()
        service.submit(("playpause",))
        service.submit(("volume", 0.5))
        self.assertEqual(service.poll(), [("playpause",), ("volume", 0.5)])
        self.assertEqual(service.poll(), [])
        state = PlayerState(info=now_playing([StubLayer(make_track(1, "冬夜"))], 1))
        service.update(state)
        self.assertEqual(service.snapshot(), state)


@unittest.skipUnless(
    sys.platform == "linux" and dbus is not None and shutil.which("dbus-daemon"),
    "MPRIS 仅在 Linux 启用，且需要 dbus-python 与 dbus-daemon",
)
class MediaServiceBusCase(unittest.TestCase):
    def setUp(self):
        self.daemon = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.address = self.daemon.stdout.readline().strip()
        self.assertTrue(self.address, "dbus-daemon 未输出地址")
        self.service = self.create_service()
        self.assertTrue(self.service.start())
        from dbus.mainloop.glib import DBusGMainLoop

        self.bus = dbus.bus.BusConnection(self.address, mainloop=DBusGMainLoop())
        proxy = self.bus.get_object(BUS_NAME, OBJECT_PATH)
        self.props = dbus.Interface(proxy, dbus.PROPERTIES_IFACE)
        self.player = dbus.Interface(proxy, IFACE_PLAYER)

    def tearDown(self):
        try:
            self.bus.close()
        finally:
            self.service.close()
            self.daemon.terminate()
            self.daemon.wait(timeout=3)
            self.daemon.stdout.close()


class MediaServiceBusTests(MediaServiceBusCase):
    def create_service(self):
        return MediaService(self.address)

    def test_identity_and_initial_properties(self):
        self.assertEqual(str(self.props.Get(IFACE_ROOT, "Identity")), "wnoise")
        self.assertEqual(str(self.props.Get(IFACE_ROOT, "DesktopEntry")), "wnoise")
        initial = PlayerState(info=now_playing([StubLayer(make_track(1, "冬夜", duration=60.0))], 1))
        self.service.update(initial)
        self.assertEqual(str(self.props.Get(IFACE_PLAYER, "PlaybackStatus")), "Playing")
        self.assertEqual(int(self.props.Get(IFACE_PLAYER, "Position")), 0)

    def test_player_methods_and_volume_set_submit_commands(self):
        self.player.PlayPause()
        self.player.Play()
        self.player.Pause()
        self.player.Next()
        self.player.Previous()
        self.player.Stop()
        self.props.Set(IFACE_PLAYER, "Volume", dbus.Double(0.75))
        self.assertEqual(
            self.service.poll(),
            [
                ("playpause",),
                ("play",),
                ("pause",),
                ("next",),
                ("previous",),
                ("stop",),
                ("volume", 0.75),
            ],
        )

    def test_update_reflects_in_properties(self):
        info = now_playing([StubLayer(make_track(1, "冬夜", duration=60.0, tags=["雪夜"]))], 4)
        self.service.update(
            PlayerState(
                info=info,
                playback_status="Paused",
                volume=0.6,
                position_us=1_500_000,
                can_next=True,
                can_previous=True,
            )
        )
        props = self.props.GetAll(IFACE_PLAYER)
        self.assertEqual(str(props["PlaybackStatus"]), "Paused")
        self.assertAlmostEqual(float(props["Volume"]), 0.6)
        self.assertEqual(int(props["Position"]), 1_500_000)
        self.assertTrue(bool(props["CanGoNext"]))
        self.assertFalse(bool(props["CanSeek"]))
        metadata = props["Metadata"]
        self.assertEqual(str(metadata["mpris:trackid"]), "/org/wnoise/track/4")
        self.assertEqual(str(metadata["xesam:title"]), "冬夜")
        self.assertEqual(str(metadata["xesam:album"]), "雪夜")
        self.assertEqual(int(metadata["mpris:length"]), 60_000_000)

    def test_property_change_emits_properties_changed_signal(self):
        from gi.repository import GLib

        received = []
        self.bus.add_signal_receiver(
            lambda *args: received.append(args),
            signal_name="PropertiesChanged",
            dbus_interface=dbus.PROPERTIES_IFACE,
            path=OBJECT_PATH,
        )
        initial = PlayerState(info=now_playing([StubLayer(make_track(1, "冬夜"))], 1))
        self.service.update(initial)
        changed = PlayerState(
            info=now_playing([StubLayer(make_track(2, "雨声"))], 2),
            playback_status="Paused",
            volume=0.5,
            can_next=True,
        )
        self.service.update(changed)
        deadline = time.monotonic() + 3
        while not received and time.monotonic() < deadline:
            GLib.MainContext.default().iteration(False)
            time.sleep(0.01)
        self.assertTrue(received, "未收到 PropertiesChanged")
        interface, properties, _ = received[-1]
        self.assertEqual(str(interface), IFACE_PLAYER)
        self.assertEqual(str(properties["PlaybackStatus"]), "Paused")
        self.assertEqual(str(properties["Metadata"]["xesam:title"]), "雨声")

    def test_close_releases_bus_name(self):
        self.service.close()
        deadline = time.monotonic() + 2
        while self.bus.name_has_owner(BUS_NAME) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.bus.name_has_owner(BUS_NAME))


@unittest.skipUnless(find_native_mpris(), "运行 make c-mpris 后检查 C 媒体服务")
class NativeMediaServiceBusTests(MediaServiceBusCase):
    def create_service(self):
        return NativeMediaService(find_native_mpris(), self.address)

    def test_native_backend_publishes_state_and_forwards_volume(self):
        info = now_playing([StubLayer(make_track(1, "夜雨\n壁炉", duration=60, tags=["雨声"]))], 3)
        self.service.update(PlayerState(info=info, playback_status="Paused", position_us=1200000, can_next=True))
        current = self.props.GetAll(IFACE_PLAYER)
        deadline = time.monotonic() + 2
        while current["PlaybackStatus"] != "Paused" and time.monotonic() < deadline:
            time.sleep(0.01)
            current = self.props.GetAll(IFACE_PLAYER)
        self.assertEqual(current["PlaybackStatus"], "Paused")
        self.assertEqual(current["Metadata"]["xesam:title"], "夜雨\n壁炉")
        self.assertEqual(current["Metadata"]["xesam:artist"], ["wnoise"])
        self.assertEqual(int(current["Position"]), 1200000)
        self.assertTrue(current["CanGoNext"])
        self.props.Set(IFACE_PLAYER, "Volume", dbus.Double(0.37))
        self.assertEqual(self.service.poll(), [("volume", 0.37)])


if __name__ == "__main__":
    unittest.main()

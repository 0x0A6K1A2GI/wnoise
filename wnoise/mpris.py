"""MPRIS 媒体接口（org.mpris.MediaPlayer2），让桌面壳与媒体键识别正在播放的白噪音。"""

from __future__ import annotations

import os
import queue
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .player import LayerControls

try:
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop, threads_init
    from gi.repository import GLib
except ImportError:  # pragma: no cover - 缺少 D-Bus 绑定时静默关闭媒体接口
    dbus = None
    DBusGMainLoop = threads_init = GLib = None

BUS_NAME = "org.mpris.MediaPlayer2.wnoise"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
IFACE_ROOT = "org.mpris.MediaPlayer2"
IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
TRACK_PATH_PREFIX = "/org/wnoise/track/"
MAX_VOLUME = 1.5

SUPPORTED_MIME_TYPES = (
    "audio/mp4",
    "audio/mpeg",
    "audio/flac",
    "audio/ogg",
    "audio/opus",
    "audio/wav",
    "audio/aac",
    "audio/webm",
)

INTROSPECTION_XML = f"""<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="{IFACE_ROOT}">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="{IFACE_PLAYER}">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <signal name="Seeked">
      <arg name="Position" type="x"/>
    </signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="read"/>
    <property name="Rate" type="d" access="read"/>
    <property name="Shuffle" type="b" access="read"/>
    <property name="Metadata" type="a{{sv}}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
  <interface name="org.freedesktop.DBus.Properties">
    <method name="Get">
      <arg name="interface" type="s" direction="in"/>
      <arg name="property" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="GetAll">
      <arg name="interface" type="s" direction="in"/>
      <arg name="properties" type="a{{sv}}" direction="out"/>
    </method>
    <method name="Set">
      <arg name="interface" type="s" direction="in"/>
      <arg name="property" type="s" direction="in"/>
      <arg name="value" type="v" direction="in"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml" type="s" direction="out"/>
    </method>
  </interface>
</node>
"""


@dataclass(frozen=True)
class TrackInfo:
    """当前播放内容的展示信息。track_number 变化代表切歌。"""

    title: str
    artists: tuple[str, ...]
    album: str
    url: str | None
    length_us: int
    track_number: int

    @property
    def track_id(self) -> str:
        return f"{TRACK_PATH_PREFIX}{self.track_number}"


@dataclass(frozen=True)
class PlayerState:
    info: TrackInfo
    playback_status: str = "Playing"
    volume: float = 0.8
    position_us: int = 0
    can_next: bool = False
    can_previous: bool = False


def now_playing(layers: Sequence[LayerControls], track_number: int) -> TrackInfo:
    if len(layers) == 1:
        track = layers[0].track
        length_us = int(round(track.duration * 1_000_000)) if track.duration and track.duration > 0 else 0
        return TrackInfo(
            title=track.name,
            artists=("wnoise",),
            album=" · ".join(track.tags),
            url=track.path.resolve().as_uri(),
            length_us=length_us,
            track_number=track_number,
        )
    return TrackInfo(
        title=" + ".join(layer.track.name for layer in layers),
        artists=("wnoise",),
        album="混音",
        url=None,
        length_us=0,
        track_number=track_number,
    )


def playback_position_us(played_seconds: float, length_us: int) -> int:
    """播放位置（微秒）；已知时长时按循环取模。"""
    played_us = max(0, int(played_seconds * 1_000_000))
    return played_us % length_us if length_us > 0 else played_us


def clamp_volume(volume: float) -> float:
    return round(max(0.0, min(MAX_VOLUME, float(volume))), 3)


def metadata_fields(info: TrackInfo) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "mpris:trackid": info.track_id,
        "xesam:title": info.title,
        "xesam:artist": list(info.artists),
    }
    if info.album:
        metadata["xesam:album"] = info.album
    if info.url:
        metadata["xesam:url"] = info.url
    if info.length_us > 0:
        metadata["mpris:length"] = info.length_us
    return metadata


if dbus is not None:

    def dbus_metadata(info: TrackInfo) -> dbus.Dictionary:
        fields = metadata_fields(info)
        return dbus.Dictionary(
            {
                "mpris:trackid": dbus.ObjectPath(fields["mpris:trackid"]),
                "xesam:title": dbus.String(fields["xesam:title"]),
                "xesam:artist": dbus.Array([dbus.String(a) for a in fields["xesam:artist"]], signature="s"),
                **({"xesam:album": dbus.String(fields["xesam:album"])} if "xesam:album" in fields else {}),
                **({"xesam:url": dbus.String(fields["xesam:url"])} if "xesam:url" in fields else {}),
                **({"mpris:length": dbus.Int64(fields["mpris:length"])} if "mpris:length" in fields else {}),
            },
            signature="sv",
        )

    class _MediaObject(dbus.service.Object):
        def __init__(self, connection: dbus.BusConnection, path: str, service: MediaService):
            super().__init__(connection, path)
            self._service = service

        def _root_properties(self) -> dict[str, Any]:
            return {
                "CanQuit": dbus.Boolean(True),
                "CanRaise": dbus.Boolean(False),
                "HasTrackList": dbus.Boolean(False),
                "Identity": dbus.String("wnoise"),
                "DesktopEntry": dbus.String("wnoise"),
                "SupportedUriSchemes": dbus.Array(["file"], signature="s"),
                "SupportedMimeTypes": dbus.Array(list(SUPPORTED_MIME_TYPES), signature="s"),
            }

        def _player_properties(self) -> dict[str, Any]:
            state = self._service.snapshot()
            return {
                "PlaybackStatus": dbus.String(state.playback_status),
                "LoopStatus": dbus.String("Track"),
                "Rate": dbus.Double(1.0),
                "Shuffle": dbus.Boolean(False),
                "Metadata": dbus_metadata(state.info),
                "Volume": dbus.Double(state.volume),
                "Position": dbus.Int64(state.position_us),
                "MinimumRate": dbus.Double(1.0),
                "MaximumRate": dbus.Double(1.0),
                "CanGoNext": dbus.Boolean(state.can_next),
                "CanGoPrevious": dbus.Boolean(state.can_previous),
                "CanPlay": dbus.Boolean(True),
                "CanPause": dbus.Boolean(True),
                "CanSeek": dbus.Boolean(False),
                "CanControl": dbus.Boolean(True),
            }

        def _section(self, interface: str) -> dict[str, Any] | None:
            if interface == IFACE_ROOT:
                return self._root_properties()
            if interface == IFACE_PLAYER:
                return self._player_properties()
            return None

        @dbus.service.method(dbus.INTROSPECTABLE_IFACE, in_signature="", out_signature="s")
        def Introspect(self):  # noqa: N802 - D-Bus 方法名
            return INTROSPECTION_XML

        @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
        def Get(self, interface, prop):  # noqa: N802
            section = self._section(str(interface))
            if section is None or str(prop) not in section:
                raise dbus.exceptions.DBusException(
                    f"Unknown property {interface}.{prop}",
                    name="org.freedesktop.DBus.Error.UnknownProperty",
                )
            return section[str(prop)]

        @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):  # noqa: N802
            return self._section(str(interface)) or dbus.Dictionary({}, signature="sv")

        @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ssv", out_signature="")
        def Set(self, interface, prop, value):  # noqa: N802
            if str(interface) == IFACE_PLAYER and str(prop) == "Volume":
                self._service.submit(("volume", clamp_volume(float(value))))
                return
            raise dbus.exceptions.DBusException(
                f"Property {interface}.{prop} is read-only",
                name="org.freedesktop.DBus.Error.PropertyReadOnly",
            )

        @dbus.service.method(IFACE_ROOT, in_signature="", out_signature="")
        def Raise(self):  # noqa: N802
            pass

        @dbus.service.method(IFACE_ROOT, in_signature="", out_signature="")
        def Quit(self):  # noqa: N802
            self._service.submit(("quit",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def Next(self):  # noqa: N802
            self._service.submit(("next",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def Previous(self):  # noqa: N802
            self._service.submit(("previous",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def Pause(self):  # noqa: N802
            self._service.submit(("pause",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def PlayPause(self):  # noqa: N802
            self._service.submit(("playpause",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def Stop(self):  # noqa: N802
            self._service.submit(("stop",))

        @dbus.service.method(IFACE_PLAYER, in_signature="", out_signature="")
        def Play(self):  # noqa: N802
            self._service.submit(("play",))

        @dbus.service.signal(dbus.PROPERTIES_IFACE, signature="sa{sv}as")
        def PropertiesChanged(self, interface, changed, invalidated):  # noqa: N802
            pass

        @dbus.service.signal(IFACE_PLAYER, signature="x")
        def Seeked(self, position):  # noqa: N802
            pass

else:  # pragma: no cover
    _MediaObject = None


class MediaService:
    """在后台 GLib 线程中提供 MPRIS 对象；媒体命令通过 poll() 交回播放会话。"""

    def __init__(self, address: str | None = None) -> None:
        self.address = address
        self._commands: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._lock = threading.Lock()
        self._state: PlayerState | None = None
        self._loop: Any = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._bus: Any = None
        self._bus_name: Any = None
        self._object: _MediaObject | None = None

    def start(self) -> bool:
        if dbus is None:
            return False
        self._thread = threading.Thread(target=self._run, name="wnoise-mpris", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        return self._object is not None

    def _run(self) -> None:
        try:
            DBusGMainLoop(set_as_default=True)
            threads_init()
            self._bus = dbus.bus.BusConnection(self.address) if self.address else dbus.SessionBus(private=True)
            # BusName 被垃圾回收时释放总线名，必须持有引用直到会话结束。
            self._bus_name = dbus.service.BusName(BUS_NAME, self._bus, do_not_queue=True)
            self._object = _MediaObject(self._bus, OBJECT_PATH, self)
            loop = GLib.MainLoop()
            self._loop = loop
        except Exception:
            self._bus_name = None
            self._close_bus()
            self._ready.set()
            return
        self._ready.set()
        try:
            loop.run()
        finally:
            self._object = None
            self._loop = None
            self._bus_name = None  # 在断开连接前释放总线名
            self._close_bus()

    def _close_bus(self) -> None:
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:
                pass
            self._bus = None

    def _quit_loop(self) -> bool:
        if self._loop is not None:
            self._loop.quit()
        return False

    def close(self) -> None:
        # idle_add 保证在主循环真正开始运行后才退出，避免启动瞬间 quit 丢失。
        if self._loop is not None and GLib is not None:
            GLib.idle_add(self._quit_loop)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._thread = None
        self._object = None

    def snapshot(self) -> PlayerState:
        with self._lock:
            return self._state if self._state is not None else PlayerState(
                info=TrackInfo("", (), "", None, 0, 0)
            )

    def submit(self, command: tuple[Any, ...]) -> None:
        """供 D-Bus 回调线程提交媒体命令。"""
        self._commands.put(command)

    def poll(self) -> list[tuple[Any, ...]]:
        commands: list[tuple[Any, ...]] = []
        while True:
            try:
                commands.append(self._commands.get_nowait())
            except queue.Empty:
                return commands

    def update(self, state: PlayerState) -> None:
        state = PlayerState(
            info=state.info,
            playback_status=state.playback_status,
            volume=clamp_volume(state.volume),
            position_us=int(state.position_us),
            can_next=state.can_next,
            can_previous=state.can_previous,
        )
        with self._lock:
            previous = self._state
            self._state = state
        if previous is None or dbus is None:
            return
        changed: dict[str, Any] = {}
        if state.playback_status != previous.playback_status:
            changed["PlaybackStatus"] = dbus.String(state.playback_status)
        if state.volume != previous.volume:
            changed["Volume"] = dbus.Double(state.volume)
        if state.can_next != previous.can_next:
            changed["CanGoNext"] = dbus.Boolean(state.can_next)
        if state.can_previous != previous.can_previous:
            changed["CanGoPrevious"] = dbus.Boolean(state.can_previous)
        if state.info != previous.info:
            changed["Metadata"] = dbus_metadata(state.info)
        if changed and self._object is not None:
            GLib.idle_add(self._emit_changed, changed)

    def _emit_changed(self, changed: dict[str, Any]) -> bool:
        if self._object is not None:
            self._object.PropertiesChanged(IFACE_PLAYER, changed, dbus.Array([], signature="s"))
        return False

    def notify_seeked(self, position_us: int) -> None:
        if self._object is not None and GLib is not None:
            GLib.idle_add(self._emit_seeked, int(position_us))

    def _emit_seeked(self, position_us: int) -> bool:
        if self._object is not None:
            self._object.Seeked(dbus.Int64(position_us))
        return False


def start_media_service() -> MediaService | None:
    """启动 MPRIS 服务；非 Linux、缺少 D-Bus 绑定、已禁用或已有同名会话时返回 None。"""
    if sys.platform != "linux" or os.environ.get("WHITENOISE_MPRIS") == "0" or dbus is None:
        return None
    service = MediaService()
    return service if service.start() else None

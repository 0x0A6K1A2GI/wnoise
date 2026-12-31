import os
import select
import shutil
import socket
import struct
import subprocess
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory


from wnoise.library import Track
from wnoise.native_player import HELPER_PROTOCOL, NativeLayer, NativePlayer, helper_protocol_supported


HELPER = Path(__file__).resolve().parents[1] / "build" / "wnoise-player"
M4A_TEST_HELPER = HELPER.with_name("wnoise-player-m4a-test")


def send_message(sock, payload):
    sock.sendall(struct.pack(">I", len(payload)) + payload)


def recv_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def recv_message(sock):
    header = recv_exact(sock, 4)
    if len(header) < 4:
        return b""
    (length,) = struct.unpack(">I", header)
    return recv_exact(sock, length)


@unittest.skipUnless(HELPER.is_file(), "run make c-player to test the native backend")
class NativePlayerTests(unittest.TestCase):
    def test_protocol_probe_reports_current_version(self):
        result = subprocess.run([HELPER, "--protocol"], capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), str(HELPER_PROTOCOL))
        self.assertTrue(helper_protocol_supported(str(HELPER)))

    def render_pcm(self, length, *layers, helper=HELPER):
        control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with control, child:
            control.settimeout(3)
            fd = child.fileno()
            command = [helper, str(fd), "pcm", *layers]
            with subprocess.Popen(command, pass_fds=(fd,), stdout=subprocess.PIPE) as player:
                child.close()
                try:
                    self.assertEqual(recv_message(control), b"ok")
                    samples = bytearray()
                    while len(samples) < length:
                        readable, _, _ = select.select([player.stdout], [], [], 3)
                        self.assertTrue(readable, "PCM output timed out")
                        chunk = os.read(player.stdout.fileno(), length - len(samples))
                        self.assertTrue(chunk, "PCM output ended early")
                        samples.extend(chunk)
                    send_message(control, b"q")
                    self.assertEqual(player.wait(timeout=3), 0)
                    return samples
                finally:
                    if player.poll() is None:
                        player.kill()

    def test_null_output_handles_framed_controls(self):
        with TemporaryDirectory() as directory:
            track = Path(directory) / "雨 声.wav"
            with wave.open(str(track), "wb") as output:
                output.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                output.writeframes(struct.pack("<hh", 1000, -1000) * 4800)
            player = NativePlayer(str(HELPER), "null")
            layer = NativeLayer(Track(1, track.name, track, "雨声", track.stat().st_size, 1.0, 80), 80, 0, player)
            try:
                player.start([layer], [0.0])
                layer.sync_volume()
                layer.toggle_pause()
                layer.toggle_pause()
                player.replace(layer)
                self.assertTrue(player.is_alive())
            finally:
                player.stop()

    def test_two_pcm_tracks_mix_across_loop_boundaries(self):
        with TemporaryDirectory() as directory:
            tracks = [Path(directory) / name for name in ("a.wav", "分层 b.wav")]
            # 1000 帧不是播放器 480 帧块长的倍数，能检测循环处填零或丢帧。
            for track, amplitude in zip(tracks, (8192, 4096)):
                with wave.open(str(track), "wb") as output:
                    output.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                    output.writeframes(struct.pack("<hh", amplitude, -amplitude) * 1000)
            expected = struct.pack("=ff", 0.25, -0.25) * 2400
            self.assertEqual(self.render_pcm(len(expected), "0.5", tracks[0], "1", tracks[1]), expected)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed to encode the AAC fixture")
    @unittest.skipUnless(M4A_TEST_HELPER.is_file(), "run make test-native to test the M4A parser")
    def test_m4a_matches_ffmpeg_across_loop_boundaries(self):
        with TemporaryDirectory() as directory:
            track = Path(directory) / "short.m4a"
            # 使用整 AAC 帧和精确的时间基，生成原生解析器支持的单段 edit list。
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=473:sample_rate=44100:duration=0.15",
                 "-af", "atrim=end_sample=5120", "-ac", "2", "-c:a", "aac",
                 "-movie_timescale", "44100", "-movflags", "+faststart", track],
                check=True, timeout=10,
            )
            # 测试版只允许自写解复用，普通版通过 .mp4 路径进入 FFmpeg 解复用。
            reference = track.with_suffix(".mp4")
            reference.symlink_to(track)
            length = 20000 * struct.calcsize("=ff")
            native = self.render_pcm(length, "1", track, helper=M4A_TEST_HELPER)
            self.assertEqual(native, self.render_pcm(length, "1", reference))

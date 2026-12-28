import os
import select
import socket
import struct
import subprocess
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory


HELPER = Path(__file__).resolve().parents[1] / "build" / "wnoise-player"


@unittest.skipUnless(HELPER.is_file(), "run make c-player to test the native backend")
class NativePlayerTests(unittest.TestCase):
    def test_two_pcm_tracks_mix_across_loop_boundaries(self):
        with TemporaryDirectory() as directory:
            tracks = [Path(directory) / name for name in ("a.wav", "分层 b.wav")]
            # 1000 帧不是播放器 480 帧块长的倍数，能检测循环处填零或丢帧。
            for track, amplitude in zip(tracks, (8192, 4096)):
                with wave.open(str(track), "wb") as output:
                    output.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                    output.writeframes(struct.pack("<hh", amplitude, -amplitude) * 1000)
            control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with control, child:
                control.settimeout(3)
                fd = child.fileno()
                command = [HELPER, str(fd), "pcm", "0.5", tracks[0], "1", tracks[1]]
                with subprocess.Popen(command, pass_fds=(fd,), stdout=subprocess.PIPE) as player:
                    child.close()
                    try:
                        self.assertEqual(control.recv(256), b"ok")
                        expected = struct.pack("=ff", 0.25, -0.25) * 2400
                        samples = bytearray()
                        while len(samples) < len(expected):
                            readable, _, _ = select.select([player.stdout], [], [], 3)
                            self.assertTrue(readable, "PCM output timed out")
                            chunk = os.read(player.stdout.fileno(), len(expected) - len(samples))
                            self.assertTrue(chunk, "PCM output ended early")
                            samples.extend(chunk)
                        self.assertEqual(samples, expected)
                        control.send(b"q")
                        self.assertEqual(player.wait(timeout=3), 0)
                    finally:
                        if player.poll() is None:
                            player.kill()

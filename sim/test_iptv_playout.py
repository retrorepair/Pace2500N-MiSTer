"""Exercise the IPTV encoder over HTTP, including a TS PID change at an HLS splice."""
import functools
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
from pace_playout import NULL, Session, Weaver, live_input, live_video_filter, pid_of
from pace_channels import Media

FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')


class Renditions(unittest.TestCase):
    def test_global_quality_ranks_playable_plex_versions(self):
        versions = [dict(width=w, height=h, bitrate=b, Part=[dict(key='/library/parts/' + name)])
                    for w, h, b, name in [(640, 480, 800, 'sd'), (1920, 1080, 2000, 'hd'),
                                          (1920, 1080, 9000, 'original'), (3840, 2160, 16000, 'missing')]]
        versions[-1]['Part'][0]['accessible'] = False
        m = Media.__new__(Media)
        m.plex_metadata = lambda _: {'Media': versions}
        for quality, first in [('Best available', 'original'), ('Balanced', 'hd'), ('Lowest bandwidth', 'sd')]:
            m.s = {'stream_quality': quality}
            self.assertEqual(m.plex_parts('10')[0]['key'], '/library/parts/' + first)

    def test_bitrate_ranking_and_related_audio_when_resolution_is_missing(self):
        master = '#EXTM3U\n' + ''.join(
            f'#EXT-X-STREAM-INF:BANDWIDTH={rate},AUDIO="english"\n{rate}.m3u8\n'
            for rate in (1000000, 3300000, 640000))
        with patch('pace_playout.get_playlist', return_value=('https://example.test/master.m3u8', master)):
            for retry, program in [(0, 1), (1, 0), (2, 2), (3, 1)]:
                cmd = live_input('https://example.test/live.m3u8', retry, lambda _: None)
                self.assertEqual(cmd[-4:], ['-map', f'0:p:{program}:v:0', '-map', f'0:p:{program}:a:0'])
            self.assertEqual(live_input('https://example.test/live.m3u8', 0, print, 'Lowest bandwidth')[-1], '0:p:2:a:0')
        with patch('pace_playout.get_playlist', side_effect=OSError):
            self.assertEqual(live_input('https://example.test/media.m3u8', 0, print)[-1], '0:a:0')

    def test_incomplete_tv_audio_is_dropped_as_a_whole(self):
        def packets(frame, first_cc):
            pes = bytes.fromhex('000001c00243800000') + frame
            for offset in range(0, len(pes), 184):
                part = pes[offset:offset+184]
                cc = (first_cc + offset // 184) & 15
                padding = 184 - len(part)
                header = bytes((0x47, 0x41 if offset == 0 else 0x01, 0x02, cc | (0x30 if padding else 0x10)))
                yield header + (bytes([padding - 1]) + bytes(padding - 1) if padding else b'') + part

        good = list(packets(b'G' * 576, 12))
        broken = list(packets(b'B' * 576, 0))
        video = bytes.fromhex('47020010') + bytes(184)
        for interrupted in (broken[:2], broken[:1] + broken[2:]):
            weaver = Weaver(b'', (512, 258), tv_audio_pid=258)
            out = [weaver.packet(p) for p in [*interrupted, video, *good, *[NULL] * 4]]
            self.assertEqual(out[len(interrupted)][4:], video[4:])
            self.assertEqual([p[4:] for p in out if pid_of(p) == 258], [p[4:] for p in good])


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipUnless(FFMPEG and FFPROBE, 'requires ffmpeg and ffprobe')
class LiveMedia(unittest.TestCase):
    def ffmpeg(self, *args):
        return subprocess.run([FFMPEG, '-v', 'error', *args], check=True,
                              capture_output=True, timeout=40).stdout

    def test_geometry_during_programme_and_advert(self):
        # Changing side colours expose an accidental zoom even in stretch mode.
        for letterbox in (False, True):
            src = ("color=white:s=320x180:r=25:d=10,"
                   "drawbox=x=0:w=40:h=ih:c=black:t=fill:enable='lt(t,6)',"
                   "drawbox=x=280:w=40:h=ih:c=black:t=fill:enable='lt(t,6)',"
                   "drawbox=x=0:w=40:h=ih:c=red:t=fill:enable='gte(t,6)',"
                   "drawbox=x=280:w=40:h=ih:c=red:t=fill:enable='gte(t,6)'")
            frames = self.ffmpeg('-f', 'lavfi', '-i', src, '-vf', live_video_filter(letterbox)
                                 + ',scale=16:12:flags=neighbor,format=gray', '-f', 'rawvideo', '-')
            def pixel(second, x, y):
                return frames[(25 * second * 12 + y) * 16 + x]
            self.assertEqual(len(frames), 250 * 16 * 12)
            self.assertLess(pixel(1, 0, 6), 8)
            self.assertGreater(pixel(5, 0, 0), 245)
            self.assertTrue(60 < pixel(9, 0, 6) < 100)
            self.assertEqual(pixel(9, 8, 0) < 8, letterbox)

    def test_zoom_holds_through_dark_shots_and_one_sided_logos(self):
        from pace_geometry import live_pillarbox_mask
        src = ("color=white:s=320x180:r=25:d=17,drawbox=x=0:w=40:h=ih:c=black:t=fill,"
               "drawbox=x=280:w=40:h=ih:c=black:t=fill,"
               "drawbox=w=iw:h=ih:c=black:t=fill:enable='between(t,5,11)',"
               "drawbox=x=0:w=40:h=ih:c=white:t=fill:enable='gte(t,7)',"
               "drawbox=x=280:w=40:h=ih:c=white:t=fill:enable='gte(t,12)'")
        mask = self.ffmpeg('-f', 'lavfi', '-i', src, '-vf', live_pillarbox_mask() + ',scale=1:1:flags=neighbor',
                           '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', '-')
        self.assertEqual(set(mask[20:70]), {255})
        self.assertEqual(mask[-1], 0)

    def test_mask_rejects_other_framings_and_accepts_anamorphic_pal(self):
        from pace_geometry import live_pillarbox_mask
        for size, filters, expected in [
                ('720x576', 'setsar=64/45,drawbox=x=0:w=90:h=ih:c=black:t=fill,'
                            'drawbox=x=630:w=90:h=ih:c=black:t=fill', 255),
                ('320x240', 'setsar=1,drawbox=x=0:w=40:h=ih:c=black:t=fill,'
                            'drawbox=x=280:w=40:h=ih:c=black:t=fill', 0),
                ('320x180', 'drawbox=x=0:w=80:h=ih:c=black:t=fill', 0),
                ('320x180', 'drawbox=x=0:w=40:h=ih:c=black:t=fill,'
                            'drawbox=x=280:w=40:h=ih:c=black:t=fill,'
                            'drawbox=y=0:w=iw:h=24:c=black:t=fill', 0),
                ('320x180', 'drawbox=w=iw:h=ih:c=black:t=fill', 0)]:
            with self.subTest(size=size, filters=filters):
                mask = self.ffmpeg('-f', 'lavfi', '-i', f'color=white:s={size}:r=25:d=5,{filters}',
                                   '-vf', live_pillarbox_mask() + ',scale=1:1:flags=neighbor',
                                   '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'gray', '-')
                self.assertEqual(mask[-1], expected)
                self.assertEqual(mask[0], 0)

    def test_master_quality_splice_picture_and_audio_continuity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # The first rendition is blue throughout. The best rendition's
            # returning programme changes video PID and restarts timestamps.
            for name, size, colour, pid, version in [
                    ('low', '160x90', 'blue', 256, 0),
                    ('break', '320x180', 'red', 256, 0),
                    ('show', '320x180', 'lime', 300, 1)]:
                self.ffmpeg('-f', 'lavfi', '-i', f'color={colour}:s={size}:r=25',
                            '-f', 'lavfi', '-i', 'sine=r=48000', '-t', '3', '-c:v', 'libx264',
                            '-g', '25', '-c:a', 'aac', '-streamid', f'0:{pid}', '-streamid', '1:257',
                            '-tables_version', str(version), '-f', 'mpegts', str(root / (name + '.ts')))
            header = '#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXT-X-MEDIA-SEQUENCE:0\n'
            for name, files in [('high', ('break', 'show')), ('low', ('low', 'low'))]:
                (root / (name + '.m3u8')).write_text(header + f'#EXTINF:3,\n{files[0]}.ts\n'
                    f'#EXT-X-DISCONTINUITY\n#EXTINF:3,\n{files[1]}.ts\n#EXT-X-ENDLIST\n')
            (root / 'master.m3u8').write_text('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=160x90\n'
                'low.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=320x180\nhigh.m3u8\n')
            http = ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHandler, directory=tmp))
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                c = SimpleNamespace(url=f'http://127.0.0.1:{http.server_port}/master.m3u8',
                                    audio_pid=258, video_pid=512, pmt_pid=4096, sid=1001)
                server = SimpleNamespace(settings={'ffmpeg': FFMPEG}, log=lambda _: None)
                session = Session.__new__(Session)
                session.chan, session.srv, session.letterbox = c, server, True
                cmd = session.live_cmd(0)
                output = root / 'programme.ts'
                subprocess.run([*cmd[:-1], str(output)], check=True, capture_output=True, timeout=40)
            finally:
                http.shutdown()
                http.server_close()
            rgb = self.ffmpeg('-i', str(output), '-vf', 'scale=1:1:flags=neighbor,format=rgb24',
                              '-f', 'rawvideo', '-')
            self.assertGreaterEqual(len(rgb) // 3, 145)
            self.assertGreater(rgb[3 * 25], 220)
            self.assertGreater(rgb[-2], 220)
            data = json.loads(subprocess.check_output([FFPROBE, '-v', 'error', '-select_streams', 'a:0',
                '-show_entries', 'stream=codec_name,sample_rate:packet=pts,duration', '-of', 'json', str(output)]))
            self.assertEqual(data['streams'][0]['codec_name'], 'mp2')
            packets = data['packets']
            self.assertGreater(len(packets), 240)
            self.assertTrue(all(b['pts'] - a['pts'] == 2160 for a, b in zip(packets, packets[1:])))
            ts = output.read_bytes()
            starts = sum(ts[i+1:i+3] == bytes((0x41, 0x02)) for i in range(0, len(ts), 188))
            self.assertEqual(starts, len(packets))
            # The board receives the Weaver's output. Reassemble its audio ES
            # and compare every byte, including the last buffered frame.
            weaver = Weaver(b'', (512, 258), tv_audio_pid=258)
            original, woven = [], []
            for i in range(0, len(ts), 188):
                packet = ts[i:i+188]
                emitted = weaver.packet(packet)
                if pid_of(packet) == 258 and packet[3] & 0x10:
                    original.append(packet[4:])
                if pid_of(emitted) == 258:
                    woven.append(emitted[4:])
            while weaver.audio_frames.ready:
                woven.append(weaver.packet()[4:])
            self.assertEqual(woven, original)


if __name__ == '__main__':
    unittest.main()

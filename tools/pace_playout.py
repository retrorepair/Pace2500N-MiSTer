#!/usr/bin/env python3
"""Pace 2500N playout server (PC side): on-demand transcoding for the MiSTer.

  pace_playout.py LINEUP.json [--port 8250]

The MiSTer relay (tools/mister/pace_live_relay.py) asks for
  GET /tune?video=0xVVVV&audio=0xAAAA
with the demux routing registers the firmware wrote when it tuned. If the
video PID belongs to a channel in the line-up, the server works out what that
channel is showing right now, transcodes it from its source with ffmpeg
(MPEG-2 720x576i + MPEG-1 Layer II 48 kHz, the formats the box decodes) and
sends it as a 6.25 Mbit/s transport stream with the line-up's guide data
woven in. The home transponder carries the full guide and background audio
when configured. It retains its guide and service map without an audio file.

Nothing is transcoded unless the box asks: when the relay disconnects
(channel change, core stopped) the transcode stops at once. The only buffer is
the one being played from.

Each schedule item (programme part, advert/continuity spot) is one ffmpeg run;
at every item boundary the server re-reads the schedule at the position the
box will have reached (start time + bytes sent / rate), so the picture stays
locked to the guide's clock however long it runs.

GET /           status page (what is on, what is being streamed)
GET /now.json   the same as JSON
"""
import argparse, json, os, queue, select, socket, subprocess, sys, threading, time
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urljoin

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pace_channels import (RATE, RadioStation, LiveChannel, load_radio, load_settings, load_lineup, read_lineup, redact,
                           preferred_versions,
                           lineup_tables, carousel,  # noqa: E402
                           MUSIC_PID, MUSIC_PMT, MUSIC_SID, HOME_TSID, CHAN_TSID, transport_of)
from pace_radio import RadioMetadata
from pace_teletext import Carousel as TeletextCarousel
from pace_teletext_pages import InformationPages
from pace_subtitles import SubtitleReader
from pace_hls_subtitles import attributes, get as get_playlist

P = 188
NULL = bytes([0x47, 0x1f, 0xff, 0x10]) + b'\xff' * 184
VIDEO_KBPS, AUDIO_KBPS = 4300, 192
SI_RATE = 125000                # carousel byte rate (1 Mbit/s)
CHUNK_PACKETS = 348
# The 2002 reference's channel excerpts measured about -24 LUFS. Keep the
# Guide 10 LU below TV, with room for the MP2 encoder's peak overshoot.
TV_LUFS, GUIDE_LUFS, TRUE_PEAK = -24, -34, -3
STEREO_48K = 'aresample=48000,aformat=channel_layouts=stereo'
# One MPEG-1 Layer II frame at 192 kb/s and 48 kHz is 576 bytes (24 ms).
# Five-frame bursts from the default TS mux put extra pressure on the decoder.
MP2_FRAME_BYTES = AUDIO_KBPS * 3
MP2_PES = ['-pes_payload_size', str(MP2_FRAME_BYTES)]


def normalised_audio(target, *, live=False):
    stereo = 'aresample=48000:async=1,aformat=channel_layouts=stereo' if live else STEREO_48K
    filters = f'{stereo},loudnorm=I={target}:TP={TRUE_PEAK}:LRA=18,aresample=48000'
    # The source clock may jump at an HLS splice. After resampling, timestamp
    # the continuous output PCM by sample count, preserving the initial A/V offset.
    return filters + ',asetpts=STARTPTS+N/SR/TB' if live else filters


def pal_video_filter(letterbox, crop=None):
    if letterbox:
        # Fit the source display aspect (including anamorphic SAR) into a
        # 720x576 PAL 4:3 raster whose samples are 16:15. Keep interlaced
        # height divisible by four so both fields get the same border.
        geometry = ("scale='min(720,round(576*dar*15/32)*2)':'min(576,round(720*16/60/dar)*4)'"
                    ':flags=lanczos:interl=-1,pad=720:576:(ow-iw)/2:(oh-ih)/2:black')
    else:
        geometry = 'scale=720:576:flags=lanczos'
    prefix = ('crop=' + ':'.join(str(int(v)) for v in crop) + ',') if crop else ''
    return prefix + geometry + ',setsar=16/15,fps=25,format=yuv420p,setfield=tff'


def live_video_filter(letterbox, *, auto_crop=True, monitor=False):
    """Switch PAL views in the encoder, keeping one IPTV input and one audio timeline."""
    from pace_geometry import live_pillarbox_mask

    # Both views have the same PAL geometry and timestamps. An opaque mask
    # shows the centred 4:3 view. A transparent mask passes the normal view.
    centre = "crop=w='max(2,min(iw,round(ih*4/(3*max(sar,0.01))/2)*2))'"
    watch = ''
    if monitor:
        # Inspect a thumbnail from the same input. A normal static shot emits
        # one event. A later scene change re-arms recovery after an actual tune.
        watch = ("split[video][watch];[watch]fps=3,scale=96:54:flags=area,"
                 "freezedetect=n=-60dB:d=20,scdet=threshold=6,"
                 "metadata=mode=print:key=lavfi.freezedetect.freeze_start:file='pipe\\:2':direct=1,"
                 "metadata=mode=print:key=lavfi.scd.time:file='pipe\\:2':direct=1,nullsink;[video]")
    if not auto_crop:
        return watch + pal_video_filter(letterbox)
    return (watch + f'fps=25,split=3[normal][centre][sample];'
            f'[normal]{pal_video_filter(letterbox)}[base];'
            f'[centre]{centre},{pal_video_filter(False)}[zoom];'
            f'[sample]{live_pillarbox_mask()}[mask];'
            f'[zoom][mask]alphamerge[foreground];'
            f'[base][foreground]overlay,setsar=16/15,setfield=tff')


def live_input(url, retry, log, quality='Best available'):
    """Select an HLS program and its audio, keeping media playlists and plain TS usable."""
    source, program = url, '0'
    options = ['-rw_timeout', '10000000', '-protocol_whitelist', 'http,https,tcp,tls,crypto',
               '-fflags', '+discardcorrupt']
    if '.m3u8' in url.lower():
        # An ad splice may give the returning programme a new elementary PID.
        options += ['-extension_picky', '0', '-seg_format_options', 'merge_pmt_versions=1']
        try:
            base, playlist = get_playlist(url)
            variants = []
            rows = [line.strip() for line in playlist.splitlines() if line.strip()]
            programs = (i for i, line in enumerate(rows) if line.startswith('#EXT-X-STREAM-INF:'))
            for index, i in enumerate(programs):
                line = rows[i]
                tags = attributes(line)
                width, _, height = tags.get('RESOLUTION', '').partition('x')
                pixels = int(width or 0) * int(height or 0)
                bandwidth = int(tags.get('BANDWIDTH', 0))
                codecs = tags.get('CODECS', '').lower().split(',')
                if not pixels and all(c.startswith(('mp4a', 'ac-3', 'ec-3', 'opus')) for c in codecs):
                    continue
                child = rows[i+1] if i+1 < len(rows) and not rows[i+1].startswith('#') else ''
                variants.append((pixels, bandwidth, index, tags.get('RESOLUTION', ''), child))
            if variants:
                variants.sort(key=lambda variant: variant[:2], reverse=True)
                variants = preferred_versions(variants, quality)
                # Pluto's inspected master carries both a separate audio group
                # and multiplexed A/V in the selected child. Keeping those
                # tracks on one media timeline avoids independent ad decisions.
                # If a Pluto child is video only, retry the same master program.
                host = urlparse(base).hostname or ''
                pluto = host == 'pluto.tv' or host.endswith('.pluto.tv')
                if pluto:
                    options += ['-live_start_index', '-1', '-dts_delta_threshold', '1']
                rank = retry // 2 if pluto else retry
                _, bitrate, index, resolution, child = variants[rank % len(variants)]
                program = f'0:p:{index}'
                source = base
                if pluto and retry % 2 == 0 and child and '{$' not in child:
                    child_url = urljoin(base, child)
                    if urlparse(child_url).scheme in ('http', 'https'):
                        source, program = child_url, '0'
                log(f'HLS rendition {index}: {resolution or "resolution unlisted"}, {bitrate / 1000000:.2f} Mbit/s')
        except (OSError, ValueError, HTTPException):
            log('HLS master lookup unavailable; opening the configured feed directly')
    return [*options, '-i', source, '-map', program + ':v:0', '-map', program + ':a:0']


def pal_encoder(quality):
    # Keep peak video inside the fixed 6.25 Mbit/s transport budget.
    best = quality not in ('Balanced', 'Lowest bandwidth')
    rate = 4600 if best else 3400 if quality == 'Lowest bandwidth' else VIDEO_KBPS
    return ['-c:v', 'mpeg2video', '-flags', '+ilme+ildct', '-g', '12', '-bf', '2',
            *(['-mbd', 'rd', '-trellis', '1'] if best else []),
            '-b:v', f'{rate}k', '-maxrate', '4900k', '-bufsize', '1835k']


def pid_of(p):
    return ((p[1] & 0x1f) << 8) | p[2]


class ClientDisconnected(ConnectionError):
    pass


class MediaStall(RuntimeError):
    """End the response so the relay discards stale data and reopens this same tune."""


class TVAudioFrames:
    """Hold one frame until every TS payload has arrived from the TV encoder."""

    def __init__(self, pid):
        self.pid = pid
        self.ready = deque()
        self.pending = []
        self.remaining = 0
        self.cc = 0

    def accept(self, packet):
        # The local mux puts one 24 ms MP2 frame in each audio PES. A scheduled
        # item can end at *any* TS packet, and a dead encoder can end mid-frame.
        # Abandon that fragment rather than splice the next header into MP2 data.
        flags = packet[3]
        start = 5 + packet[4] if flags & 0x20 else 4
        if packet[1] & 0x80 or flags & 0xc0:
            self.remaining = 0
        elif flags & 0x10 and start < P:
            cc = flags & 15
            if packet[1] & 0x40:
                self.pending.clear()
                self.remaining = 0
                if (start + 9 <= P and packet[start:start+3] == b'\x00\x00\x01'
                        and 0xc0 <= packet[start+3] <= 0xdf):
                    size = 6 + int.from_bytes(packet[start+4:start+6], 'big')
                    if size == 9 + packet[start+8] + MP2_FRAME_BYTES:
                        self.remaining = size
            elif cc != (self.cc + 1) & 15:
                self.remaining = 0
            self.cc = cc
            if self.remaining:
                self.remaining -= P - start
                self.pending.append(packet)
                if self.remaining == 0:
                    self.ready.extend(self.pending)
                if self.remaining <= 0:
                    self.remaining = 0
                    self.pending.clear()


class Weaver:
    """Constant-rate multiplex: the channel's A/V packets pass; every other slot
    (ffmpeg's own PSI, stuffing) carries the next due guide-data packet or a
    null packet. Continuity counters are renumbered for every PID, so the
    joins between ffmpeg runs are seamless to the demux."""
    def __init__(self, si, av_pids, extra=None, tv_audio_pid=None):
        self.av = set(av_pids)
        self.audio_frames = TVAudioFrames(tv_audio_pid) if tv_audio_pid is not None else None
        self.video_pids = self.av - {tv_audio_pid} if self.audio_frames else set()
        self.last_video_slot = 0
        self.last_audio_slot = 0
        self.extra = extra
        self.slot = 0
        self.cc = {}
        self.set_si(si)

    def set_si(self, si):
        """Start the updated carousel at the current point in the output."""
        self.si_data = si
        self.base = self.slot * P / RATE
        self.si = [(i * P / SI_RATE, si[i * P:(i + 1) * P]) for i in range(len(si) // P)
                   if pid_of(si[i * P:(i + 1) * P]) != 0x1fff]
        self.period = len(si) / SI_RATE
        self.k = 0

    def stamp(self, p):
        pid = pid_of(p)
        c = self.cc.get(pid, 15)
        if p[3] & 0x10:
            c = self.cc[pid] = (c + 1) & 15
        return p[:3] + bytes([(p[3] & 0xf0) | c]) + p[4:]

    def packet(self, p=None):
        now = self.slot * P / RATE
        self.slot += 1
        if p is not None:
            pid = pid_of(p)
            if self.audio_frames and pid == self.audio_frames.pid:
                self.audio_frames.accept(p)
            elif pid in self.av:
                if pid in self.video_pids and p[1] & 0x40 and p[3] & 0x10:
                    self.last_video_slot = self.slot
                return self.stamp(p)
        # Use audio or spare mux slots to finish a validated frame, including
        # across item boundaries. Video carries the PCR and keeps its slots.
        if self.audio_frames and self.audio_frames.ready:
            self.last_audio_slot = self.slot
            return self.stamp(self.audio_frames.ready.popleft())
        if self.si:
            due, sp = self.si[self.k % len(self.si)]
            due += self.base + (self.k // len(self.si)) * self.period
            if due <= now:
                self.k += 1
                return self.stamp(sp)
        if self.extra:
            extra = self.extra(now)
            if extra is not None:
                return self.stamp(extra)
        return NULL


class Session:
    """One /tune request."""

    def __init__(self, server, chan, on, connection, *, letterbox=False):
        self.srv, self.connection = server, connection
        self.chan, self.on = chan, on
        self.letterbox = letterbox
        self.start = time.time()
        self.sent = 0
        self.item = None
        self.first_data = False
        self.stopped = threading.Event()
        self.si_interval = 5 if self.srv.stations else 60
        self.refresh = time.monotonic() + self.si_interval
        self.subtitle_reader = None
        self.subtitle_origin = 0.
        self.ttx = TeletextCarousel()
        self.ttx_refresh = -1

    def text_packet(self, when):
        if not self.srv.settings.get('teletext', True):
            return None
        if int(when) != self.ttx_refresh:
            self.ttx_refresh = int(when)
            # A background snapshot uses the actual EPG schedule. Never refresh
            # XMLTV or Plex from the hot A/V output path.
            lines = self.srv._ttx_listings
            self.ttx.pages = self.srv.teletext_pages.pages(lines, getattr(self.chan, 'name', 'TV Guide'))
        reader = self.subtitle_reader
        text = reader.text(max(0, when - self.subtitle_origin - float(self.srv.settings.get('subtitle_delay', .7)))) if reader else ''
        return self.ttx.packet(when, text, reader.raw if reader else None)

    def weaver(self, pids, *, tv_audio_pid=None):
        return Weaver(self.si(), pids, self.text_packet, tv_audio_pid)

    def start_subtitles(self, source, start, length, weaver):
        self.end_subtitles()
        if self.srv.settings.get('teletext_subtitles', True):
            self.subtitle_origin = weaver.slot * P / RATE
            self.subtitle_reader = SubtitleReader(self.srv.media, source, start, length, self.srv.log)

    def end_subtitles(self):
        if self.subtitle_reader:
            self.subtitle_reader.close()
            self.subtitle_reader = None

    def schedule_time(self):
        """The time on air of the next byte (what the box will show when it plays it)."""
        return self.start + self.sent / RATE

    def send(self, data):
        pending = memoryview(data)
        deadline = time.monotonic() + 25
        while pending:
            if self.stopped.is_set():
                raise ClientDisconnected('playout stopped')
            try:
                count = self.connection.send(pending)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ClientDisconnected('box stopped reading')
                select.select([], [self.connection], [], 0.2)
                continue
            except OSError as e:
                raise ClientDisconnected(type(e).__name__) from e
            if count == 0:
                raise ClientDisconnected('box closed the connection')
            self.sent += count
            pending = pending[count:]
            deadline = time.monotonic() + 25

    def si(self):
        return self.srv.carousel(self.schedule_time(), self.on)

    def update_si(self, weaver):
        if time.monotonic() >= self.refresh:
            data = self.si()
            if data is not weaver.si_data:
                weaver.set_si(data)
            self.refresh = time.monotonic() + self.si_interval

    def run(self):
        with self.srv.session_lock:
            if self.srv.closing:
                return
            self.srv.sessions.add(self)
        try:
            self.connection.setblocking(False)
            if self.chan == 'music':
                self.music()
            elif self.chan is None:
                self.guide_only()
            elif isinstance(self.chan, RadioStation):
                self.radio()
            elif isinstance(self.chan, LiveChannel):
                self.live()
            else:
                self.channel()
        except ClientDisconnected as e:
            why = f'box disconnected ({e})'
        except MediaStall as e:
            why = f'{e}; relay will reopen the tuned channel'
        except Exception:
            import traceback
            why = 'error:\n' + traceback.format_exc()
        else:
            why = 'finished'
        finally:
            self.stopped.set()
            self.end_subtitles()
            with self.srv.session_lock:
                self.srv.sessions.discard(self)
        self.srv.log(f'session ended after {self.sent / RATE:.0f} s: {why}')

    def stuff(self, weaver, target=None):
        while target is None or self.sent < target:
            packets = CHUNK_PACKETS if target is None else min(CHUNK_PACKETS, (target - self.sent) // P)
            self.send(b''.join(weaver.packet() for _ in range(packets)))
            self.update_si(weaver)

    def guide_only(self):
        self.srv.log('guide data only (no channel tuned)')
        self.stuff(self.weaver(()))

    def transcode(self, cmd, weaver, target=None):
        """Read complete packets with a bounded stall timeout and reap FFmpeg on every exit."""
        chunks = queue.Queue(maxsize=4)
        finished = threading.Event()
        frozen = threading.Event()
        errors = deque(maxlen=8)
        weaver.last_video_slot = weaver.last_audio_slot = weaver.slot
        live = isinstance(self.chan, LiveChannel)
        recovery_key = (self.connection.getpeername()[0], self.chan.i) if live else None
        with subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as proc:
            def read_errors():
                for line in proc.stderr:
                    if live and line.startswith(b'lavfi.freezedetect.freeze_start='):
                        with self.srv.session_lock:
                            if recovery_key not in self.srv.frozen_channels:
                                self.srv.frozen_channels.add(recovery_key)
                                frozen.set()
                    elif live and line.startswith(b'lavfi.scd.time='):
                        with self.srv.session_lock:
                            self.srv.frozen_channels.discard(recovery_key)
                        frozen.clear()
                    elif not line.startswith(b'frame:'):
                        errors.append(line[-1600:])

            def read():
                try:
                    while not finished.is_set():
                        chunk = proc.stdout.read(P * CHUNK_PACKETS)
                        while not finished.is_set():
                            try:
                                chunks.put(chunk, timeout=0.2)
                                break
                            except queue.Full:
                                continue
                        if not chunk:
                            break
                except OSError:
                    pass

            reader = threading.Thread(target=read, name='ffmpeg output', daemon=True)
            diagnostics = threading.Thread(target=read_errors, name='ffmpeg diagnostics', daemon=True)
            diagnostics.start()
            reader.start()
            try:
                deadline = time.monotonic() + 15
                while target is None or self.sent < target:
                    if self.stopped.is_set():
                        raise ClientDisconnected('playout stopped')
                    if frozen.is_set():
                        raise MediaStall('IPTV picture stayed still for 20 seconds')
                    try:
                        chunk = chunks.get(timeout=0.25)
                    except queue.Empty:
                        if time.monotonic() >= deadline:
                            if self.first_data and weaver.video_pids:
                                raise MediaStall('TV encoder stopped delivering packets for 15 seconds')
                            raise RuntimeError('FFmpeg produced no data for 15 seconds')
                        continue
                    if not self.first_data and chunk:
                        self.first_data = True
                        self.srv.log(f'{getattr(self.chan, "name", self.chan)}: programme data '
                                     f'{time.time() - self.start:.1f} s after the tune')
                    if not chunk:
                        if proc.wait(timeout=2):
                            diagnostics.join()
                            detail = b''.join(errors)[-1600:].decode('utf-8', 'replace').strip()
                            raise RuntimeError(redact(detail or f'FFmpeg exited with code {proc.returncode}'))
                        break
                    size = len(chunk) // P * P
                    if target is not None:
                        size = min(size, target - self.sent)
                    self.send(b''.join(weaver.packet(chunk[i:i + P]) if chunk[i] == 0x47 else weaver.packet()
                                       for i in range(0, size, P)))
                    self.update_si(weaver)
                    if weaver.video_pids and (weaver.slot - weaver.last_video_slot) * P > 5 * RATE:
                        raise MediaStall('TV stream advanced five seconds without a video PES start')
                    if weaver.audio_frames and (weaver.slot - weaver.last_audio_slot) * P > 5 * RATE:
                        raise MediaStall('TV stream advanced five seconds without a complete audio frame')
                    deadline = time.monotonic() + 15
            finally:
                finished.set()
                if proc.poll() is None:
                    proc.kill()
                reader.join()
                diagnostics.join()

    def music(self):
        """The EPG Background Audio service: the line-up's period MP2, looped, on its PID - a
        continuous broadcast, so it is joined where the wall clock says it has got to."""
        length = self.srv.music_length
        at = self.schedule_time() % length
        self.srv.log(f"EPG background audio: {Path(self.srv.music).name} @{at:.1f}s of {length:.1f}s")
        w = self.weaver((MUSIC_PID,))
        cmd = [self.srv.settings['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-nostdin',
               '-ss', f'{at:.3f}', '-stream_loop', '-1', '-i', self.srv.music, '-map', '0:a:0',
               '-af', normalised_audio(GUIDE_LUFS),
               '-c:a', 'mp2', '-ar', '48000', '-ac', '2', '-b:a', f'{AUDIO_KBPS}k',
               '-streamid', f'0:{MUSIC_PID}', '-mpegts_pmt_start_pid', str(MUSIC_PMT),
               '-mpegts_service_id', str(MUSIC_SID), *MP2_PES, '-muxrate', str(RATE * 8), '-f', 'mpegts', 'pipe:1']
        try:
            self.transcode(cmd, w)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            if isinstance(e, ClientDisconnected):
                raise
            self.srv.log(f'EPG background audio interrupted: {e}')
        self.stuff(w)

    def radio(self):
        station = self.chan
        self.srv.log(f'{station.name}: opening live radio')
        w = self.weaver((station.audio_pid,))
        cmd = [self.srv.settings['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-nostdin',
               '-rw_timeout', '6000000', '-probesize', '32768', '-analyzeduration', '1000000',
               '-protocol_whitelist', 'http,https,tcp,tls,crypto',
               '-i', station.url, '-map', '0:a:0', '-af', normalised_audio(TV_LUFS),
               '-c:a', 'mp2', '-ar', '48000', '-ac', '2', '-b:a', f'{AUDIO_KBPS}k',
               '-streamid', f'0:{station.audio_pid}', '-mpegts_pmt_start_pid', str(station.pmt_pid),
               '-mpegts_service_id', str(station.sid), *MP2_PES, '-muxrate', str(RATE * 8),
               '-f', 'mpegts', 'pipe:1']
        while not self.stopped.is_set():
            try:
                self.transcode(cmd, w)
            except ClientDisconnected:
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            self.srv.log(f'{station.name}: radio stream ended, reconnecting')
            self.stuff(w, self.sent + RATE // P * P)
            if self.stopped.wait(1):
                return

    def live(self):
        """An IPTV channel: the stream converted like a scheduled channel's programmes, for
        as long as the box stays tuned; a dropped stream is reopened."""
        c = self.chan
        self.srv.log(f'{c.name}: opening live TV')
        self.item = dict(kind='live', title='Live TV', source=c.url)
        w = self.weaver((c.video_pid, c.audio_pid), tv_audio_pid=c.audio_pid)
        retry = 0
        while not self.stopped.is_set():
            start = self.sent
            try:
                cmd = self.live_cmd(retry)
                self.start_subtitles(c.url, 0, None, w)
                try:
                    self.transcode(cmd, w)
                finally:
                    self.end_subtitles()
            except (ClientDisconnected, MediaStall):
                raise
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            # A fresh encoder starts a new PCR/PTS timeline. Let the relay
            # reacquire it with a clean ring after an established feed ends.
            if self.sent - start >= 5 * RATE:
                raise MediaStall('established IPTV encoder ended')
            retry += 1
            self.srv.log(f'{c.name}: live stream ended, reconnecting')
            self.stuff(w, self.sent + RATE // P * P)
            if self.stopped.wait(1):
                return

    def live_cmd(self, retry):
        c = self.chan
        settings = self.srv.settings
        quality = settings.get('stream_quality', 'Best available')
        video_filter = live_video_filter(self.letterbox, auto_crop=settings.get('auto_pillarbox', True), monitor=True)
        return [self.srv.settings['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-nostdin',
                *live_input(c.url, retry, self.srv.log, quality),
                '-vf', video_filter, '-af', normalised_audio(TV_LUFS, live=True),
                *pal_encoder(quality),
                '-c:a', 'mp2', '-ar', '48000', '-ac', '2', '-b:a', f'{AUDIO_KBPS}k',
                '-streamid', f'0:{c.video_pid}', '-streamid', f'1:{c.audio_pid}',
                '-mpegts_pmt_start_pid', str(c.pmt_pid), '-mpegts_service_id', str(c.sid),
                *MP2_PES, '-muxrate', str(RATE * 8), '-pcr_period', '20', '-muxdelay', '0.7', '-f', 'mpegts', 'pipe:1']

    def channel(self):
        c = self.chan
        w = self.weaver((c.video_pid, c.audio_pid), tv_audio_pid=c.audio_pid)
        failed, failures = None, 0
        while True:
            on_air = self.schedule_time()
            it, offset, day = c.at(on_air)
            remaining = min(it['length'] - offset, (day + 1) * 86400 + c.start - on_air)
            target = self.sent + max(1, int(remaining * RATE / P + 0.999999)) * P
            if remaining < 0.5:                 # too short to be worth a run: skip ahead in stuffing
                self.stuff(w, target)
                continue
            self.item = dict(it, offset=offset)
            self.srv.log(f"{c.name}: {it['kind']} '{it['title']}' {Path(it['source']).name} "
                         f"@{it['inpoint'] + offset:.1f}s for {remaining:.1f}s")
            self.srv.prepare_next(c, on_air + remaining)
            try:
                cmd = self.srv.ffmpeg_cmd(c, it['source'], it['inpoint'] + offset, remaining, letterbox=self.letterbox)
                self.start_subtitles(it['source'], it['inpoint'] + offset, remaining, w)
                try:
                    self.transcode(cmd, w, target)
                finally:
                    self.end_subtitles()
                failed, failures = None, 0
            except (ClientDisconnected, MediaStall):
                raise
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as e:
                self.srv.log(f"{c.name}: {it['title']} unavailable: {e}")
                key = (it['source'], it['inpoint'], it.get('start'))
                failures = failures + 1 if key == failed else 1
                failed = key
                if failures < 3 and self.sent < target:
                    # A conversion that fails part way (a network hiccup, a damaged stretch of a
                    # recording) resumes from where the schedule has got to after a short gap,
                    # instead of leaving the rest of the programme's slot black.
                    self.stuff(w, min(target, self.sent + 2 * RATE // P * P))
                    continue
            # hold the schedule: pad (or the next run starts early) to the item's exact end
            self.stuff(w, target)


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def handle_error(self, request, client_address):
        """Request errors go to the log (a windowed app has no stderr)."""
        import traceback
        if isinstance(sys.exc_info()[1], ConnectionError):
            return  # normal disconnect, including sockets closed during a line-up reload
        self.log(f'request from {client_address[0]} failed:\n' + traceback.format_exc())

    def __init__(self, port, lineup, settings, log=None):
        self.settings = settings
        self.log_sink = log            # the GUI's log, when running inside the app
        self.lineup_path = lineup
        self.history = deque(maxlen=40)
        self.session_lock = threading.Lock()
        self.frozen_channels = set()
        self.sessions = set()
        self.requests = set()
        self.closing = False
        cfg = read_lineup(lineup)
        self.chans, self.media = load_lineup(lineup, settings, self.log, cfg=cfg)
        self.by_video = {c.video_pid: c for c in self.chans}
        self.stations = load_radio(cfg, self.log)
        self.by_audio = {station.audio_pid: station for station in self.stations}
        music = cfg.get('epg_music')
        self.music = None
        if music:
            m = Path(settings.get('data_root') or '.') / music
            try:
                info = self.media.probe(str(m))
                if not info.get('audio'):
                    raise ValueError('no audio stream')
                self.music_length = info['duration']
                self.music = str(m)
                self.log(f'EPG background audio service on: {m.name}')
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as e:
                self.log(f'EPG audio unavailable; using silent guide transport: {m}: {e}')
        from pace_huffman import FirmwareHuffman
        self.codec = FirmwareHuffman.from_file(settings['huffman_ram'])
        self._si = {}
        self._si_lock = threading.Lock()
        self._si_build_lock = threading.Lock()      # one carousel build at a time
        self._si_building, self._si_stale = set(), set()
        self._radio_titles, self._radio_version = {}, 0
        super().__init__(('0.0.0.0', port), Handler)
        self.radio_metadata = RadioMetadata(self.stations)
        self.teletext_pages = InformationPages(settings, self.log)
        self._ttx_listings = ['Gathering channel listings...']
        self._geometry_pending = set()
        self._geometry_queue = queue.Queue(maxsize=128)
        threading.Thread(target=self._prepare_geometry, name='Pillarbox analysis', daemon=True).start()
        # Both transponders' carousels, built before the box first tunes and kept fresh, so no
        # tune waits for listings to be built.
        threading.Thread(target=self._keep_carousels, name='SI refresh', daemon=True).start()

    def _keep_carousels(self):
        while not self.closing:
            for on in (HOME_TSID, CHAN_TSID):
                try:
                    self.carousel(time.time(), on)
                except Exception as e:          # a broken line-up must not kill the refresher
                    self.log(f'listings build failed: {e}')
            try:
                self._ttx_listings = [f"{c['number']} {c['name']}: {c['now']}. Next {c['next_at']} {c['next']}"
                                      for c in self.now()['channels']]
                # Warm the current scheduled titles before the box tunes them.
                # Cached probes and geometry work stay on background workers.
                if self.settings.get('auto_pillarbox', True):
                    for channel in self.chans:
                        if isinstance(channel, LiveChannel):
                            continue
                        item, _, _ = channel.at(time.time())
                        source = item['source']
                        info = self.media.probe(source)
                        if info.get('video'):
                            self.source_crop(source, info)
            except Exception:
                pass
            time.sleep(20)

    def _prepare_geometry(self):
        from pace_geometry import detect_pillarbox
        while not self.closing:
            try:
                source, info = self._geometry_queue.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                crop = detect_pillarbox(self.media.ffmpeg, info.get('input') or source, info['video'], info['duration'])
                key = info.get('geometry_key') or self.media.key(source)
                with self.media.cache_lock:
                    hit = self.media.cache.setdefault(key, {})
                    hit['pillarbox_checked'] = True
                    hit['pillarbox_crop'] = crop
                    self.media._dirty.add(key)
                    self.media.save()
                if crop:
                    self.log('Detected stable 4:3 pillarboxing; next programme start/retune will fill the 4:3 picture')
            except Exception as exc:
                self.log(f'Pillarbox analysis unavailable ({type(exc).__name__})')
            finally:
                self._geometry_pending.discard(info.get('geometry_key') or self.media.key(source))

    def source_crop(self, source, info):
        if not self.settings.get('auto_pillarbox', True):
            return None
        key = info.get('geometry_key') or self.media.key(source)
        hit = self.media.cache.get(key, {})
        if not hit.get('pillarbox_checked') and key not in self._geometry_pending:
            self._geometry_pending.add(key)
            try:
                self._geometry_queue.put_nowait((source, info))
            except queue.Full:
                self._geometry_pending.discard(key)
        return hit.get('pillarbox_crop')

    def server_close(self):
        if hasattr(self, 'teletext_pages'):
            self.teletext_pages.close()
        if hasattr(self, 'radio_metadata'):
            self.radio_metadata.stop.set()
        with self.session_lock:
            self.closing = True
            for session in self.sessions:
                session.stopped.set()
            for request in self.requests:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address

    def process_request(self, request, client_address):
        with self.session_lock:
            self.requests.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.session_lock:
                self.requests.discard(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.session_lock:
                self.requests.discard(request)

    def tune(self, video, freq, audio=0x1fff):
        channel = self.by_video.get(video & 0x1fff)
        if channel is None:
            channel = self.by_audio.get(audio & 0x1fff)
        on = transport_of(freq) if freq else CHAN_TSID if channel else HOME_TSID
        if on == HOME_TSID:
            return ('music' if self.music else None), on
        return channel, on

    def log(self, msg):
        line = time.strftime('%H:%M:%S ') + redact(msg)
        if self.log_sink:
            self.log_sink(line)
        else:
            print(line, flush=True)
        self.history.append(line)

    def carousel(self, when, on=HOME_TSID):
        override = os.environ.get('PACE_SI_FILE')       # diagnostics: send a fixed carousel
        if override:
            return Path(override).read_bytes()
        # Building a carousel takes up to a couple of seconds (a week of listings). A session
        # never waits for it once one exists: it gets the newest finished carousel at once and a
        # stale one is rebuilt in the background. Waiting in the session was 16-21 s on the home
        # transponder (the Guide's slow start) and a stall each minute in a playing channel,
        # longer than the core's 0.67 s of buffered stream.
        with self._si_lock:
            titles = self.radio_metadata.snapshot()
            if titles != self._radio_titles:
                self._radio_titles = titles
                self._radio_version += 1
                self._si_stale.update(self._si)
            stamp, si = self._si.get(on, (0, None))
            slot_changed = self.stations and int(when) // 1800 != int(stamp) // 1800
            stale = (si is None or on in self._si_stale or slot_changed or abs(when - stamp) > 60
                     or int(when) // 86400 != int(stamp) // 86400)
            if not stale:
                return si
            if si is not None and int(when) // 86400 == int(stamp) // 86400:
                if on not in self._si_building:
                    self._si_building.add(on)
                    threading.Thread(target=self._build_carousel, args=(when, on), name='SI build',
                                     daemon=True).start()
                return si
        return self._build_carousel(when, on)        # none yet, or a new day: build it now

    def _build_carousel(self, when, on):
        with self._si_build_lock:
            try:
                with self._si_lock:
                    titles, version = self._radio_titles, self._radio_version
                tables, today = lineup_tables(when, self.codec, self.chans, int(self.settings['days']),
                                              music=True, on=on, stations=self.stations, radio_tracks=titles,
                                              radio_version=version)
                si = carousel(tables, today)
                with self._si_lock:
                    self._si[on] = (when, si)
                    if version == self._radio_version:
                        self._si_stale.discard(on)
                return si
            finally:
                with self._si_lock:
                    self._si_building.discard(on)

    def prepare_next(self, c, when):
        """Resolve the item due at `when` in the background (YouTube stream links take a few
        seconds to look up), so its run starts without a gap."""
        if isinstance(c, LiveChannel):
            return
        try:
            source = c.at(when + 0.5)[0]['source']
        except Exception:
            return
        if source.startswith('yt:'):
            threading.Thread(target=lambda: self._quiet_probe(source), name='YouTube lookup', daemon=True).start()

    def _quiet_probe(self, source):
        try:
            self.media.probe(source)
        except Exception as exc:
            self.log(f'{source}: lookup failed ({exc})')

    def ffmpeg_cmd(self, c, source, start, length, *, letterbox=False):
        info = self.media.probe(source)
        if not info.get('video'):
            raise ValueError('source contains no video stream')
        # The streams were probed when the line-up loaded: a short probe here saves ~0.5 s of
        # every programme start over HTTP (Plex), which is time the box waits on black.
        # YouTube serves picture and sound as separate streams over HTTPS: both are opened at
        # the same point, with reconnects for a dropped connection part way through.
        web = ['-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '5'] if source.startswith('yt:') else []
        cmd = [self.settings['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-nostdin',
               '-probesize', '262144', '-analyzeduration', '500000', *web,
               '-ss', f'{start:.3f}', '-t', f'{length:.3f}', '-i', info.get('input', source)]
        amap = '0:a:0'
        audio_filter = STEREO_48K
        if info.get('audio_input'):
            cmd += [*web, '-ss', f'{start:.3f}', '-t', f'{length:.3f}', '-i', info['audio_input']]
            amap = '1:a:0'
            audio_filter = normalised_audio(TV_LUFS)
        elif info.get('audio'):
            if info.get('audio_index') is not None:
                amap = f"0:{info['audio_index']}"
            audio_filter = normalised_audio(TV_LUFS)
        else:
            cmd += ['-f', 'lavfi', '-t', f'{length:.3f}', '-i', 'anullsrc=r=48000:cl=stereo']
            amap = '1:a:0'
        cmd += ['-map', '0:v:0', '-map', amap,
                '-vf', pal_video_filter(letterbox, self.source_crop(source, info)),
                '-af', audio_filter,
                *pal_encoder(self.settings.get('stream_quality', 'Best available')),
                '-c:a', 'mp2', '-b:a', f'{AUDIO_KBPS}k',
                '-streamid', f'0:{c.video_pid}', '-streamid', f'1:{c.audio_pid}',
                '-mpegts_pmt_start_pid', str(c.pmt_pid), '-mpegts_service_id', str(c.sid),
                *MP2_PES, '-muxrate', str(RATE * 8), '-pcr_period', '20', '-muxdelay', '0.7', '-f', 'mpegts', 'pipe:1']
        return cmd

    def now(self):
        t = time.time()
        out = []
        for c in self.chans:
            it, off, _ = c.at(t)
            day = datetime.fromtimestamp(t, timezone.utc).date()
            events = c.events_utc(day)
            sod = t % 86400
            cur = next(((s, l, ti) for s, l, ti, _ in events if s <= sod < s + l), None)
            nxt = next(((s, l, ti) for s, l, ti, _ in events if s > sod), None)
            if nxt is None:
                nxt = next(iter(c.events_utc(day + timedelta(days=1))), None)
            out.append(dict(number=c.number, name=c.name, style=c.style,
                            now=cur[2] if cur else '', next=nxt[2] if nxt else '',
                            next_at=f'{nxt[0]//3600:02d}:{nxt[0]//60%60:02d}' if nxt else '',
                            on_air=it['kind'], source=Path(it['source']).name, offset=round(off, 1)))
        with self.session_lock:
            sessions = [dict(channel=('(EPG background audio)' if s.chan == 'music' else s.chan.name if s.chan else '(guide data)'), seconds=round(s.sent / RATE),
                             item=s.item and dict(kind=s.item['kind'], title=s.item['title'],
                                                  source=Path(s.item['source']).name))
                        for s in self.sessions]
        tracks = self.radio_metadata.snapshot()
        radio = [dict(number=s.number, name=s.name, now=tracks.get(s.number, ('', ''))[0]) for s in self.stations]
        return dict(utc=datetime.now(timezone.utc).strftime('%H:%M:%S'), channels=out, radio=radio, streaming=sessions,
                    log=list(self.history.copy())[-15:])


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ('/service', '/tune'):
            q = parse_qs(url.query)
            try:
                video = int(q.get('video', ['0x1fff'])[0], 0)
                audio = int(q.get('audio', ['0x1fff'])[0], 0)
                freq = int(q['freq'][0], 16) if q.get('freq') else None
                letterbox = q.get('letterbox') == ['1']
                if not (0 <= video <= 0xffff and 0 <= audio <= 0xffff and
                        (freq is None or 0 <= freq <= 0xffffffff)):
                    raise ValueError
            except ValueError:
                self.send_error(400, 'Invalid tuning')
                return
            channel, on = self.server.tune(video, freq, audio)
            ident = 'music' if channel == 'music' else str(channel.i) if channel else 'guide'
            if url.path == '/service':
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.end_headers()
                self.wfile.write(f'{ident}@{on}'.encode())
                return
            self.send_response(200)
            self.send_header('Content-Type', 'video/mp2t')
            self.send_header('X-Pace-Service', f'{ident}@{on}')
            self.end_headers()
            self.server.log(f'tune from {self.client_address[0]}: video {video:04x} audio {audio:04x}'
                            + (f' at {freq >> 8:x}.{freq & 0xff:02x} MHz' if freq else '')
                            + (' (4:3 letterbox)' if letterbox else ''))
            self.server.last_box = (time.time(), self.client_address[0])
            Session(self.server, channel, on, self.connection, letterbox=letterbox).run()
        elif url.path == '/now.json':
            body = json.dumps(self.server.now(), indent=1).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body)
        elif url.path == '/':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(STATUS_PAGE.encode())
        else:
            self.send_error(404)


STATUS_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Pace playout</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font:15px system-ui,sans-serif;margin:16px;background:#101418;color:#e8e8e8}
table{border-collapse:collapse;width:100%}td,th{padding:6px 8px;border-bottom:1px solid #2a3038;text-align:left}
th{color:#9ab}h1{font-size:20px}.live{color:#6f6}pre{background:#0a0d10;padding:8px;overflow:auto;font-size:12px}</style>
</head><body><h1>Pace 2500N playout <span id=utc></span></h1>
<table><thead><tr><th>No.</th><th>Channel</th><th>Now</th><th>Next</th><th>On air</th></tr></thead><tbody id=ch></tbody></table>
<h2>Streaming to the box</h2><div id=st></div><h2>Log</h2><pre id=log></pre>
<script>
async function tick(){const r=await fetch('/now.json');const d=await r.json();
document.getElementById('utc').textContent=d.utc+' UTC';
const ch=document.getElementById('ch');ch.replaceChildren();
for(const c of d.channels){
  const row=ch.insertRow();
  for(const value of [c.number,`${c.name} (${c.style})`,c.now,`${c.next_at} ${c.next}`,`${c.on_air}: ${c.source} @${c.offset}s`])
    row.insertCell().textContent=value;
}
const st=document.getElementById('st');st.replaceChildren();
for(const s of d.streaming){
  const p=document.createElement('p');p.className='live';
  p.textContent=`● ${s.channel} for ${s.seconds}s ${s.item?'- '+s.item.kind+' '+s.item.title+' ('+s.item.source+')':''}`;
  st.append(p);
}
if(!d.streaming.length)st.textContent='The box has not tuned a channel.';
document.getElementById('log').textContent=d.log.join('\\n');}
tick();setInterval(tick,2000);
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('lineup')
    ap.add_argument('--port', type=int)
    a = ap.parse_args()
    settings = load_settings()
    srv = Server(a.port or int(settings['port']), a.lineup, settings)
    srv.log(f"playout up on port {srv.server_address[1]}: {len(srv.chans)} channel(s) from {a.lineup}")
    srv.serve_forever()


if __name__ == '__main__':
    main()

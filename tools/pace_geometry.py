"""Conservative offline detection of 4:3 pillarboxing in a 16:9 source.

Three separated samples must agree; top/bottom cropping, near-black scenes and
arbitrary scene-dependent zooms are rejected. Analysis never runs on the A/V path.
"""
import re
import statistics
import subprocess


def live_pillarbox_mask():
    """FFmpeg filter producing transparent/opaque frames for the live PAL overlay."""
    # At 36 lines a 4:3 picture occupies 48 square pixels. Keep the thumbnail
    # proportional for wide sources, and mark other DARs ineligible by width.
    thumbnail = "scale=w='if(between(dar,1.70,1.90),round(36*dar/2)*2,32)':h=36:flags=area:out_range=full"
    left, right = '(W/2-24)', '(W/2+24)'

    def mean(x0, y0, x1, y1):
        # Summed-area luminance over (x0,x1] by (y0,y1].
        return (f'((psum({x1},{y1})-psum({x0},{y1})-psum({x1},{y0})+psum({x0},{y0}))'
                f'/((({x1})-({x0}))*(({y1})-({y0}))))')

    # Require two dark bars, with visible picture immediately inside both
    # edges and at the top and bottom. This rejects fades and windowboxing.
    checks = [
        'gte(W,60)',
        f'lte({mean("0", "0", left+"-2", "H-1")},7)',
        f'lte({mean(right+"+1", "0", "W-1", "H-1")},7)',
        f'gt({mean(left, "1", left+"+3", "H-2")},18)',
        f'gt({mean(right+"-4", "1", right+"-1", "H-2")},18)',
        f'gt({mean(left, "0", right+"-1", "2")},18)',
        f'gt({mean(left, "H-4", right+"-1", "H-1")},18)',
    ]
    match = '*'.join(checks)
    # Evaluate the area tests once per sample. In the 1x1 decision filter
    # register 0 counts matches and register 1 counts misses. Register 2
    # latches the view after 20 hits (4 s) or 3 misses (0.6 s) at 5 Hz.
    decision = ('st(0,if(p(0,0),min(20,ld(0)+1),0));'
                'st(1,if(p(0,0),0,min(3,ld(1)+1)));'
                'st(2,if(gte(ld(0),20),255,if(gte(ld(1),3),0,ld(2))))')
    return (f"select='not(mod(n,5))',{thumbnail},format=gray,"
            f"geq=lum='if(X+Y,0,{match})',crop=1:1:0:0,"
            f"geq=lum='{decision}',scale=720:576:flags=neighbor,format=gray")


def crop_from_samples(samples, width, height, sar=1.):
    if len(samples) < 3 or not 1.70 <= width * sar / height <= 1.90:
        return None
    widths, offsets = [], []
    for observations in samples:
        if len(observations) < 4:
            return None
        cw, ch, x, y = map(lambda i: statistics.median(row[i] for row in observations[-4:]), range(4))
        # Samples are320px wide. Preserve full height, symmetrical sidebars,
        # and only accept a central image already very close to4:3.
        scaled_h = round(height * 320 / width / 2) * 2
        aspect = cw * sar / scaled_h
        if (ch < scaled_h - 4 or y > 2 or x < 24 or abs((320 - cw) / 2 - x) > 3
                or not 1.29 <= aspect <= 1.38):
            return None
        widths.append(cw);offsets.append(x)
    if max(widths) - min(widths) > 4 or max(offsets) - min(offsets) > 3:
        return None
    crop_w = round(statistics.median(widths) * width / 320 / 2) * 2
    crop_x = round((width - crop_w) / 4) * 2
    return (crop_w, height, crop_x, 0)


def detect_pillarbox(ffmpeg, url, video, duration):
    width, height = int(video['width']), int(video['height'])
    sar_text = video.get('sample_aspect_ratio') or '1:1'
    try:
        n, d = map(float, sar_text.split(':'));sar = n / d
    except (ValueError, ZeroDivisionError):
        sar = 1.
    if not 1.70 <= width * sar / height <= 1.90 or duration < 20:
        return None
    samples = []
    for at in (min(60., duration * .15), duration * .45, duration * .75):
        cmd = [ffmpeg, '-hide_banner', '-nostdin', '-rw_timeout', '10000000', '-ss', str(at),
               '-i', url, '-t', '4', '-an', '-sn', '-vf',
               'fps=2,scale=320:-2,cropdetect=limit=16:round=2:reset=0', '-f', 'null', '-']
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                timeout=25, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            return None
        samples.append([tuple(map(int, row)) for row in re.findall(rb'crop=(\d+):(\d+):(\d+):(\d+)', result.stderr)])
    return crop_from_samples(samples, width, height, sar)

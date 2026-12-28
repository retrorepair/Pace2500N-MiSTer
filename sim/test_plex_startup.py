"""Plex line-up start: batched lookups, retry, remembered lengths, deleted items still skipped."""
import json, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))
import pace_channels as pc

mode, hits, lock = {'v': 'flaky'}, [], threading.Lock()


class Plex(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        keys = self.path.split('/library/metadata/')[1].split('?')[0].split(',')
        with lock:
            seen = hits.count(self.path)
            hits.append(self.path)
        if mode['v'] == 'down' or (mode['v'] == 'flaky' and not seen):
            self.connection.close()          # a dropped connection
            return
        rows = [dict(ratingKey=k, type='episode', summary='s', Genre=[{'tag': 'Comedy'}],
                     Media=[dict(Part=[dict(key=f'/library/parts/{k}/f.mkv', duration=1500000,
                                            exists=k != '7', accessible=k != '7')])])
                for k in keys if k != '5']
        body = json.dumps({'MediaContainer': {'Metadata': rows}}).encode()
        self.send_response(200 if rows else 404)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


srv = ThreadingHTTPServer(('127.0.0.1', 0), Plex)
srv.handle_error = lambda *a: None
threading.Thread(target=srv.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as d:
    s = dict(ffmpeg='ffmpeg', library_cache=str(Path(d) / 'c.json'), plex_token='t',
             plex_url=f'http://127.0.0.1:{srv.server_address[1]}')
    cfg = {'channels': [{'name': 'X', 'number': 101, 'programmes':
                         [{'title': str(i), 'source': f'plex:{i}'} for i in range(1, 101)]}]}

    def load():
        hits.clear()
        log = []
        chans, _ = pc.load_lineup('x', s, log.append, cfg=cfg)
        return [p['source'] for p in chans[0].programmes], [p['duration'] for p in chans[0].programmes], log

    good = [f'plex:{i}' for i in range(1, 101) if i not in (5, 7)]
    got, lengths, log = load()
    assert got == good and set(lengths) == {1500.0}, log
    assert len(hits) <= 10, len(hits)
    assert sum('skipping' in m for m in log) == 2, log
    mode['v'] = 'down'
    got, lengths, log = load()
    assert got == good and set(lengths) == {1500.0}, log      # remembered
print('ok')

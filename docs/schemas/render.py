#!/usr/bin/env python3
"""Draw the README's and the guides' schemas: schemas.html -> *.png, light and dark.

    python3 docs/schemas/render.py        # needs Docker, for the browser that draws

The words are in schemas.html. The figures are not: the split between sources, the score and
the rest of a track come from the code O2M runs, so a rule changed there is redrawn here.
PNG because GitHub gives an SVG image neither our typeface nor a dark version of it.
"""
import datetime
import functools
import http.server
import json
import pathlib
import subprocess
import sys
import threading

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / 'o2m'))
from o2m_core.popularity import compute_popularity  # noqa: E402
from o2m_core.selection import Pool, Tunables, cooldown_factor  # noqa: E402

IMAGE = 'mcr.microsoft.com/playwright:v1.49.0-noble'
DAYS, DL = 90, 5


def promote_at(dl):
    """engine/filing.py, threshold_playing_count_new."""
    return next(n for n in range(1, 20) if n >= (17 - dl) / 4.0)


def life():
    """One track over 90 days, every half day: its score, its chance, its state."""
    events = {2: 'end', 7: 'end', 13: 'end', 20: 'end', 26: 'file', 34: 'end', 45: 'like',
              52: 'end', 64: 'end', 79: 'end'}
    zero = datetime.datetime(2026, 1, 1)
    ends, liked, lists, state, last, first, rows = 0, 0, 0, 'new', None, None, []
    for h in range(DAYS * 2 + 1):
        now = zero + datetime.timedelta(hours=12 * h)
        what = None if h % 2 else events.get(h // 2)
        if what == 'end':
            ends, last, first = ends + 1, now, first or now
            if state == 'new' and ends >= promote_at(DL):
                state = 'incoming'
        elif what == 'file':
            state, lists = 'library', 1
        elif what == 'like':
            state, liked = 'favorites', 1
        score = compute_popularity(.98, ends, ends, 0, last, liked, state, first_played_at=first,
                                   playlist_count=lists, now=now)
        pool = Pool(['t'], last_read={'t': last} if last else {}, read_count={'t': ends})
        rest = cooldown_factor('t', pool, now, now.timestamp(), {}, Tunables())
        rows.append({'d': h / 2, 'score': score, 'odds': score ** ((10 - DL) / 5) * rest,
                     'state': state, 'what': what})
    return rows


def split(dl):
    """engine/fill.py, tracklistfill_auto: what each source weighs."""
    w = {'favorites': 10 - .8 * dl, 'habits': 8 - .3 * dl, 'playlists': 8 - .3 * dl,
         'albums': 4 + .1 * dl, 'incoming': .3 * dl, 'new': 1.0 * dl}
    return {k: v / sum(w.values()) for k, v in w.items()}


SHOOT = """
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch(), port = process.argv[2];
  for (const scheme of ['light', 'dark']) {
    const p = await b.newPage({ viewport: { width: 1100, height: 900 }, colorScheme: scheme, deviceScaleFactor: 2 });
    p.on('pageerror', e => { console.error(e); process.exit(1); });
    await p.goto(`http://localhost:${port}/schemas.html`);
    await p.evaluate(() => document.fonts.ready);
    for (const el of await p.locator('[data-name]').all()) {
      const name = await el.getAttribute('data-name');
      await el.screenshot({ path: `/out/${name}-${scheme}.png` });
    }
  }
  await b.close();
})();
"""


class Page(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/data.js':
            return super().do_GET()
        body = ('const DATA = ' + json.dumps({'life': life(), 'split': {d: split(d) for d in (0, 5, 10)}})).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/javascript')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Page, directory=str(HERE)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    user = subprocess.check_output(['sh', '-c', 'echo $(id -u):$(id -g)'], text=True).strip()
    # The image has the browsers but not the module that drives them.
    subprocess.run(['docker', 'run', '--rm', '-i', '--network', 'host', '-u', user, '-e', 'HOME=/tmp',
                    '-v', f'{HERE}:/out', '-w', '/tmp', IMAGE, 'sh', '-c',
                    'npm i --silent --no-audit --no-fund playwright@1.49.0 >/dev/null && cat > s.js && node s.js "$0"',
                    str(server.server_port)], input=SHOOT, text=True, check=True)
    for f in sorted(HERE.glob('*.png')):
        print(f.name, f'{f.stat().st_size // 1024} KB')


if __name__ == '__main__':
    main()

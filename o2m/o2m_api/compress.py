"""Text leaves compressed: the page alone weighs 1.4 MB, sent as it was until now.

A file of `static/` is compressed once and kept; an answer of the API each time,
quickly. Audio, pictures and partial answers are left alone.
"""

import gzip

from flask import request

MIN_BYTES = 1024
TYPES = ('text/', 'application/json', 'application/javascript', 'image/svg+xml',
         'application/manifest+json')


def register(api, ctx):
    kept = {}       # path -> (etag, bytes): a few dozen files, the last version of each

    @api.after_request
    def compress(resp):
        file = bool(resp.direct_passthrough)
        etag, weak = resp.get_etag() if file else (None, None)
        if (resp.status_code != 200 or request.method == 'HEAD'
                or 'Content-Encoding' in resp.headers
                or not (resp.mimetype or '').startswith(TYPES)
                or (file and not etag)):
            return resp             # a passthrough with no etag is a stream, not a file
        if resp.content_length is not None and resp.content_length < MIN_BYTES:
            return resp
        resp.vary.add('Accept-Encoding')
        if not request.accept_encodings['gzip']:
            return resp
        had = kept.get(request.path) if file else None
        if had and had[0] == etag:
            resp.response.close()
            body = had[1]
        else:
            resp.direct_passthrough = False
            body = gzip.compress(resp.get_data(), 6 if file else 4, mtime=0)
            if file:
                kept[request.path] = (etag, body)
        resp.direct_passthrough = False
        resp.set_data(body)
        resp.headers['Content-Encoding'] = 'gzip'
        if file:
            resp.set_etag(etag, weak=True)      # same content, not the same bytes
        return resp

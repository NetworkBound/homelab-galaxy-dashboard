#!/usr/bin/env python3
"""Static-file caching and text compression for the dashboards.

Why: a screen is often watched remotely, through a CDN or a tunnel over a home uplink. Flask's defaults
(`Cache-Control: no-cache` + ETag on every static file, no compression) mean a browser revalidates
every one of ~150 files on each reload, the edge can keep nothing, and ~2 MB of JS goes out raw.

The rule this module enforces (and the only way a response may be cached for longer than "ask again"):

    /static/<path>?h=<H>   ->  Cache-Control: public, max-age=31536000, immutable
                               ONLY when <H> is the content hash of the exact bytes in THIS response
    anything else          ->  Cache-Control: no-cache   (stored, but revalidated every time; 304 on match)

So a URL that is cached for a year can never hold other bytes than the ones its hash names: a stale or
wrong ?h= (an old page that is still open, a deploy or a rollback racing a request) is answered with the
current file and `no-cache`, exactly what the server did before. The hash is taken from the bytes that
are sent, not from a table, so there is no window in which the header and the body can disagree.

Where the hashes come from: every HTML page is rewritten on its way out (after_request):
  * src/href="/static/x.js?v=69"  ->  "/static/x.js?v=69&h=<H>"   (the ?v= text is kept; ?v= alone no
    longer decides anything, so a forgotten bump is harmless)
  * one inline <script> defines window.nbAsset(url): '/static/assets/...' -> the same URL + h=<H>, from a
    table of static/assets/** built per request from a stat-keyed hash cache, and registers it as three.js'
    URL modifier, so every TextureLoader / ImageBitmapLoader / FileLoader call on the page is versioned
    without touching its call site. Raw fetch()/Image() call sites use (window.nbAsset || String)(url).
HTML itself stays `no-cache` (with an ETag, so an unchanged page is a 304). A reload therefore always
gets the current table: new bytes -> new URL -> fetched; unchanged bytes -> same URL -> no request at all.

Compression: text static files (js/css/json/html/svg/xml/...) are gzipped once per content and kept in
memory; JSON / HTML from the app's own routes are gzipped per response (level 5) when the client asks
for it. Streams (SSE) and images are never touched. `Vary: Accept-Encoding` is set on both variants.

Kill switches (config.py, read at install): STATIC_IMMUTABLE=false keeps every static response at
`no-cache` (hashed URLs still work), STATIC_GZIP=false turns compression off.

stdlib + Flask/Werkzeug only (both already required by app.py). Pure helpers are importable without Flask.
"""
import gzip
import hashlib
import json
import mimetypes
import os
import re
import stat
import threading
import time

IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"
HASH_LEN = 12                 # hex chars of sha256 in ?h=  (sha256sum <file> | cut -c1-12)
ETAG_LEN = 16
SETTLE_S = 3.0                # a file changed less than this long ago is hashed again next time (never memoised)
MAX_INLINE = 64 << 20         # larger files are left to Flask's own streaming view (always no-cache)
GZ_MIN = 1024                 # do not bother below this
GZ_CACHE_MAX = 48 << 20       # compressed static bodies kept in memory
MAP_PREFIXES = ("assets/",)   # what window.nbAsset knows about (relative to static/)
TEXT_EXT = frozenset((".js", ".mjs", ".css", ".json", ".html", ".htm", ".svg", ".xml", ".txt", ".m3u", ".map"))
DYN_GZ_TYPES = frozenset(("application/json", "text/html", "text/plain", "text/css", "text/javascript",
                          "application/javascript", "application/xml", "text/xml", "image/svg+xml"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path):
    """(bytes, os.stat_result) of a regular file read through ONE descriptor, or None (missing, not a
    regular file, larger than MAX_INLINE). The stat is of the descriptor the bytes came from."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_INLINE:
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read()
        return data, st
    except OSError:
        return None
    finally:
        os.close(fd)


def _key(st):
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


class Hashes:
    """path -> short content hash, memoised on (size, mtime, ctime, inode). ctime cannot be set by a
    writer (tar/rsync restore mtime, not ctime), and a file that changed in the last SETTLE_S seconds is
    never memoised, so a half-copied file or two writes inside one timestamp tick cannot pin a wrong hash.
    A wrong hash here could only ever cost a cache miss: the static view checks ?h= against the bytes it sends."""

    def __init__(self, clock=time.time):
        self._c = {}
        self._lock = threading.Lock()
        self._clock = clock

    def _settled(self, st):
        return self._clock() - st.st_ctime >= SETTLE_S

    def of(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        with self._lock:
            hit = self._c.get(path)
        if hit and hit[0] == _key(st):
            return hit[1]
        got = read_file(path)
        if got is None:
            return None
        data, st2 = got
        h = digest(data)[:HASH_LEN]
        self.learn(path, st2, h)
        return h

    def learn(self, path, st, short):
        """Record the hash of bytes that were just read through a descriptor with this stat."""
        with self._lock:
            if self._settled(st):
                self._c[path] = (_key(st), short)
            else:
                self._c.pop(path, None)


class GzCache:
    """full content digest -> gzip bytes. Bounded; the oldest entries go first."""

    def __init__(self, limit=GZ_CACHE_MAX):
        self._c = {}
        self._size = 0
        self._limit = limit
        self._lock = threading.Lock()

    def get(self, full, data):
        with self._lock:
            z = self._c.get(full)
            if z is not None:
                return z
            # under the lock on purpose: six parallel first requests for nexus.js compress it once
            z = gzip.compress(data, 9 if len(data) <= (2 << 20) else 6, mtime=0)
            self._c[full] = z
            self._size += len(z)
            while self._size > self._limit and len(self._c) > 1:
                k = next(iter(self._c))
                self._size -= len(self._c.pop(k))
            return z


def accepts_gzip(header):
    """True when an Accept-Encoding header allows gzip (q > 0); a missing header means identity only."""
    if not header:
        return False
    star = None
    for part in header.split(","):
        name, _, params = part.strip().partition(";")
        name = name.strip().lower()
        q = 1.0
        for p in params.split(";"):
            k, _, v = p.strip().partition("=")
            if k.strip().lower() == "q":
                try:
                    q = float(v)
                except ValueError:
                    q = 0.0
        if name in ("gzip", "x-gzip"):
            return q > 0
        if name == "*":
            star = q > 0
    return bool(star)


def cache_control(asked, short, immutable=True):
    """The whole policy: a year only when the URL names the bytes being sent."""
    return IMMUTABLE if (immutable and asked and short and asked == short) else REVALIDATE


def _inside(root, rel):
    """Absolute path of rel under root, or None when it would leave root."""
    if not rel or rel.startswith(("/", "\\")) or "\x00" in rel:
        return None
    p = os.path.normpath(os.path.join(root, rel))
    return p if p.startswith(root.rstrip(os.sep) + os.sep) else None


def asset_map(static_dir, hashes, prefixes=MAP_PREFIXES):
    """{'assets/galaxy2/manifest.json': '<hash>', ...} for every regular file under the prefixes."""
    out = {}
    for pre in prefixes:
        top = os.path.join(static_dir, pre)
        for base, dirs, names in os.walk(top):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for n in sorted(names):
                if n.startswith("."):
                    continue
                full = os.path.join(base, n)
                h = hashes.of(full)
                if h:
                    out[os.path.relpath(full, static_dir).replace(os.sep, "/")] = h
    return out


# window.nbAsset(url): '/static/<known file>[?q][#f]' -> the same URL with h=<hash>; anything else unchanged.
_HELPER_JS = (
    # n(): "/static/assets/universe/../galaxy_nb.png" (universe manifest) is the same file as "/static/assets/galaxy_nb.png";
    # both must become ONE url, or the browser downloads the texture twice (measured: +5.5 MB on the wall)
    "(function(){var H=%s;function n(p){if(p.indexOf('/.')<0)return p;var a=p.split('/'),o=[],i;"
    "for(i=0;i<a.length;i++){if(a[i]==='..'){if(o.length>1)o.pop();}else if(a[i]!=='.')o.push(a[i]);}return o.join('/');}"
    "function u(s){if(typeof s!=='string'||s.lastIndexOf('/static/',0)!==0)return s;"
    "var f=s.indexOf('#'),b=f<0?s:s.slice(0,f),q=b.indexOf('?'),p=n(q<0?b:b.slice(0,q)),"
    "h=p.lastIndexOf('/static/',0)===0?H[p.slice(8)]:null;"
    "if(!h||/[?&]h=/.test(b))return s;return p+(q<0?'?h=':b.slice(q)+'&h=')+h+(f<0?'':s.slice(f));}"
    "u.map=H;window.nbAsset=u;"
    "try{if(window.THREE&&THREE.DefaultLoadingManager&&THREE.DefaultLoadingManager.setURLModifier)"
    "THREE.DefaultLoadingManager.setURLModifier(u);}catch(e){}})();"
)
HELPER_MARK = "/*nb-asset-map*/"


def helper_script(amap):
    body = json.dumps(amap, separators=(",", ":"), sort_keys=True).replace("<", "\\u003c")
    return "<script>" + HELPER_MARK + _HELPER_JS % body + "</script>"


_REF = re.compile(r"""(\b(?:src|href)\s*=\s*)(["'])/static/([^"'?#\s<>{}$]+)(\?[^"'#\s<>]*)?(\#[^"'\s<>]*)?\2""")
_THREE_TAG = re.compile(r"""<script\b[^>]*\bsrc\s*=\s*["']/static/vendor/three(?:\.min)?\.js[^"']*["'][^>]*>\s*</script>""", re.I)
_HEAD_TAG = re.compile(r"<head\b[^>]*>", re.I)


def rewrite_html(html, static_dir, hashes, prefixes=MAP_PREFIXES):
    """Add &h=<hash> to every src/href="/static/<existing file>" and inject the nbAsset helper right
    after the three.js tag (so it can hook the loaders before any scene script runs), else after <head>.
    Idempotent; a page with no <head> and no three.js tag only gets its references versioned."""
    def ref(m):
        attr, quote, rel, query, frag = m.group(1), m.group(2), m.group(3), m.group(4) or "", m.group(5) or ""
        if re.search(r"[?&]h=", query):
            return m.group(0)
        path = _inside(static_dir, rel)
        h = hashes.of(path) if path else None
        if not h:
            return m.group(0)
        return "%s%s/static/%s%s%sh=%s%s%s" % (attr, quote, rel, query, "&" if query else "?", h, frag, quote)

    out = _REF.sub(ref, html)
    if HELPER_MARK in out:
        return out
    tag = helper_script(asset_map(static_dir, hashes, prefixes))
    m = _THREE_TAG.search(out) or _HEAD_TAG.search(out)
    if not m:
        return out
    return out[:m.end()] + tag + out[m.end():]


def _switches():
    """(immutable, gzip) from config.py; both on when config is not importable (pure-helper use)."""
    try:
        import config
        return bool(config.STATIC_IMMUTABLE), bool(config.STATIC_GZIP)
    except Exception:
        return True, True


# ------------------------------------------------------------------ Flask ----
def install(app, static_dir=None, warm=True):
    """Replace the app's static view and add the HTML / compression after_request hook.
    Anything this module cannot or should not answer falls through to Flask's own static view."""
    from flask import Response, request
    from werkzeug.security import safe_join

    root = os.path.abspath(static_dir or app.static_folder)
    hashes = Hashes()
    gz = GzCache()
    immutable, gzip_on = _switches()
    stock = app.view_functions["static"]
    warned = set()

    def warn(where, e):
        k = (where, type(e).__name__)
        if k not in warned:
            warned.add(k)
            print("[staticcache] %s: %s: %s (falling back)" % (where, type(e).__name__, e), flush=True)

    def build(filename):
        path = safe_join(root, filename)
        got = read_file(path) if path else None
        if got is None:
            return None                         # missing / not a file / huge: Flask's view decides (404 or stream)
        mt, enc = mimetypes.guess_type(filename)
        if enc is not None:
            return None                         # .gz and friends: keep Flask's Content-Encoding handling
        data, st = got
        full = digest(data)
        short = full[:HASH_LEN]
        hashes.learn(path, st, short)
        compressible = gzip_on and os.path.splitext(filename)[1].lower() in TEXT_EXT and len(data) >= GZ_MIN
        zipped = compressible and "Range" not in request.headers and accepts_gzip(request.headers.get("Accept-Encoding"))
        body = gz.get(full, data) if zipped else data
        resp = Response(body, mimetype=mt or "application/octet-stream")
        resp.headers["Cache-Control"] = cache_control(request.args.get("h"), short, immutable)
        resp.last_modified = int(st.st_mtime)
        resp.set_etag(full[:ETAG_LEN] + ("-gz" if zipped else ""))
        if compressible:
            resp.vary.add("Accept-Encoding")
        if zipped:
            resp.headers["Content-Encoding"] = "gzip"
        else:
            resp.headers["Accept-Ranges"] = "bytes"
        resp.make_conditional(request, accept_ranges=not zipped, complete_length=len(body))
        return resp

    def static_view(filename):
        resp = None
        try:
            resp = build(filename)
        except Exception as e:                  # never let caching take a file off the air
            if getattr(e, "code", None) in (412, 416):
                raise
            warn("static", e)
        return resp if resp is not None else stock(filename=filename)

    app.view_functions["static"] = static_view

    def finish(resp):
        if (request.endpoint == "static" or request.method not in ("GET", "HEAD") or resp.status_code != 200
                or resp.direct_passthrough or resp.is_streamed or resp.headers.get("Content-Encoding")):
            return resp
        mt = resp.mimetype
        if mt not in DYN_GZ_TYPES:
            return resp
        html = mt == "text/html"
        if html:
            text = resp.get_data(as_text=True)
            if "/static/" in text:
                resp.set_data(rewrite_html(text, root, hashes))
            resp.headers["Cache-Control"] = REVALIDATE
        if gzip_on:
            resp.vary.add("Accept-Encoding")
            data = resp.get_data()
            if len(data) >= GZ_MIN and accepts_gzip(request.headers.get("Accept-Encoding")):
                resp.set_data(gzip.compress(data, 5, mtime=0))
                resp.headers["Content-Encoding"] = "gzip"
        if html:
            resp.set_etag(digest(resp.get_data())[:ETAG_LEN])
            resp.make_conditional(request)
        return resp

    @app.after_request
    def _nb_static_cache(resp):
        try:
            return finish(resp)
        except Exception as e:
            warn("after_request", e)
            return resp

    if warm:   # hash static/assets once in the background so the first page after a restart does not wait for it
        threading.Thread(target=lambda: asset_map(root, hashes), name="staticcache-warm", daemon=True).start()
    return {"root": root, "hashes": hashes, "gz": gz, "immutable": immutable, "gzip": gzip_on}

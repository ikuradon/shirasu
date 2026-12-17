"""Server memory: load map data at start-up and return what requests free.

Every loader below is a cached function of the frozen, checksum-verified
assets and never an input chosen by a request, so loading early changes no
image byte. It only moves the 15-25 seconds of decompression and parsing from
the first image of each kind to start-up (and keeps it in memory, as rendering
every kind once already did).
"""

import ctypes
import gc
from importlib import import_module
import sys
import threading
import time


# Cached loaders behind each renderer module, as (module, function, arguments).
# A generation falls back to the earlier ones, so it preloads their data too.
_FALLBACK = {
    'image_service.render_v2': 'image_service.render',
    'image_service.render_v3': 'image_service.render_v2',
    'image_service.render_v4': 'image_service.render_v3',
    'image_service.render_preview': 'image_service.render_v4',
    'image_service.render_v6': 'image_service.render_preview',
    'image_service.render_v7': 'image_service.render_v6',
}
_LOADERS = {
    'image_service.render': (('image_service.render', '_land', ()),),
    'image_service.render_v2': (
        *(('image_service.region_map', '_layer', (name,)) for name in ('marine', 'tsunami', 'prefectures')),
        ('image_service.region_map', '_groups', ()),
    ),
    'image_service.render_v3': (
        ('image_service.map_base_v3', '_land', ()),
        *(
            ('image_service.map_v3', function, (name,))
            for name in ('weather', 'eew')
            for function in ('_layer', '_groups')
        ),
        ('image_service.volcano_map', '_positions', ()),
    ),
    'image_service.render_v4': (),
    'image_service.render_preview': (
        ('image_service.preview_scale', '_catalogue', ()),
        ('image_service.preview_context', '_prefecture_lines', ()),
        ('image_service.ash_map', '_municipalities', ()),
        ('image_service.preview_dcx_areas', '_wards', ()),
        ('image_service.flood_map', '_rivers', ()),
        ('image_service.nwp_map', '_positions', ()),
    ),
    'image_service.render_v6': (('image_service.render_v6', '_logo', ()),),
    'image_service.render_v7': (),
}

try:
    _libc = ctypes.CDLL('libc.so.6')
    _malloc_trim, _mallopt = _libc.malloc_trim, _libc.mallopt
except (OSError, AttributeError):  # Not glibc: freed memory stays with the allocator.
    _malloc_trim = _mallopt = None
_M_ARENA_MAX = -8

_request = threading.local()  # The server runs each request in its own thread.
_ready = threading.Event()
_ready.set()  # Only a server that calls start() waits for its preload.
_failed = False


def loaders(modules):
    """Loaders needed by the renderer modules, including their fallbacks, once each."""
    result = []
    for module in modules:
        chain = []
        while module is not None:
            chain.append(module)
            module = _FALLBACK.get(module)
        for name in reversed(chain):
            for loader in _LOADERS[name]:
                if loader not in result:
                    result.append(loader)
    return tuple(result)


def preload(modules):
    """Call every loader for these renderer modules in this thread."""
    # Renderers hold this lock while they draw. Take it per loader, so a
    # request that arrives meanwhile waits for one loader, not for all.
    lock = import_module('image_service.render')._LOCK
    for module, function, arguments in loaders(modules):
        with lock:
            getattr(import_module(module), function)(*arguments)
    with lock:
        # No figure is alive between renders. Keep the loaded data (millions
        # of objects) out of later collections, which then stay a few ms.
        gc.collect()
        gc.freeze()
    if _malloc_trim is not None:
        _malloc_trim(0)


def release_memory():
    """Free the cycles a render leaves behind and return free heap to the OS.

    Figures and their artists reference each other, so their arrays wait for
    the cyclic collector, and glibc keeps freed heap pages. Without this the
    process grew past 1 GiB within a few dozen images of different kinds.
    Skipped while loading: until the loaded data is frozen, each collection
    walks all of it and would hold up the preload for about a second.
    """
    if not _ready.is_set():
        return
    gc.collect()
    if _malloc_trim is not None:
        _malloc_trim(0)


# The server keeps fewer projected region shapes than offline tools (32 MiB).
# It is only a cache: a miss projects the shapes again, with the same bytes.
SERVER_GEOMETRY_CACHE_BYTES = 8 * 1024 * 1024


def limit_memory():
    """Server memory settings; call before the server starts any thread.

    Each request runs in its own thread, and glibc gives concurrent threads
    separate arenas. Renders take turns under one lock, but each arena kept
    the peak of the renders it served, so eight waiting requests multiplied
    the transient memory and a 1 GiB container was killed. One arena costs
    nothing here because only one render allocates at a time.
    """
    if _mallopt is not None:
        _mallopt(_M_ARENA_MAX, 1)
    try:
        cache = import_module('image_service.preview_geometry_cache')._CACHE
    except ModuleNotFoundError:  # A package without v5.
        return
    cache.max_bytes = SERVER_GEOMETRY_CACHE_BYTES


def note_render(rendered=True):
    """Mark whether this request thread drew an image (a refused bundle did not)."""
    _request.rendered = rendered


def release_after_request():
    """Release memory only after a request that drew; health checks and refusals skip it."""
    if getattr(_request, 'rendered', False):
        _request.rendered = False
        release_memory()


def start(modules):
    """Preload in the background; status() is 'loading' until it finishes."""
    global _failed
    _ready.clear()
    _failed = False
    modules = tuple(modules)

    def run():
        global _failed
        began = time.monotonic()
        try:
            preload(modules)
        except Exception as error:
            # Requests then fail as they would have without a preload, and
            # /healthz keeps reporting the renderer as unavailable. Assets and
            # code only: no request data can appear in this message.
            _failed = True
            print(f'Image map data failed to load: {type(error).__name__}: {error}', file=sys.stderr, flush=True)
        else:
            print(f'Image map data loaded in {time.monotonic() - began:.1f} s', flush=True)
        finally:
            _ready.set()

    thread = threading.Thread(target=run, name='image-preload', daemon=True)
    thread.start()
    return thread


def status():
    if not _ready.is_set():
        return 'loading'
    return 'failed' if _failed else 'ready'

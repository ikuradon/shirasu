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
import threading


# Cached loaders behind each renderer module, as (module, function, arguments).
# A generation falls back to the earlier ones, so it preloads their data too.
_FALLBACK = {'image_service.render_v2': 'image_service.render',
             'image_service.render_v3': 'image_service.render_v2',
             'image_service.render_v4': 'image_service.render_v3',
             'image_service.render_preview': 'image_service.render_v4'}
_LOADERS = {
    'image_service.render': (('image_service.render', '_land', ()),),
    'image_service.render_v2': (
        *(('image_service.region_map', '_layer', (name,)) for name in ('marine', 'tsunami', 'prefectures')),
        ('image_service.region_map', '_groups', ()),
    ),
    'image_service.render_v3': (
        ('image_service.map_base_v3', '_land', ()),
        *(('image_service.map_v3', function, (name,)) for name in ('weather', 'eew')
          for function in ('_layer', '_groups')),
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
}

try:
    _malloc_trim = ctypes.CDLL('libc.so.6').malloc_trim
except (OSError, AttributeError):  # Not glibc: freed memory stays with the allocator.
    _malloc_trim = None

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


def start(modules):
    """Preload in the background; status() is 'loading' until it finishes."""
    global _failed
    _ready.clear()
    _failed = False
    modules = tuple(modules)

    def run():
        global _failed
        try:
            preload(modules)
        except Exception:
            # Requests then fail as they would have without a preload, and
            # /healthz keeps reporting the renderer as unavailable.
            _failed = True
        finally:
            _ready.set()

    thread = threading.Thread(target=run, name='image-preload', daemon=True)
    thread.start()
    return thread


def status():
    if not _ready.is_set():
        return 'loading'
    return 'failed' if _failed else 'ready'

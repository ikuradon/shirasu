"""Copy the licenses guide and the brand files into the site (the only build step).

Run from anywhere: python3 site/build.py
The page renders data/licenses.md in the browser and points its relative
links at the repository on GitHub. The icons (assets/brand/icon-512.png and
icon-1024.png) are served at /icon-512.png and /icon-1024.png for the bot's
Nostr profile picture. The header logo (logo-small.svg, the version drawn for
16-48px, on its own navy tile so it reads on both themes) and the favicons are
served under their names in assets/brand; the site keeps no logo of its own.
"""

import pathlib
import shutil


ROOT = pathlib.Path(__file__).resolve().parent
(ROOT / 'data').mkdir(exist_ok=True)  # not in git: a fresh checkout has no data/
shutil.copyfile(ROOT.parent / 'licenses' / 'README.md', ROOT / 'data' / 'licenses.md')
print('wrote', ROOT / 'data' / 'licenses.md')
BRAND = (
    'icon-512.png',
    'icon-1024.png',
    'logo-small.svg',
    'favicon.svg',
    'favicon.ico',
    'favicon-32.png',
    'favicon-16.png',
    'apple-touch-icon.png',
)
for name in BRAND:
    shutil.copyfile(ROOT.parent / 'assets' / 'brand' / name, ROOT / 'data' / name)
    print('wrote', ROOT / 'data' / name)

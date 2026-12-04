"""Copy the licenses guide and the profile icons into the site (the only build step).

Run from anywhere: python3 site/build.py
The page renders data/licenses.md in the browser and points its relative
links at the repository on GitHub. The icons (assets/brand/icon-512.png and
icon-1024.png) are served at /icon-512.png and /icon-1024.png for the bot's
Nostr profile picture.
"""

import pathlib
import shutil


ROOT = pathlib.Path(__file__).resolve().parent
(ROOT / 'data').mkdir(exist_ok=True)  # not in git: a fresh checkout has no data/
shutil.copyfile(ROOT.parent / 'licenses' / 'README.md', ROOT / 'data' / 'licenses.md')
print('wrote', ROOT / 'data' / 'licenses.md')
for name in ('icon-512.png', 'icon-1024.png'):
    shutil.copyfile(ROOT.parent / 'assets' / 'brand' / name, ROOT / 'data' / name)
    print('wrote', ROOT / 'data' / name)

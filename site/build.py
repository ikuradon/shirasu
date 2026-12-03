"""Copy the licenses guide into the site (the only build step).

Run from anywhere: python3 site/build.py
The page renders data/licenses.md in the browser and points its relative
links at the repository on GitHub.
"""

import pathlib
import shutil


ROOT = pathlib.Path(__file__).resolve().parent
(ROOT / 'data').mkdir(exist_ok=True)  # not in git: a fresh checkout has no data/
shutil.copyfile(ROOT.parent / 'licenses' / 'README.md', ROOT / 'data' / 'licenses.md')
print('wrote', ROOT / 'data' / 'licenses.md')

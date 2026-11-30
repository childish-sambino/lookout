"""Read and write JSON files, writing atomically so a reader never sees half a file.

Standard library only, and Python 3.9 compatible.
"""

import json
import os
import tempfile
from pathlib import Path


def load(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save(path, obj, *, indent=2, sort_keys=True, ensure_ascii=True, mode=None):
    """Write obj as JSON through a temp file in the same folder, then swap it in. The file keeps its current
    permissions unless `mode` is given; a new file gets 0644. A failed write leaves the old file and no temp file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(obj, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

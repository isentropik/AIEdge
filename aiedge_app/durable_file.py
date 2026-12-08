"""Flush directory entries on Linux after persistent file creation or rename.

Windows local tests retain file fsync and atomic replacement, but do not claim
POSIX directory durability. The filesystem and storage hardware must also honor
flushes; this helper is not evidence of physical power-loss recovery.
"""
import json
import os
import tempfile
from pathlib import Path

def replace_json(path, value):
    stream = tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(json.dumps(value, allow_nan=False).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)

DIRECTORY_FSYNC = os.name == 'posix'

def sync_directory(path):
    if not DIRECTORY_FSYNC:return False
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
    try:os.fsync(descriptor)
    finally:os.close(descriptor)
    return True

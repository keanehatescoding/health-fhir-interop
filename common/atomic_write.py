"""Replace a file's contents so a concurrent reader never sees a partial file.

The demo UI's review-decision endpoint rebuilds data/patient_clusters.json,
data/fhir_ready/*.ndjson and data/review_decisions.json in-process while other
requests may be reading them. A plain write_text/open("w") truncates the file
first, so a read during the write can get empty or half-written JSON. Writing
to a uniquely named temp file in the same directory and renaming it over the
target is atomic on POSIX: readers see either the old file or the new one.
"""
import os
import pathlib
import uuid


def atomic_write_text(path, text: str) -> None:
    path = pathlib.Path(path)
    # unique per call, so two overlapping rebuilds never share a temp file
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    # 0666 is filtered by the umask, so a new file gets the same mode a plain write would
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w") as f:
            if path.exists():
                # keep the target's mode, and set it before any content is written
                os.chmod(tmp, path.stat().st_mode & 0o777)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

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
import tempfile


def atomic_write_text(path, text: str) -> None:
    path = pathlib.Path(path)
    # unique per call, so two overlapping rebuilds never share a temp file
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        # mkstemp creates the file 0600; keep the target's mode (or a normal 0644)
        os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise

"""On-disk format for the match-detail corpus.

The collector used to dump the raw API response as JSON, which cost ~142MB for
a single day and about ten seconds and a gigabyte of resident memory to read
back — for a frame the bot then trimmed to 23 columns. Parquet stores the same
day in ~6MB and, being columnar, lets the reader ask for only those columns and
skip the rest of the file entirely.

Three shapes therefore exist on disk, and everything here exists to read all of
them so no historical data is stranded:

  *.parquet   what the collector writes now.
  *.json      a flat list of player rows — what the collector used to write.
  *.json      a dict keyed by match ID, each value the ten rows for that match
              — older archives again.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Iterable, List

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import ujson as json

SUFFIX: str = ".parquet"


# Legacy JSON is readable, but a reader with a memory limit should not attempt
# it: a day of raw JSON peaks at roughly eight times its own size in Python
# objects, and archived days run past a gigabyte. Set this where only converted
# data should be touched — the bot, and anything else that has to stay inside a
# pod limit while a conversion is in flight.
PARQUET_ONLY: bool = os.environ.get("SMITELE_CORPUS_PARQUET_ONLY", "") not in (
    "",
    "0",
    "false",
    "False",
)


def is_corpus_file(name: str) -> bool:
    if name.endswith(SUFFIX):
        return True
    return not PARQUET_ONLY and name.endswith(".json")


def frame_for_storage(frame: pd.DataFrame) -> pd.DataFrame:
    """Make a raw-record frame safe to serialise.

    Hi-Rez returns a handful of fields with inconsistent types across rows —
    an int for most players and a string for some. Arrow infers one type per
    column and raises on the mismatch, so those columns are normalised to text.
    Columns with a clean inferred type are left exactly as they are.
    """
    for column in frame.columns:
        if frame[column].dtype != object:
            continue
        try:
            pd.api.types.infer_dtype(frame[column], skipna=True)
            frame[column] = frame[column].astype(
                "string" if _is_mixed(frame[column]) else frame[column].dtype
            )
        except (TypeError, ValueError):
            frame[column] = frame[column].astype("string")
    return frame


def _is_mixed(series: pd.Series) -> bool:
    inferred = pd.api.types.infer_dtype(series, skipna=True)
    return inferred.startswith("mixed") or inferred == "unknown-array"


def read_frame(path: str, exclude: Iterable[str] = ()) -> pd.DataFrame:
    """Read one corpus file, dropping `exclude` as early as the format allows.

    For Parquet that means never reading those columns off disk at all, which
    is where most of the speedup comes from.
    """
    excluded = set(exclude)

    if path.endswith(SUFFIX):
        def read():
            keep = [name for name in pq.read_schema(path).names if name not in excluded]
            return pd.read_parquet(path, columns=keep)

        return _with_retry(read, path)

    with open(path, "r", encoding="utf-8") as file:
        records = json.loads(file.read())

    return pd.DataFrame.from_records(
        _flatten(records),
        exclude=[column for column in excluded if column],
    )


READ_ATTEMPTS: int = 4


def _with_retry(read, path: str):
    """Retry a read that failed for reasons the file itself isn't to blame for.

    The corpus lives on an SMB share, and a read of it occasionally fails
    mid-stream — pyarrow surfaces that as "Unexpected end of stream", which
    looks exactly like a truncated file. It isn't: a verification pass over all
    3,306 files immediately afterwards found every one readable. Without a
    retry a single blip kills a job hundreds of files in, having done all the
    work up to that point.
    """
    delay = 1.0
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return read()
        except (OSError, pa.ArrowInvalid) as error:
            if attempt == READ_ATTEMPTS:
                raise
            print(
                f"Read failed ({error}) on {os.path.basename(path)}, "
                f"attempt {attempt}/{READ_ATTEMPTS}; retrying in {delay:.0f}s",
                flush=True,
            )
            time.sleep(delay)
            delay *= 2
    return None


def read_frame_columns(path: str, columns: Iterable[str]) -> pd.DataFrame:
    """Read exactly `columns` from one corpus file.

    The inverse of read_frame's exclude list, for callers that know the small
    set they want rather than the large set they don't — which is most of the
    win from a columnar format. Columns absent from the file come back empty
    rather than raising, so a corpus spanning schema changes still loads.
    """
    wanted = list(dict.fromkeys(columns))

    if path.endswith(SUFFIX):
        def read():
            # One open for both the schema and the data. On the SMB share the
            # round trips are the cost of a small read: asking for the schema
            # and then calling pd.read_parquet, which opens the file again
            # through the dataset reader, took about twice as long per file.
            with pq.ParquetFile(path) as file:
                available = set(file.schema_arrow.names)
                table = file.read(columns=[c for c in wanted if c in available])
            return table.to_pandas()

        frame = _with_retry(read, path)
    else:
        with open(path, "r", encoding="utf-8") as file:
            frame = pd.DataFrame.from_records(_flatten(json.loads(file.read())))
        frame = frame[[c for c in wanted if c in frame.columns]]

    for column in wanted:
        if column not in frame.columns:
            frame[column] = None
    return frame[wanted]


def _flatten(records: Any) -> List[Dict[str, Any]]:
    """Normalise either JSON shape to a flat list of player rows.

    Filtering a dict walks its keys, so the match-ID-keyed shape used to
    produce a frame built from ID strings rather than from matches.
    """
    if isinstance(records, dict):
        rows: List[Dict[str, Any]] = []
        for value in records.values():
            if value is None:
                continue
            rows.extend(row for row in value if row is not None)
        return rows

    return [row for row in records if row is not None]


def corpus_paths(*directories: str) -> List[str]:
    """Every corpus file across the given directories, oldest name first.

    The bot reads its live directory and its archive together, so history that
    has rotated out still feeds builds.
    """
    # Deduplicated by real path. The live and archive directories are normally
    # distinct, but if they ever resolve to the same place a file read twice
    # doubles every match's roster, and downstream code that checks roster size
    # then silently discards the whole corpus.
    found: Dict[str, str] = {}
    for directory in directories:
        if not directory or not os.path.isdir(directory):
            continue
        for root, _, files in os.walk(directory):
            for name in files:
                if is_corpus_file(name):
                    path = os.path.join(root, name)
                    found.setdefault(os.path.realpath(path), path)
    return sorted(found.values(), key=os.path.basename)

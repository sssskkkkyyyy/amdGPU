"""Reanalyze a completed locality archive without extraction or GPU execution."""
import argparse
import csv
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import tarfile

from run_locality_baseline import collect_records, summarize


def analyze(archive, out):
    with tarfile.open(archive, "r:gz") as tar:
        files = {m.name: m for m in tar if m.isfile()}
        top = [n for n in files if n.endswith("/complete.json")
               and len(PurePosixPath(n).parts) == 2]
        if len(top) != 1:
            raise ValueError("Expected one top-level complete.json")
        prefix = str(PurePosixPath(top[0]).parent)

        def read(name):
            return tar.extractfile(files[name]).read().decode("utf-8")

        complete = json.loads(read(top[0]))
        if complete != {"runs": 8, "measured": 240}:
            raise ValueError("Archive does not contain a complete eight-run campaign")
        rows = []
        logs = {}
        for i in range(1, 9):
            run_id = f"run_{i:02d}"
            base = f"{prefix}/{run_id}/"
            if json.loads(read(base + "complete.json")).get("measured") != 30:
                raise ValueError(f"Incomplete run {run_id}")
            results = [n for n in files if n.startswith(base) and n.endswith("_results.json")]
            if len(results) != 1:
                raise ValueError(f"Expected one profiler result for {run_id}")
            times = list(csv.DictReader(io.StringIO(read(base + "times.csv"))))
            doc = json.loads(read(results[0]))["rocprofiler-sdk-tool"][0]
            rows.extend(collect_records(doc, times, run_id, "".join(t["condition"] for t in times)))
            logs[run_id] = read(base + "profile.log")
        env = json.loads(read(prefix + "/environment.json"))
    out.mkdir(parents=True, exist_ok=False)
    summarize(rows, out)
    sha = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    provenance = dict(archive=archive.name, archive_sha256=sha.hexdigest(),
                      experiment_commit=env.get("commit"), process_uid=env.get("uid"),
                      process_euid=env.get("euid"), effective_capabilities=env.get("caps"),
                      kfd_rw=env.get("kfd_rw"), raw_profile_logs=logs)
    (out / "provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    print((out / "analysis.txt").read_text(encoding="utf-8"))
    print(f"Analysis written to {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    analyze(args.archive, args.out)

"""Offline known-boundary analysis; requires NumPy. No GPU access."""
import argparse
import csv
import io
import json
from pathlib import Path, PurePosixPath
import tarfile
import numpy as np
from analyze_toggle import score


def threshold(rows):
    # Exact balanced-accuracy optimization in O(n log n); train data only.
    ordered = sorted(rows, key=lambda r: r['median_us'])
    positives = sum(r['label'] for r in ordered)
    negatives = len(ordered) - positives
    tp, fp = positives, negatives
    candidates = [(0.5, ordered[0]['median_us'] - 1)]
    i = 0
    while i < len(ordered):
        value = ordered[i]['median_us']
        while i < len(ordered) and ordered[i]['median_us'] == value:
            tp -= ordered[i]['label']
            fp -= 1 - ordered[i]['label']
            i += 1
        cut = (value + ordered[i]['median_us']) / 2 if i < len(ordered) else value + 1
        candidates.append(((tp / positives + 1 - fp / negatives) / 2, cut))
    middle = np.median([r['median_us'] for r in ordered])
    return max(candidates, key=lambda x: (x[0], -abs(x[1] - middle)))[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('archive', type=Path)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    data, timelines, completed, plan = {}, {}, {}, None
    with tarfile.open(args.archive, 'r|gz') as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name)
            stream = archive.extractfile(member)
            if path.name == 'probe.csv':
                data[str(path.parent)] = np.loadtxt(stream, delimiter=',', skiprows=1, usecols=(1, 6), ndmin=2)
            elif path.name == 'timeline.csv':
                timelines[str(path.parent)] = list(csv.DictReader(io.StringIO(stream.read().decode('utf-8'))))
            elif path.name == 'complete.json':
                completed[path.parent.name] = json.load(stream)
            elif path.name == 'plan.json':
                plan = json.load(stream)
    results = []
    for width in (.1, .25, .5, 1.):
        trials = []
        for item in plan['trials']:
            marker = completed[item['id']]
            key = next(k for k in data if k.endswith('/' + item['id'] + '/' + marker['attempt']))
            raw = data[key]
            if not np.isfinite(raw).all() or np.any(raw[:, 1] <= 0) or np.any(np.diff(raw[:, 0]) < 0):
                raise ValueError('Invalid samples')
            rows = []
            for slot in timelines[key]:
                # Fixed 3s interior: identical coverage despite timing jitter.
                start = float(slot['unix_start']) + .5
                end = start + 3
                if end > float(slot['unix_end']) - .5:
                    raise ValueError('Slot too short')
                count = int(np.floor((end - start + 1e-5) / width))
                for index in range(count):
                    a, b = start + index * width, min(start + (index + 1) * width, end)
                    first, last = np.searchsorted(raw[:, 0], [a, b])
                    chunk = raw[first:last]
                    chunk = chunk[chunk[:, 0] + chunk[:, 1] / 1e6 <= b]
                    if len(chunk) < 10:
                        raise ValueError('Insufficient samples in short window')
                    rows.append(dict(label=int(slot['label']), median_us=float(np.median(chunk[:, 1]))))
            trials.append(dict(item, rows=rows))
        for sdma in ('1', '0'):
            train = [r for t in trials if t['sdma'] == sdma and t['split'] == 'train' and t['case'] == 'same_group' for r in t['rows']]
            cut = threshold(train)
            result = dict(width_seconds=width, sdma=sdma, threshold_us=cut, training=score(train, cut), test={})
            for case in ('same_group', 'cross_group', 'sham'):
                selected = [t for t in trials if t['sdma'] == sdma and t['split'] == 'test' and t['case'] == case]
                result['test'][case] = dict(pooled=score([r for t in selected for r in t['rows']], cut),
                    runs=[dict(id=t['id'], **score(t['rows'], cut)) for t in selected])
            results.append(result)
            print(json.dumps(result), flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()


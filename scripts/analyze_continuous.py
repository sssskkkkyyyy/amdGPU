"""Fixed-grid causal decisions, frozen thresholds; NumPy required. No GPU access."""
import argparse
import csv
import io
import json
from pathlib import Path, PurePosixPath
import tarfile
import numpy as np
from analyze_toggle import score


def decisions(raw, width, threshold):
    # Anchor only to probe data. Phase is fixed before analysis, not tuned.
    origin = raw[0, 0] + .037
    count = int((raw[-1, 0] - origin) // width)
    result = []
    for index in range(count):
        start, end = origin + index * width, origin + (index + 1) * width
        lo, hi = np.searchsorted(raw[:, 0], [start, end])
        chunk = raw[lo:hi]
        chunk = chunk[chunk[:, 0] + chunk[:, 1] / 1e6 <= end]
        if len(chunk) < 10:
            raise ValueError('Too few completed samples in fixed grid window')
        median = float(np.median(chunk[:, 1]))
        result.append(dict(start=start, end=end, median_us=median, prediction=int(median >= threshold)))
    return result


def evaluate(rows, timeline, threshold, sham):
    starts = np.array([float(s['unix_start']) for s in timeline])
    labels = np.array([int(s['label']) for s in timeline])
    stop = float(timeline[-1]['unix_end'])
    scored, alarms, crossings = [], 0, 0
    previous_false = False
    for row in rows:
        # Truth is joined after decisions. Endpoint state is the causal target.
        index = int(np.searchsorted(starts, row['end'], side='right')) - 1
        if index < 0 or row['end'] >= stop:
            continue
        label = 0 if sham else int(labels[index])
        item = dict(row, label=label)
        scored.append(item)
        false = label == 0 and row['prediction'] == 1
        if false and not previous_false:
            alarms += 1
        previous_false = false
        crossings += int(np.any((starts[1:] > row['start']) & (starts[1:] <= row['end'])))
    if sham:
        metrics = dict(windows=len(scored), false_positive_rate=sum(r['prediction'] for r in scored)/len(scored))
    else:
        metrics = score(scored, threshold)
    metrics.update(false_alarm_episodes=alarms, boundary_crossing_windows=crossings,
                   observed_seconds=len(scored)*(rows[0]['end']-rows[0]['start']))
    transitions = []
    if not sham:
        for i in range(1, len(starts)):
            if labels[i] == labels[i-1]:
                continue
            switch = starts[i]
            future = next((starts[j] for j in range(i+1, len(starts)) if labels[j] != labels[i]), stop)
            after = [r for r in scored if switch <= r['end'] < future]
            delay = None
            for a, b in zip(after, after[1:]):
                if a['prediction'] == b['prediction'] == labels[i]:
                    delay = b['end'] - switch
                    break
            before = [r for r in scored if r['end'] < switch][-2:]
            transitions.append(dict(new_state=int(labels[i]), delay_seconds=delay,
                                    preceding_two_correct=len(before)==2 and all(r['prediction']==labels[i-1] for r in before)))
    return dict(metrics=metrics, transitions=transitions)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('archive', type=Path)
    p.add_argument('--thresholds', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    frozen = json.loads(args.thresholds.read_text())
    cuts = {(r['width_seconds'], r['sdma']):r['threshold_us'] for r in frozen}
    data, timelines, markers, plan = {}, {}, {}, None
    with tarfile.open(args.archive, 'r|gz') as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = PurePosixPath(member.name)
            stream = archive.extractfile(member)
            if path.name == 'probe.csv':
                data[str(path.parent)] = np.loadtxt(stream, delimiter=',', skiprows=1, usecols=(1,6), ndmin=2)
            elif path.name == 'timeline.csv':
                timelines[str(path.parent)] = list(csv.DictReader(io.StringIO(stream.read().decode())))
            elif path.name == 'complete.json':
                markers[path.parent.name] = json.load(stream)
            elif path.name == 'plan.json':
                plan = json.load(stream)
    results = []
    for width in (.1, .5):
        for item in plan['trials']:
            if item['split'] != 'test':
                continue
            key = next(k for k in data if k.endswith('/'+item['id']+'/'+markers[item['id']]['attempt']))
            raw = data[key]
            if not np.isfinite(raw).all() or np.any(raw[:,1]<=0) or np.any(np.diff(raw[:,0])<0):
                raise ValueError('Invalid probe data')
            cut = cuts[width,item['sdma']]
            predictions = decisions(raw,width,cut)
            result = dict(item,width_seconds=width,threshold_us=cut,
                          **evaluate(predictions,timelines[key],cut,item['case']=='sham'))
            results.append(result)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(results,indent=2),encoding='utf-8')
    for width in (.1,.5):
        for sdma in ('1','0'):
            for case in ('same_group','cross_group','sham'):
                selected=[r for r in results if r['width_seconds']==width and r['sdma']==sdma and r['case']==case]
                metrics=[r['metrics'] for r in selected]
                transitions=[t for r in selected for t in r['transitions']]
                delays=[t['delay_seconds'] for t in transitions if t['delay_seconds'] is not None]
                print(width,sdma,case,'runs',metrics,'transitions',len(transitions),'miss',sum(t['delay_seconds'] is None for t in transitions),
                      'preceding_correct',sum(t['preceding_two_correct'] for t in transitions),
                      'delay_median_p95_max',np.percentile(delays,[50,95,100]).tolist() if delays else [])


if __name__=='__main__':
    main()

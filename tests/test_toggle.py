"""CPU-only checks for scheduling, guarded extraction, and held-out scoring.

The HIP stub checks C++ control flow only; it cannot validate ROCm behavior.
"""
import csv
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from analyze_toggle import analyze, fit_threshold, score, windows
from run_toggle_campaign import main, run_trial


FAKE = '''import argparse,csv
p=argparse.ArgumentParser()
for key in ['device','cpu','direction','memory','bytes','seconds','start-at','placement','schedule','timeline']:
    p.add_argument('--'+key)
a=p.parse_args(); start=float(a.start_at)
print('sample,unix_start,device,direction,memory,bytes,elapsed_us,gb_s')
if a.schedule:
    with open(a.schedule,newline='') as f: slots=list(csv.DictReader(f))
    with open(a.timeline,'w',newline='') as f:
        w=csv.writer(f);w.writerow(['slot','label','active','unix_start','unix_end','copies'])
        for i,s in enumerate(slots):
            w.writerow([i,s['label'],s['active'],start+float(s['begin']),start+float(s['end']),100 if int(s['active']) else 0])
else:
    for i in range(int(float(a.seconds)*20)):
        latency=10000 if i%40<5 or i%40>=35 else 100
        print(f'{i},{start+i/20},{a.device},h2d,pinned,{a.bytes},{latency},1')
'''


class ToggleTests(unittest.TestCase):
    def test_campaign_completion_archive_and_resume_with_mock_linux(self):
        real_popen = subprocess.Popen
        launched = []
        def launch(command, **kwargs):
            launched.append(command)
            return real_popen([sys.executable, *command], **kwargs)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            binary = base / "fake.py"
            binary.write_text(FAKE)
            out = base / "campaign"
            machine = dict(devices={0: "fake0", 1: "fake1", 2: "fake2"}, listing="CPU mock only",
                           topology={}, probe_cpu=0, peer_cpu=1)
            argv = ["run_toggle_campaign.py", "--out", str(out), "--binary", str(binary),
                    "--repeats", "4", "--slots", "4", "--slot-seconds", "2", "--guard-seconds", ".25"]
            fake_fcntl = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *args: None)
            with patch.dict(sys.modules, {"fcntl": fake_fcntl}), patch("sys.platform", "linux"), \
                    patch("sys.argv", argv), patch("run_toggle_campaign.preflight", return_value=machine), \
                    patch("run_toggle_campaign.subprocess.run"), \
                    patch("run_toggle_campaign.subprocess.Popen", side_effect=launch), \
                    patch("run_toggle_campaign.time.sleep"), patch("pathlib.Path.cwd", return_value=ROOT), \
                    contextlib.redirect_stdout(io.StringIO()):
                main()
                before = len(launched)
                self.assertEqual(before, 48)
                self.assertTrue(out.with_name("campaign.tar.gz").is_file())
                self.assertEqual(json.loads((out / "analysis.json").read_text())["completed"], 24)
                argv.append("--resume")
                main()
                self.assertEqual(len(launched), before)
                self.assertTrue(all(len(list(p.glob("attempt_*"))) == 1 for p in out.iterdir() if p.is_dir()))

    def test_default_plan_and_split(self):
        output = subprocess.check_output([sys.executable, str(ROOT / "scripts/run_toggle_campaign.py"),
                                          "--out", "unused", "--plan-only"], text=True)
        plan = json.loads(output[output.index("{"):])
        self.assertEqual(len(plan["trials"]), 36)
        self.assertEqual(plan["slots"] * plan["slot_seconds"], 200)
        self.assertEqual({t["repeat"] for t in plan["trials"] if t["split"] == "train"}, {1, 2, 3})
        self.assertEqual({t["repeat"] for t in plan["trials"] if t["split"] == "test"}, {4, 5, 6})

    def test_run_trial_and_sham(self):
        real_popen = subprocess.Popen
        def launch(command, **kwargs):
            return real_popen([sys.executable, *command], **kwargs)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            binary = base / "fake.py"
            binary.write_text(FAKE)
            config = dict(slots=4, slot_seconds=2, guard_seconds=.25, device=0, bytes=4096)
            machine = dict(topology={}, probe_cpu=0, peer_cpu=1)
            for case in ("same_group", "sham"):
                trial = base / case
                trial.mkdir()
                with patch("run_toggle_campaign.subprocess.Popen", side_effect=launch):
                    rows = run_trial(binary, trial, dict(seed=123, sdma="1", peer=1, case=case), config, machine)
                self.assertEqual(len(rows), 4)
                self.assertEqual(sum(r["label"] for r in rows), 2)
                self.assertTrue(all(r["samples"] >= 20 for r in rows))
                self.assertTrue(all(r["median_us"] == 100 for r in rows))
                if case == "sham":
                    self.assertTrue(all(r["active"] == 0 for r in rows))
                metadata = json.loads((trial / "run.json").read_text())
                self.assertEqual(metadata["exit_codes"], [0, 0])
                # Missing coverage must reject a run, not silently drop slots.
                (trial / "probe.csv").write_text("sample,unix_start,elapsed_us\n0,0,100\n")
                with self.assertRaises(ValueError):
                    windows(trial, .25)

    def test_training_threshold_does_not_use_test_labels(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            trials = []
            for repeat, split in ((1, "train"), (2, "test")):
                item = dict(id=f"r{repeat}", sdma="1", case="same_group", repeat=repeat, split=split)
                trials.append(item)
                directory = root / item["id"]
                directory.mkdir()
                rows = [dict(label=label, median_us=(110 if label else 100) if split == "train"
                             else (100 if label else 110)) for label in [0, 1] * 4]
                (directory / "complete.json").write_text(json.dumps(dict(windows=rows)))
            (root / "plan.json").write_text(json.dumps(dict(trials=trials)))
            analyze(root)
            result = json.loads((root / "analysis.json").read_text())["detection"][0]
            self.assertEqual(result["threshold_us"], 105)
            self.assertEqual(result["training"]["balanced_accuracy"], 1)
            self.assertEqual(result["test"]["same_group"]["pooled"]["balanced_accuracy"], 0)

    @unittest.skipUnless(shutil.which("g++"), "No native C++ compiler")
    def test_cpp_schedule_with_cpu_stub(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            include = root / "hip"
            include.mkdir()
            (include / "hip_runtime.h").write_text('''#pragma once
#include <cstdlib>
#include <cstring>
#include <thread>
#include <chrono>
using hipError_t=int; using hipStream_t=int;
constexpr int hipSuccess=0,hipMemcpyHostToDevice=1,hipMemcpyDeviceToHost=2,hipStreamNonBlocking=0;
struct hipDeviceProp_t { const char* name="CPU_STUB"; const char* gcnArchName="stub"; };
inline const char* hipGetErrorString(int){return "stub";}
inline int hipGetDeviceCount(int* x){*x=4;return 0;}
inline int hipGetDeviceProperties(hipDeviceProp_t*,int){return 0;}
inline int hipDeviceGetPCIBusId(char* x,int,int){std::strcpy(x,"0000:68:00.0");return 0;}
inline int hipSetDevice(int){return 0;}
inline int hipHostMalloc(void** p,size_t n){*p=std::malloc(n);return *p?0:1;}
inline int hipMalloc(void** p,size_t n){return hipHostMalloc(p,n);}
inline int hipMemcpy(void* d,const void* s,size_t n,int){std::memcpy(d,s,n);return 0;}
inline int hipMemcpyAsync(void* d,const void* s,size_t n,int k,int){return hipMemcpy(d,s,n,k);}
inline int hipStreamCreateWithFlags(int* s,int){*s=0;return 0;}
inline int hipStreamSynchronize(int){std::this_thread::sleep_for(std::chrono::microseconds(100));return 0;}
inline int hipStreamDestroy(int){return 0;}
inline int hipFree(void* p){std::free(p);return 0;}
inline int hipHostFree(void* p){return hipFree(p);}
''')
            binary = root / "bench.exe"
            try:
                subprocess.run(["g++", "-std=c++17", "-I", str(root), str(ROOT / "src/transfer_bench.cpp"),
                                "-o", str(binary)], check=True, capture_output=True)
            except OSError as error:
                self.skipTest(f"Native compiler cannot start: {error}")
            schedule, timeline = root / "schedule.csv", root / "timeline.csv"
            schedule.write_text("begin,end,label,active\n0,0.02,0,0\n0.02,0.04,1,1\n")
            with (root / "samples.csv").open("w") as output:
                subprocess.run([str(binary), "--bytes", "4096", "--seconds", ".04", "--start-at", "0",
                                "--schedule", str(schedule), "--timeline", str(timeline)],
                               stdout=output, stderr=subprocess.PIPE, check=False)
            # Scheduled runs must reject a missed shared deadline.
            with timeline.open() as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 0)
            import time
            with (root / "samples.csv").open("w") as output:
                subprocess.run([str(binary), "--bytes", "4096", "--seconds", ".04", "--start-at", str(time.time()+.2),
                                "--schedule", str(schedule), "--timeline", str(timeline)],
                               stdout=output, stderr=subprocess.PIPE, check=True)
            with timeline.open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(int(rows[0]["copies"]), 0)
            self.assertGreater(int(rows[1]["copies"]), 0)
            schedule.write_text("begin,end,label,active\n0,.01,1,1\n.02,.04,0,0\n")
            bad = subprocess.run([str(binary), "--seconds", ".04", "--schedule", str(schedule),
                                  "--timeline", str(timeline)], capture_output=True)
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()

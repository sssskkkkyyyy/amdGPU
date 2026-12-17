# Root address preflight for TCC mapping

## Purpose

This short preflight checks whether the fpga05 kernel exposes enough AMDGPU GPUVM information to relate a live HIP VRAM allocation to its backing pages. It also records effective profiling capabilities and the ROCm profiler version. It does not read or modify GPU page tables directly, change driver settings, or run an address sweep. It skips `rocminfo`, which exceeded its timeout when invoked as root, and `rocprofv3 --doctor`, which this server's ROCm version does not support.

## Run on fpga05

From the repository root, use a new output directory each time:

```bash
sudo -E python3 scripts/run_tcc_root_address_preflight.py \
  --device 0 --bytes 67108864 --hold-seconds 20 \
  --out results/tcc_root_address_preflight_01
```

The helper allocates and touches a 64 MiB HIP device buffer, prints its GPU virtual pointer, and keeps it alive while the script reads AMDGPU debugfs. It exits after 20 seconds and frees the allocation. The script captures `amdgpu_vm_info`, `amdgpu_gem_info`, and `vm_pagetable_info` when present. It checks every `/sys/kernel/debug/dri/*` card directory because this node has four MI210 devices. For VM/GEM summaries it saves the complete section for the temporary process, through the next process header. If HIP setup times out, the report also captures the helper's PID, process state, wait channel, and kernel stack when the OS permits.

## Completion and files to return

```bash
cat results/tcc_root_address_preflight_01/preflight.json
find results/tcc_root_address_preflight_01 -maxdepth 1 -type f -printf '%f %s bytes\n'
tar -czf results/tcc_root_address_preflight_01.tar.gz -C results tcc_root_address_preflight_01
```

Send the new run's `.tar.gz`. It contains the JSON report, HIP build log, allocation output, and any captured VM/GEM debugfs files. The report records whether the live allocation PID appears in each debugfs capture. A `PREFLIGHT_PARTIAL` result still writes `preflight.json`; send the archive and the console error.

## How to interpret it

- If `amdgpu_vm_info` or `amdgpu_gem_info` identifies the allocation PID and GPU virtual address, the driver exposes buffer-level mapping information.
- If a `vm_pagetable_info` capture contains leaf mappings and VRAM backing addresses, it may provide the information needed to test a physical-address hash model. The actual fields must be inspected before drawing that conclusion.
- If only buffer metadata and GPU virtual addresses appear, root access did not expose the VRAM page mapping through this kernel's debugfs. We can still fit the observed GPU-virtual-address-to-counter-index mapping. A physical-address model would then require driver-side instrumentation at GPUVM mapping time.
- `TCC_READ`, `TCC_REQ`, and `TCC_BUSY` array positions remain the experiment's observed counter indices. The preflight does not independently establish physical TCC labels.

The active allocation and debugfs inspection last about 20 seconds. AMDGPU's debugfs source may contain system-wide process entries; the script stores only lines associated with the temporary probe PID, along with the names of files present on each card.

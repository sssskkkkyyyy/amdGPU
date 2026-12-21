# MI210 GPU page-table investigation with UMR

## Goal

For one live `hipMalloc` allocation, connect its GPU virtual address (GPUVA) to the GPU physical page backing it. This is the missing link for testing whether TCC ordinal effects can be explained by physical-address bits.

## Why this route

UMR documents a KFD user-queue mode that binds to a particular process and then decodes that process's GPU virtual addresses into PDE/PTE entries and physical page addresses. The documented form is `umr --user-queue kfd,pid=<PID>,queue=<N> -vm 0@<GPUVA> 1`. The `0@` prefix selects a VM read/decode; when a client queue is bound, the client VM is selected and the VMID value is ignored.

The per-client `vm_pagetable_info` debugfs entry, where present, exposes the root page-table base address. It does not itself dump the leaf PTE mappings. UMR is the likely traversal tool.

## Safety boundary

Do not use the old global `amdgpu_vm_info` reader. It was the path associated with the fpga05 kernel fault. `amdgpu_gem_info` is also excluded from this protocol.

UMR uses debugfs interfaces to attach to the process VM and read page-table memory. This is a different path from the global VM-info listing, but it still touches driver debugfs and VRAM/GTT access. First verify the exact host driver supports the needed per-client interfaces. Do not attempt the page walk if those checks fail or if the admin asks us to stop.

## Stage 1: check tool and kernel support

Run on fpga05 from the repo root:

```bash
uname -r
modinfo -F version amdgpu
modinfo -n amdgpu
command -v umr || true
if command -v umr >/dev/null 2>&1; then umr --version; fi
sudo find /sys/kernel/debug/dri /sys/kernel/debug/kfd -maxdepth 6 -type f \
  \( -name 'vm_pagetable_info' -o -name 'mqds' \) -print 2>/dev/null
```

The `find` command lists filenames only; it does not open or read them. The server is known to run kernel 5.15 with an out-of-tree amdgpu module, so upstream UMR user-queue support cannot be assumed. UMR's documentation says the required debugfs support was added to the AMD Linux tree in late August 2025 and that older kernels often lack it. A vendor backport may still exist, which is why we check the actual module and paths.

If `umr` is absent, or the driver has no user-queue debugfs support, stop here. Do not read the global VM-info files. We would then need an admin-approved driver update/backport or a kernel-side instrumentation build; root permission alone cannot add missing driver interfaces.

## Stage 2: enumerate UMR support without decoding memory

Only if UMR is installed, record the device mapping and test whether UMR can enumerate KFD queues:

```bash
sudo umr --enumerated
sudo umr --instance 0 --list-uq
```

Use the UMR instance that maps to the intended MI210 PCI BDF; UMR instance numbering is not guaranteed to equal HIP ordinal numbering. If `--list-uq` reports that client debugfs files or kernel support are missing, stop. Save the exact error.

## Stage 3: one-allocation proof of concept

After Stage 2 succeeds, build and run the existing short-lived allocation helper as the normal GPU user, not under `sudo`:

```bash
mkdir -p build
/opt/rocm/bin/hipcc -O2 -std=c++17 src/tcc_gpuvm_hold.cpp -o build/tcc_gpuvm_hold
./build/tcc_gpuvm_hold 0 67108864 120
```

Keep it running and copy the `READY pid=... device_ptr=...` line. In another terminal, first bind to that exact PID and print queue metadata:

```bash
sudo umr --instance <UMR_INSTANCE> \
  --user-queue kfd,pid=<PID>,queue=0 --print-uq
```

Only if the selected process and queue are correct, make one read-only one-page decode:

```bash
sudo umr --instance <UMR_INSTANCE> \
  --user-queue kfd,pid=<PID>,queue=0 \
  -vm 0@<GPUVA_FROM_READY_LINE> 1
```

This should show the page-table levels and leaf PTE/PBA. Do not add a sweep yet. First confirm the VA is the helper's allocation and the leaf mapping is valid. Save output and kernel log before any broader experiment.

## What to send back

Send the Stage 1 output. If Stage 1 and Stage 2 pass, also send the complete `--list-uq`, `--print-uq`, and single-page decode output, plus `READY pid/device_ptr`. Do not send unrelated global VM-info dumps.

## Sources

- [UMR GPU memory access and VM decoding](https://umr.readthedocs.io/en/main/vm_decoding.html)
- [UMR user-queue support and kernel requirements](https://umr.readthedocs.io/en/main/user_queue.html)
- [Linux AMDGPU debugfs documentation](https://docs.kernel.org/gpu/amdgpu/debugfs.html)
- [AMDGPU per-client `vm_pagetable_info` patch discussion](https://lkml.iu.edu/2507.0/00126.html)

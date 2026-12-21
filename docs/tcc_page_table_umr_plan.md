# MI210 GPU page-table investigation with UMR

## Goal

For one live hipMalloc allocation, connect its GPU virtual address (GPUVA) to the GPU physical page backing it. This is the missing link for testing whether TCC ordinal effects can be explained by physical-address bits.

## Why this route

UMR documents a KFD user-queue mode that binds to a particular process and decodes that process's GPU virtual addresses into PDE/PTE entries and physical page addresses. The documented form is:

    umr --user-queue kfd,pid=<PID>,queue=<N> -vm 0@<GPUVA> 1

When a client queue is bound, its VM is selected and the VMID value is ignored.

The per-client vm_pagetable_info debugfs entry, where present, exposes the root page-table base address. It does not itself dump the leaf PTE mappings. UMR is the likely traversal tool.

## Safety boundary

Do not use the old global amdgpu_vm_info reader. It was the path associated with the fpga05 kernel fault. amdgpu_gem_info is also excluded from this protocol.

UMR uses debugfs interfaces to attach to the process VM and read page-table memory. This is a different path from the global VM-info listing, but it still touches driver debugfs and VRAM/GTT access. First verify the exact host driver supports the needed per-client interfaces. Do not attempt the page walk if those checks fail or if the admin asks us to stop.

## Stage 1: check tool and kernel support

Run on fpga05 from the repo root:

    uname -r
    modinfo -F version amdgpu
    modinfo -n amdgpu
    command -v umr || true
    if command -v umr >/dev/null 2>&1; then umr --version; fi
    apt-cache policy umr-amdgpu umr 2>/dev/null | head -40
    sudo find /sys/kernel/debug/dri /sys/kernel/debug/kfd -maxdepth 6 -type f \
      \( -name 'vm_pagetable_info' -o -name 'mqds' \) -print 2>/dev/null

The find command lists filenames only; it does not open or read them. vm_pagetable_info is a per-client file and may only exist while a DRM/KFD client is alive. Its absence on an idle GPU is inconclusive. The existing mqds path is queue metadata, not a page-table dump.

The server is known to run kernel 5.15 with an out-of-tree amdgpu module, so upstream UMR user-queue support cannot be assumed. UMR's documentation says the required debugfs support was added to the AMD Linux tree in late August 2025 and that older kernels often lack it. A vendor backport may still exist, which is why we check the actual module and live client paths.

If umr is absent and no package is available, stop here. Do not read the global VM-info files. We would then need a separately supplied UMR binary/source build and an admin-approved driver update/backport or kernel-side instrumentation if the client interfaces are missing. Root permission alone cannot add missing driver interfaces.

## Stage 2: check per-client files while one allocation is alive

Build and run the existing allocation helper as the normal GPU user, not under sudo:

    mkdir -p build
    /opt/rocm/bin/hipcc -O2 -std=c++17 src/tcc_gpuvm_hold.cpp -o build/tcc_gpuvm_hold
    ./build/tcc_gpuvm_hold 0 67108864 120

Keep it running. In a second terminal, list client filenames and copy the helper's READY pid=... device_ptr=... line:

    sudo find /sys/kernel/debug/dri -maxdepth 8 -type f \
      -name 'vm_pagetable_info' -print 2>/dev/null

Again, this lists filenames only. If a per-client file appears, it confirms that this driver exposes the likely root-page-table metadata endpoint. If it does not appear, that is stronger evidence of missing support, but inspect the relevant client directory and exact module behavior before concluding.

## Stage 3: enumerate UMR support without decoding memory

If UMR is installed or an available package is confirmed, record the device mapping and test whether UMR can enumerate KFD queues:

    sudo umr --enumerated
    sudo umr --instance <UMR_INSTANCE> --list-uq

Use the UMR instance that maps to the intended MI210 PCI BDF; UMR instance numbering is not guaranteed to equal HIP ordinal numbering. If --list-uq reports that client debugfs files or kernel support are missing, stop. Do not install or update the kernel driver as part of this step.

## Stage 4: one-allocation proof of concept

Only after Stage 3 succeeds, bind to the exact helper PID and print queue metadata:

    sudo umr --instance <UMR_INSTANCE> \
      --user-queue kfd,pid=<PID>,queue=0 --print-uq

Only if the selected process and queue are correct, make one read-only one-page decode:

    sudo umr --instance <UMR_INSTANCE> \
      --user-queue kfd,pid=<PID>,queue=0 \
      -vm 0@<GPUVA_FROM_READY_LINE> 1

This should show the page-table levels and leaf PTE/PBA. Do not add a sweep yet. First confirm the VA is the helper's allocation and the leaf mapping is valid.

## What to send back

Send the Stage 1 output. If Stage 2 and Stage 3 pass, also send the helper's READY line, the live vm_pagetable_info filename result, and the complete --list-uq / --print-uq / single-page decode output. Do not send unrelated global VM-info dumps.

## Sources

- UMR GPU memory access and VM decoding: https://umr.readthedocs.io/en/main/vm_decoding.html
- UMR user-queue support and kernel requirements: https://umr.readthedocs.io/en/main/user_queue.html
- Linux AMDGPU debugfs documentation: https://docs.kernel.org/gpu/amdgpu/debugfs.html
- AMDGPU per-client vm_pagetable_info patch discussion: https://lkml.iu.edu/2507.0/00126.html

## If the live file is still absent

First verify the helper completed HIP initialization and is sleeping in its hold interval. A process merely appearing in pgrep is not enough. While it is alive, check its state and device file descriptors:

    ps -o pid,ppid,stat,wchan:32,etime,cmd -p <PID>
    sudo ls -l /proc/<PID>/fd | grep -E '/dev/(kfd|dri/render)' || true
    sudo find /sys/kernel/debug/dri -maxdepth 5 -type d -print | sort | head -100

Do not read any amdgpu_vm_info or amdgpu_gem_info files. If the helper is in D state or never printed READY, stop and send the state output. If it printed READY and has an amdgpu render-node file descriptor but no vm_pagetable_info exists, the module source contains the handler but the live debugfs client entry is not being created or is attached at an unexpected path. At that point, collect the debugfs directory listing and the driver-source call site before attempting any UMR page walk.

## Interpretation when the helper is sleeping but no client directory exists

If the helper is in hrtimer_nanosleep after READY, its PID has /dev/kfd and render-node descriptors, CONFIG_DEBUG_FS is enabled, and no client-* directory or vm_pagetable_info file appears, the likely missing layer is generic DRM per-client debugfs registration. The amdgpu-specific handler may be present and called while its parent file->debugfs_client directory is not created by the kernel DRM core. The per-client DRM infrastructure was introduced as a separate DRM-core patch series and was queued for a much newer kernel line than this host's 5.15 base.

Read-only follow-up:

    sudo grep -R -n --include='*.h' --include='*.c' \
      -E 'drm_debugfs_clients_add|debugfs_client|client_id' \
      /usr/src/amdgpu-6.16.13-2341068.22.04 \
      /usr/src/linux-headers-$(uname -r) 2>/dev/null | head -100

Do not infer driver support from the amdgpu handler alone. If the matching DRM-core creation helper and field are absent from the running kernel's headers/source, UMR's per-client attach path likely needs a DRM-core backport as well. Do not rebuild or reload the shared GPU driver until this is established.

## Current fpga05 finding

The live helper PID 1327620 reached hrtimer_nanosleep and held /dev/kfd plus render-node descriptors. CONFIG_DEBUG_FS is enabled, the amdgpu DKMS source contains the vm_pagetable_info handler, and amdgpu_kms.c calls the initializer. Yet no DRM client-* directory, vm_pagetable_info, or mqd_info file appeared under /sys/kernel/debug/dri.

This points beyond the AMDGPU handler: the generic DRM per-client debugfs parent likely is not being created by the running 5.15 DRM core. The DRM-core client-id support was a separate patch series from the AMDGPU per-client page-table handler. Installing only the UMR userspace binary will not create that missing kernel interface.

## Important path check

Do not conclude that vm_pagetable_info is absent solely because it was not found below /sys/kernel/debug/dri. Linux debugfs_create_file creates an entry at the debugfs root when its parent dentry is NULL. If file->debugfs_client is NULL, the AMDGPU handler may therefore create /sys/kernel/debug/vm_pagetable_info. Check the full debugfs root while the helper is alive before diagnosing missing DRM-core support.

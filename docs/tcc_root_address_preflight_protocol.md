# TCC GPUVM page-table preflight

The previous debugfs preflight procedure is retired. Do not run the old script revision that reads `amdgpu_vm_info` or `amdgpu_gem_info`: reading `amdgpu_vm_info` on fpga05 was followed by an amdgpu NULL dereference in `amdgpu_bo_print_info`.

The safer investigation path is documented in [tcc_page_table_umr_plan.md](tcc_page_table_umr_plan.md). It first checks whether this host's out-of-tree driver exposes the per-client interfaces required by UMR. The first-stage commands inspect versions and debugfs filenames only; they do not read page-table contents.

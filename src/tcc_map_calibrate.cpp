#include <hip/hip_runtime.h>

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#define HIP_CHECK(call)                                                        \
  do {                                                                         \
    const hipError_t err = (call);                                              \
    if (err != hipSuccess) {                                                    \
      std::fprintf(stderr, "HIP error at %s:%d: %s\n", __FILE__, __LINE__,   \
                   hipGetErrorString(err));                                     \
      return 1;                                                                 \
    }                                                                          \
  } while (0)

struct Pattern {
  unsigned int launch_seq;
  bool read_input;
  size_t stride_bytes;
  size_t base_offset_bytes;
  size_t region_slot;
  size_t address_count;
};

constexpr unsigned int kThreads = 256;
constexpr unsigned int kBlocks = 256;
constexpr size_t kSlotBytes = 10ull * 1024 * 1024;
constexpr size_t kFootprintBytes = 8ull * 1024 * 1024;

__global__ void tcc_cal_read(const uint32_t *input, uint64_t *partial,
                             size_t base_offset_bytes, size_t stride_bytes,
                             size_t address_count) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  uint64_t value = 0;
  if (tid < address_count) {
    const size_t byte_offset = base_offset_bytes + tid * stride_bytes;
    value = input[byte_offset / sizeof(uint32_t)];
  }
  __shared__ uint64_t block_sum[kThreads];
  block_sum[threadIdx.x] = value;
  __syncthreads();
  for (unsigned int offset = kThreads / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) {
      block_sum[threadIdx.x] += block_sum[threadIdx.x + offset];
    }
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = block_sum[0];
}

__global__ void tcc_cal_control(uint64_t *partial, size_t address_count,
                                uint64_t salt) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  uint64_t value = 0;
  if (tid < address_count) {
    value = (static_cast<uint64_t>(tid) ^ salt) * 0x9e3779b97f4a7c15ull + 1;
  }
  __shared__ uint64_t block_sum[kThreads];
  block_sum[threadIdx.x] = value;
  __syncthreads();
  for (unsigned int offset = kThreads / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) {
      block_sum[threadIdx.x] += block_sum[threadIdx.x + offset];
    }
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = block_sum[0];
}

bool parse_size(const std::string &text, size_t *value) {
  std::string trimmed = text;
  while (!trimmed.empty() &&
         std::isspace(static_cast<unsigned char>(trimmed.back()))) {
    trimmed.pop_back();
  }
  char *end = nullptr;
  const unsigned long long parsed = std::strtoull(trimmed.c_str(), &end, 10);
  if (trimmed.empty() || end == trimmed.c_str() || *end != '\0') return false;
  *value = static_cast<size_t>(parsed);
  return true;
}

int main(int argc, char **argv) {
  if (argc != 3) {
    std::fprintf(stderr, "usage: %s <hip_device_index> <plan.csv>\n", argv[0]);
    return 2;
  }

  size_t parsed_device = 0;
  if (!parse_size(argv[1], &parsed_device) || parsed_device > 1024) {
    std::fprintf(stderr, "invalid HIP device index: %s\n", argv[1]);
    return 2;
  }
  const int device = static_cast<int>(parsed_device);

  std::ifstream plan_file(argv[2]);
  if (!plan_file) {
    std::fprintf(stderr, "cannot open plan file: %s\n", argv[2]);
    return 2;
  }

  std::vector<Pattern> patterns;
  std::string line;
  std::getline(plan_file, line);  // header
  while (std::getline(plan_file, line)) {
    if (line.empty()) continue;
    std::stringstream row(line);
    std::string field;
    std::vector<std::string> fields;
    while (std::getline(row, field, ',')) fields.push_back(field);
    if (fields.size() != 6 || (fields[1] != "read" && fields[1] != "control")) {
      std::fprintf(stderr, "invalid plan row: %s\n", line.c_str());
      return 2;
    }
    size_t seq = 0, stride = 0, base = 0, region_slot = 0, count = 0;
    if (!parse_size(fields[0], &seq) || !parse_size(fields[2], &stride) ||
        !parse_size(fields[3], &base) || !parse_size(fields[4], &region_slot) ||
        !parse_size(fields[5], &count) ||
        seq == 0 || stride < 128 || (stride % 128) != 0 ||
        (base % 128) != 0 || count == 0 || count > kBlocks * kThreads) {
      std::fprintf(stderr, "invalid numeric plan row: %s\n", line.c_str());
      return 2;
    }
    const size_t last = base + (count - 1) * stride;
    if (fields[1] == "read" && last + sizeof(uint32_t) > kSlotBytes) {
      std::fprintf(stderr, "pattern %zu exceeds its %zu-byte region\n", seq,
                   kSlotBytes);
      return 2;
    }
    patterns.push_back(Pattern{static_cast<unsigned int>(seq),
                               fields[1] == "read", stride, base, region_slot,
                               count});
  }
  if (patterns.empty()) {
    std::fprintf(stderr, "plan has no calibration patterns\n");
    return 2;
  }

  size_t max_region_slot = 0;
  for (const Pattern &pattern : patterns) {
    max_region_slot = std::max(max_region_slot, pattern.region_slot);
  }
  const size_t allocation_bytes = (max_region_slot + 1) * kSlotBytes;

  HIP_CHECK(hipSetDevice(device));

  size_t free_bytes = 0;
  size_t total_bytes = 0;
  HIP_CHECK(hipMemGetInfo(&free_bytes, &total_bytes));
  std::printf("device_memory_free_before_alloc=%zu total=%zu requested=%zu\n",
              free_bytes, total_bytes, allocation_bytes);
  if (free_bytes < allocation_bytes) {
    std::fprintf(stderr,
                 "insufficient free GPU memory: requested=%zu free=%zu\n",
                 allocation_bytes, free_bytes);
    return 2;
  }

  uint32_t *device_input = nullptr;
  uint64_t *device_partial = nullptr;
  HIP_CHECK(hipMalloc(&device_input, allocation_bytes));
  HIP_CHECK(hipMalloc(&device_partial, kBlocks * sizeof(uint64_t)));
  HIP_CHECK(hipMemset(device_input, 0x5a, allocation_bytes));

  std::printf("device=%d allocation_bytes=%zu footprint_bytes=%zu "
              "region_slot_bytes=%zu grid_blocks=%u threads_per_block=%u patterns=%zu "
              "device_input_ptr=%p\n",
              device, allocation_bytes, kFootprintBytes, kSlotBytes, kBlocks,
              kThreads, patterns.size(), static_cast<void *>(device_input));

  for (const Pattern &pattern : patterns) {
    std::printf("LAUNCH,%u,%s,%zu,%zu,%zu,%zu\n", pattern.launch_seq,
                pattern.read_input ? "read" : "control",
                pattern.stride_bytes, pattern.base_offset_bytes,
                pattern.region_slot, pattern.address_count);
    std::fflush(stdout);
    if (pattern.read_input) {
      hipLaunchKernelGGL(tcc_cal_read, dim3(kBlocks), dim3(kThreads), 0, 0,
                         device_input, device_partial,
                         pattern.region_slot * kSlotBytes + pattern.base_offset_bytes,
                         pattern.stride_bytes, pattern.address_count);
    } else {
      constexpr uint64_t salt = 0xd1b54a32d192ed03ull;
      hipLaunchKernelGGL(tcc_cal_control, dim3(kBlocks), dim3(kThreads), 0, 0,
                         device_partial, pattern.address_count, salt);
    }
    HIP_CHECK(hipGetLastError());
  }
  HIP_CHECK(hipDeviceSynchronize());

  std::vector<uint64_t> partial(kBlocks);
  HIP_CHECK(hipMemcpy(partial.data(), device_partial,
                      kBlocks * sizeof(uint64_t), hipMemcpyDeviceToHost));
  uint64_t checksum = 0;
  for (uint64_t value : partial) checksum ^= value;
  std::printf("status=complete launches=%zu checksum=%llu\n", patterns.size(),
              static_cast<unsigned long long>(checksum));

  HIP_CHECK(hipFree(device_partial));
  HIP_CHECK(hipFree(device_input));
  return 0;
}

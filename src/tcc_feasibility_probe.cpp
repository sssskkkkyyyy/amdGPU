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
  unsigned int pair_id;
  unsigned int buffer_id;
  bool read_input;
  size_t stride_bytes;
  size_t base_offset_bytes;
  size_t address_count;
  unsigned int repeat;
};

constexpr unsigned int kThreads = 256;
constexpr unsigned int kBlocks = 256;
constexpr size_t kAllocationBytes = 34ull * 1024 * 1024;
constexpr size_t kPointerAlignmentBytes = 2ull * 1024 * 1024;
constexpr size_t kRawAllocationBytes =
    kAllocationBytes + kPointerAlignmentBytes - 1;

__global__ void tcc_feas_probe(const uint32_t *input, uint64_t *partial,
                               size_t base_offset_bytes, size_t stride_bytes,
                               size_t address_count, bool read_input) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  uint64_t value = 0;
  if (tid < address_count) {
    const size_t byte_offset = base_offset_bytes + tid * stride_bytes;
    value = read_input ? input[byte_offset / sizeof(uint32_t)]
                       : byte_offset / sizeof(uint32_t);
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
  std::getline(plan_file, line);
  while (std::getline(plan_file, line)) {
    if (line.empty()) continue;
    std::stringstream row(line);
    std::string field;
    std::vector<std::string> fields;
    while (std::getline(row, field, ',')) fields.push_back(field);
    if (fields.size() != 8 || (fields[3] != "read" && fields[3] != "control")) {
      std::fprintf(stderr, "invalid plan row: %s\n", line.c_str());
      return 2;
    }
    size_t seq = 0, pair = 0, buffer = 0, stride = 0, base = 0, count = 0,
           repeat = 0;
    const bool parsed = parse_size(fields[0], &seq) && parse_size(fields[1], &pair) &&
                        parse_size(fields[2], &buffer) && parse_size(fields[4], &stride) &&
                        parse_size(fields[5], &base) && parse_size(fields[6], &count) &&
                        parse_size(fields[7], &repeat);
    const bool valid_stride =
        (stride == 0 && count == kBlocks * kThreads) ||
        (stride >= 128 && (stride % 128) == 0);
    if (!parsed || seq == 0 || pair == 0 || buffer > 1 || !valid_stride ||
        (base % alignof(uint32_t)) != 0 || count == 0 ||
        count > kBlocks * kThreads || repeat == 0) {
      std::fprintf(stderr,
                   "invalid numeric plan row (base offset must be %zu-byte aligned): %s\n",
                   alignof(uint32_t), line.c_str());
      return 2;
    }
    const size_t last = base + (count - 1) * stride;
    if (fields[3] == "read" && last + sizeof(uint32_t) > kAllocationBytes) {
      std::fprintf(stderr, "pattern %zu exceeds its %zu-byte allocation\n", seq,
                   kAllocationBytes);
      return 2;
    }
    patterns.push_back(Pattern{static_cast<unsigned int>(seq),
                               static_cast<unsigned int>(pair),
                               static_cast<unsigned int>(buffer),
                               fields[3] == "read", stride, base, count,
                               static_cast<unsigned int>(repeat)});
  }
  if (patterns.empty()) {
    std::fprintf(stderr, "plan has no feasibility patterns\n");
    return 2;
  }

  HIP_CHECK(hipSetDevice(device));
  size_t free_bytes = 0;
  size_t total_bytes = 0;
  HIP_CHECK(hipMemGetInfo(&free_bytes, &total_bytes));
  constexpr size_t kRequestedBytes =
      2 * kRawAllocationBytes + kBlocks * sizeof(uint64_t);
  std::printf("device_memory_free_before_alloc=%zu total=%zu requested=%zu\n",
              free_bytes, total_bytes, kRequestedBytes);
  if (free_bytes < kRequestedBytes) {
    std::fprintf(stderr, "insufficient free GPU memory: requested=%zu free=%zu\n",
                 kRequestedBytes, free_bytes);
    return 2;
  }

  uint8_t *raw_input[2] = {nullptr, nullptr};
  uint32_t *input[2] = {nullptr, nullptr};
  uint64_t *partial = nullptr;
  HIP_CHECK(hipMalloc(&raw_input[0], kRawAllocationBytes));
  HIP_CHECK(hipMalloc(&raw_input[1], kRawAllocationBytes));
  for (unsigned int i = 0; i < 2; ++i) {
    const std::uintptr_t raw_address =
        reinterpret_cast<std::uintptr_t>(raw_input[i]);
    const std::uintptr_t aligned_address =
        (raw_address + kPointerAlignmentBytes - 1) &
        ~(static_cast<std::uintptr_t>(kPointerAlignmentBytes) - 1);
    input[i] = reinterpret_cast<uint32_t *>(aligned_address);
  }
  HIP_CHECK(hipMalloc(&partial, kBlocks * sizeof(uint64_t)));
  HIP_CHECK(hipMemset(input[0], 0x5a, kAllocationBytes));
  HIP_CHECK(hipMemset(input[1], 0xa5, kAllocationBytes));

  std::printf("device=%d allocation_bytes_each=%zu pointer_alignment_bytes=%zu "
              "raw_allocation_bytes_each=%zu paired_conditions=%zu "
              "device_input_a_ptr=%p device_input_b_ptr=%p\n",
              device, kAllocationBytes, kPointerAlignmentBytes,
              kRawAllocationBytes, patterns.size() / 2,
              static_cast<void *>(input[0]), static_cast<void *>(input[1]));

  for (const Pattern &pattern : patterns) {
    std::printf("LAUNCH,%u,%u,%u,%s,%zu,%zu,%zu,%u\n", pattern.launch_seq,
                pattern.pair_id, pattern.buffer_id,
                pattern.read_input ? "read" : "control", pattern.stride_bytes,
                pattern.base_offset_bytes, pattern.address_count, pattern.repeat);
    std::fflush(stdout);
    hipLaunchKernelGGL(
        tcc_feas_probe, dim3(kBlocks), dim3(kThreads), 0, 0,
        input[pattern.buffer_id], partial, pattern.base_offset_bytes,
        pattern.stride_bytes, pattern.address_count, pattern.read_input);
    HIP_CHECK(hipGetLastError());
  }
  HIP_CHECK(hipDeviceSynchronize());

  std::vector<uint64_t> host_partial(kBlocks);
  HIP_CHECK(hipMemcpy(host_partial.data(), partial,
                      kBlocks * sizeof(uint64_t), hipMemcpyDeviceToHost));
  uint64_t checksum = 0;
  for (uint64_t value : host_partial) checksum ^= value;
  std::printf("status=complete launches=%zu checksum=%llu\n", patterns.size(),
              static_cast<unsigned long long>(checksum));

  HIP_CHECK(hipFree(partial));
  HIP_CHECK(hipFree(raw_input[1]));
  HIP_CHECK(hipFree(raw_input[0]));
  return 0;
}

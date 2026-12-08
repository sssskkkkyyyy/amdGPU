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
      std::fprintf(stderr, "HIP error at %s:%d: %s\n", __FILE__, __LINE__,     \
                   hipGetErrorString(err));                                     \
      return 1;                                                                 \
    }                                                                          \
  } while (0)

struct Pattern {
  unsigned int launch_seq;
  size_t stride_bytes;
  size_t base_offset_bytes;
  size_t address_count;
};

__global__ void tcc_map_read_pattern(const uint32_t *input, uint64_t *partial,
                                     size_t base_offset_bytes,
                                     size_t stride_bytes, size_t address_count) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const size_t total_threads = static_cast<size_t>(gridDim.x) * blockDim.x;
  uint64_t sum = 0;

  for (size_t i = tid; i < address_count; i += total_threads) {
    const size_t byte_offset = base_offset_bytes + i * stride_bytes;
    sum += input[byte_offset / sizeof(uint32_t)];
  }

  __shared__ uint64_t block_sum[256];
  block_sum[threadIdx.x] = sum;
  __syncthreads();

  for (unsigned int offset = blockDim.x / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) {
      block_sum[threadIdx.x] += block_sum[threadIdx.x + offset];
    }
    __syncthreads();
  }

  if (threadIdx.x == 0) {
    partial[blockIdx.x] = block_sum[0];
  }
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
    if (fields.size() != 4) {
      std::fprintf(stderr, "invalid plan row: %s\n", line.c_str());
      return 2;
    }
    size_t seq = 0, stride = 0, base = 0, count = 0;
    if (!parse_size(fields[0], &seq) || !parse_size(fields[1], &stride) ||
        !parse_size(fields[2], &base) || !parse_size(fields[3], &count) ||
        seq == 0 || stride < 128 || (stride % 128) != 0 || (base % 128) != 0 ||
        count == 0) {
      std::fprintf(stderr, "invalid numeric plan row: %s\n", line.c_str());
      return 2;
    }
    patterns.push_back(Pattern{static_cast<unsigned int>(seq), stride, base, count});
  }
  if (patterns.empty()) {
    std::fprintf(stderr, "plan has no access patterns\n");
    return 2;
  }

  constexpr size_t kBufferBytes = 256ull * 1024 * 1024;
  constexpr unsigned int kThreads = 256;
  size_t max_blocks = 0;
  for (const Pattern &pattern : patterns) {
    const size_t last = pattern.base_offset_bytes +
                        (pattern.address_count - 1) * pattern.stride_bytes;
    if (last + sizeof(uint32_t) > kBufferBytes) {
      std::fprintf(stderr, "pattern %u exceeds the %zu-byte allocation\n",
                   pattern.launch_seq, kBufferBytes);
      return 2;
    }
    max_blocks = std::max(max_blocks,
                          (pattern.address_count + kThreads - 1) / kThreads);
  }

  HIP_CHECK(hipSetDevice(device));

  uint32_t *device_input = nullptr;
  uint64_t *device_partial = nullptr;
  HIP_CHECK(hipMalloc(&device_input, kBufferBytes));
  HIP_CHECK(hipMalloc(&device_partial, max_blocks * sizeof(uint64_t)));

  std::vector<uint32_t> host_input(kBufferBytes / sizeof(uint32_t));
  for (size_t i = 0; i < host_input.size(); ++i) {
    host_input[i] = static_cast<uint32_t>((i * 2654435761u) & 0xffffu);
  }
  HIP_CHECK(hipMemcpy(device_input, host_input.data(), kBufferBytes,
                      hipMemcpyHostToDevice));
  host_input.clear();
  host_input.shrink_to_fit();

  std::printf("device=%d allocation_bytes=%zu address_patterns=%zu "
              "device_input_ptr=%p\n",
              device, kBufferBytes, patterns.size(),
              static_cast<void *>(device_input));

  for (const Pattern &pattern : patterns) {
    const unsigned int blocks = static_cast<unsigned int>(
        (pattern.address_count + kThreads - 1) / kThreads);
    std::printf("LAUNCH,%u,%zu,%zu,%zu\n", pattern.launch_seq,
                pattern.stride_bytes, pattern.base_offset_bytes,
                pattern.address_count);
    std::fflush(stdout);
    hipLaunchKernelGGL(tcc_map_read_pattern, dim3(blocks), dim3(kThreads), 0, 0,
                       device_input, device_partial, pattern.base_offset_bytes,
                       pattern.stride_bytes, pattern.address_count);
    HIP_CHECK(hipGetLastError());
  }
  HIP_CHECK(hipDeviceSynchronize());

  std::vector<uint64_t> partial(max_blocks);
  HIP_CHECK(hipMemcpy(partial.data(), device_partial,
                      max_blocks * sizeof(uint64_t), hipMemcpyDeviceToHost));
  uint64_t checksum = 0;
  for (uint64_t value : partial) checksum += value;
  std::printf("status=complete launches=%zu checksum=%llu\n", patterns.size(),
              static_cast<unsigned long long>(checksum));

  HIP_CHECK(hipFree(device_partial));
  HIP_CHECK(hipFree(device_input));
  return 0;
}

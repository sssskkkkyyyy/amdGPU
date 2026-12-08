#include <hip/hip_runtime.h>

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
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

__global__ void read_working_set(const uint32_t *input, uint64_t *partial,
                                 size_t elements, int passes) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const size_t stride = static_cast<size_t>(gridDim.x) * blockDim.x;
  uint64_t sum = 0;

  for (int pass = 0; pass < passes; ++pass) {
    for (size_t i = tid; i < elements; i += stride) {
      sum += input[i];
    }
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

int main(int argc, char **argv) {
  int device = 0;
  if (argc > 1) {
    char *end = nullptr;
    const long parsed = std::strtol(argv[1], &end, 10);
    if (end == argv[1] || *end != '\0' || parsed < 0 || parsed > 1024) {
      std::fprintf(stderr, "usage: %s [hip_device_index]\n", argv[0]);
      return 2;
    }
    device = static_cast<int>(parsed);
  }

  HIP_CHECK(hipSetDevice(device));

  constexpr size_t kBytes = 64ull * 1024 * 1024;
  constexpr int kPasses = 4;
  constexpr unsigned int kThreads = 256;
  const size_t elements = kBytes / sizeof(uint32_t);
  const unsigned int blocks = static_cast<unsigned int>(
      std::min<size_t>((elements + kThreads - 1) / kThreads, 4096));

  std::vector<uint32_t> host(elements);
  for (size_t i = 0; i < elements; ++i) {
    host[i] = static_cast<uint32_t>((i * 2654435761u) & 0xffffu);
  }

  uint32_t *device_input = nullptr;
  uint64_t *device_partial = nullptr;
  HIP_CHECK(hipMalloc(&device_input, kBytes));
  HIP_CHECK(hipMalloc(&device_partial, blocks * sizeof(uint64_t)));
  HIP_CHECK(hipMemcpy(device_input, host.data(), kBytes, hipMemcpyHostToDevice));
  HIP_CHECK(hipMemset(device_partial, 0, blocks * sizeof(uint64_t)));

  for (int iteration = 0; iteration < 3; ++iteration) {
    hipLaunchKernelGGL(read_working_set, dim3(blocks), dim3(kThreads), 0, 0,
                       device_input, device_partial, elements, kPasses);
    HIP_CHECK(hipGetLastError());
  }
  HIP_CHECK(hipDeviceSynchronize());

  std::vector<uint64_t> partial(blocks);
  HIP_CHECK(hipMemcpy(partial.data(), device_partial,
                      blocks * sizeof(uint64_t), hipMemcpyDeviceToHost));
  uint64_t checksum = 0;
  for (uint64_t value : partial) {
    checksum += value;
  }

  std::printf("status=complete device=%d bytes=%zu passes=%d dispatches=3 "
              "checksum=%llu\n",
              device, kBytes, kPasses,
              static_cast<unsigned long long>(checksum));

  HIP_CHECK(hipFree(device_partial));
  HIP_CHECK(hipFree(device_input));
  return 0;
}

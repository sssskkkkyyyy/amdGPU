#include <hip/hip_runtime.h>

#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <thread>
#include <unistd.h>

int main(int argc, char **argv) {
  if (argc != 4) {
    std::fprintf(stderr, "usage: %s device bytes hold_seconds\n", argv[0]);
    return 2;
  }

  char *end = nullptr;
  long device = std::strtol(argv[1], &end, 10);
  if (end == argv[1] || *end || device < 0) return 2;
  unsigned long long bytes = std::strtoull(argv[2], &end, 10);
  if (end == argv[2] || *end || bytes == 0) return 2;
  long hold_seconds = std::strtol(argv[3], &end, 10);
  if (end == argv[3] || *end || hold_seconds < 1 || hold_seconds > 300) return 2;

  hipError_t status = hipSetDevice(static_cast<int>(device));
  if (status != hipSuccess) {
    std::fprintf(stderr, "hipSetDevice failed: %s\n", hipGetErrorString(status));
    return 1;
  }

  void *buffer = nullptr;
  status = hipMalloc(&buffer, static_cast<size_t>(bytes));
  if (status != hipSuccess) {
    std::fprintf(stderr, "hipMalloc failed: %s\n", hipGetErrorString(status));
    return 1;
  }
  status = hipMemset(buffer, 0x5a, static_cast<size_t>(bytes));
  if (status == hipSuccess) status = hipDeviceSynchronize();
  if (status != hipSuccess) {
    std::fprintf(stderr, "allocation touch failed: %s\n", hipGetErrorString(status));
    hipFree(buffer);
    return 1;
  }

  std::printf("READY pid=%ld device=%ld device_ptr=%p bytes=%llu hold_seconds=%ld\n",
              static_cast<long>(getpid()), device, buffer, bytes, hold_seconds);
  std::fflush(stdout);
  std::this_thread::sleep_for(std::chrono::seconds(hold_seconds));

  status = hipFree(buffer);
  if (status != hipSuccess) {
    std::fprintf(stderr, "hipFree failed: %s\n", hipGetErrorString(status));
    return 1;
  }
  return 0;
}

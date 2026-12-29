#include <hip/hip_runtime.h>

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr int kThreads = 256;
constexpr size_t kFloatElements = 1u << 24;   // 64 MiB of floats
constexpr size_t kAtomicElements = 1u << 22;  // 16 MiB of uint32 inputs

struct Slot {
  std::string label;
  double seconds = 0.0;
};

bool hip_ok(hipError_t status, const char* what) {
  if (status == hipSuccess) return true;
  std::fprintf(stderr, "ERROR: %s: %s\n", what, hipGetErrorString(status));
  return false;
}

double epoch_seconds() {
  return static_cast<double>(
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::system_clock::now().time_since_epoch()).count()) / 1e9;
}

void wait_until(double epoch) {
  std::this_thread::sleep_until(std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(epoch))));
}

bool read_schedule(const std::string& path, std::vector<Slot>& slots) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);
  while (std::getline(input, line)) {
    std::stringstream row(line);
    std::string index, label, seconds;
    if (!std::getline(row, index, ',') || !std::getline(row, label, ',') ||
        !std::getline(row, seconds, ','))
      continue;
    if (label != "active" && label != "idle") return false;
    slots.push_back({label, std::atof(seconds.c_str())});
  }
  return !slots.empty();
}

double wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double start = 0.0;
    if (input >> start) return start;
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
}

__global__ void read_sum_kernel(const float* input, float* partial, size_t n) {
  float sum = 0.0f;
  const size_t stride = static_cast<size_t>(gridDim.x) * blockDim.x;
  for (size_t i = blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride)
    sum += input[i];
  __shared__ float scratch[kThreads];
  scratch[threadIdx.x] = sum;
  __syncthreads();
  for (int offset = kThreads / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) scratch[threadIdx.x] += scratch[threadIdx.x + offset];
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = scratch[0];
}

__global__ void write_kernel(float* output, size_t n, float value) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) output[i] = value;
}

__global__ void copy_kernel(const float* input, float* output, size_t n) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) output[i] = input[i];
}

__global__ void fill_random_u32_kernel(uint32_t* output, size_t n, uint32_t seed) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i >= n) return;
  uint32_t x = static_cast<uint32_t>(i) * 1664525u + seed;
  x ^= x << 13;
  x ^= x >> 17;
  x ^= x << 5;
  output[i] = x;
}

__global__ void histogram_kernel(const uint32_t* data, uint32_t* bins, size_t n) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) atomicAdd(&bins[data[i] & 255u], 1u);
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 7) {
    std::fprintf(stderr,
                 "usage: %s DEVICE SCHEDULE.csv START_FILE READY_FILE VICTIM.csv MODE\n",
                 argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string schedule_path = argv[2];
  const std::string start_path = argv[3];
  const std::string ready_path = argv[4];
  const std::string log_path = argv[5];
  const std::string mode = argv[6];
  if (device < 0 || mode != "mixed") {
    std::fprintf(stderr, "ERROR: invalid device or mode (expected mixed)\n");
    return 2;
  }
  std::vector<Slot> slots;
  if (!read_schedule(schedule_path, slots)) {
    std::fprintf(stderr, "ERROR: could not read schedule %s\n", schedule_path.c_str());
    return 2;
  }
  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;

  float* read_buffer = nullptr;
  float* write_buffer = nullptr;
  float* partial = nullptr;
  uint32_t* hist_input = nullptr;
  uint32_t* hist_bins = nullptr;
  const size_t float_bytes = kFloatElements * sizeof(float);
  const size_t atomic_bytes = kAtomicElements * sizeof(uint32_t);
  if (!hip_ok(hipMalloc(&read_buffer, float_bytes), "hipMalloc read") ||
      !hip_ok(hipMalloc(&write_buffer, float_bytes), "hipMalloc write") ||
      !hip_ok(hipMalloc(&partial, 1024 * sizeof(float)), "hipMalloc partial") ||
      !hip_ok(hipMalloc(&hist_input, atomic_bytes), "hipMalloc hist input") ||
      !hip_ok(hipMalloc(&hist_bins, 256 * sizeof(uint32_t)), "hipMalloc hist bins")) {
    return 4;
  }
  if (!hip_ok(hipMemset(read_buffer, 0, float_bytes), "clear read") ||
      !hip_ok(hipMemset(write_buffer, 0, float_bytes), "clear write") ||
      !hip_ok(hipMemset(hist_bins, 0, 256 * sizeof(uint32_t)), "clear bins")) {
    return 4;
  }
  hipLaunchKernelGGL(fill_random_u32_kernel,
                     dim3((kAtomicElements + kThreads - 1) / kThreads), dim3(kThreads),
                     0, 0, hist_input, kAtomicElements, 12345u);
  if (!hip_ok(hipGetLastError(), "launch fill") ||
      !hip_ok(hipDeviceSynchronize(), "sync fill")) return 4;

  auto launch_once = [&](bool warmup) -> bool {
    hipLaunchKernelGGL(read_sum_kernel, dim3(1024), dim3(kThreads), 0, 0,
                       read_buffer, partial, kFloatElements);
    if (!hip_ok(hipGetLastError(), "launch read") ||
        !hip_ok(hipDeviceSynchronize(), "sync read")) return false;
    hipLaunchKernelGGL(write_kernel, dim3((kFloatElements + kThreads - 1) / kThreads),
                       dim3(kThreads), 0, 0, write_buffer, kFloatElements,
                       warmup ? 0.0f : 1.0f);
    if (!hip_ok(hipGetLastError(), "launch write") ||
        !hip_ok(hipDeviceSynchronize(), "sync write")) return false;
    hipLaunchKernelGGL(copy_kernel, dim3((kFloatElements + kThreads - 1) / kThreads),
                       dim3(kThreads), 0, 0, read_buffer, write_buffer, kFloatElements);
    if (!hip_ok(hipGetLastError(), "launch copy") ||
        !hip_ok(hipDeviceSynchronize(), "sync copy")) return false;
    hipLaunchKernelGGL(histogram_kernel, dim3((kAtomicElements + kThreads - 1) / kThreads),
                       dim3(kThreads), 0, 0, hist_input, hist_bins, kAtomicElements);
    return hip_ok(hipGetLastError(), "launch histogram") &&
           hip_ok(hipDeviceSynchronize(), "sync histogram");
  };
  // Warm up before signalling ready. The monitor has not started its labelled
  // window yet; this only removes module/allocation startup from the trace.
  if (!launch_once(true) || !launch_once(true)) return 5;

  std::ofstream ready(ready_path);
  ready << "ready\n";
  ready.close();
  const double start_epoch = wait_for_start_file(start_path);
  std::ofstream log(log_path);
  log << "slot,label,seconds,begin_epoch_ns,end_epoch_ns,read_dispatches,"
         "write_dispatches,copy_dispatches,atomic_dispatches\n";
  double slot_begin = start_epoch;
  std::uint64_t read_dispatches = 0, write_dispatches = 0, copy_dispatches = 0,
                atomic_dispatches = 0;
  for (std::size_t index = 0; index < slots.size(); ++index) {
    const Slot& slot = slots[index];
    const double slot_end = slot_begin + slot.seconds;
    if (slot_begin > epoch_seconds()) wait_until(slot_begin);
    std::uint64_t before_read = read_dispatches, before_write = write_dispatches;
    std::uint64_t before_copy = copy_dispatches, before_atomic = atomic_dispatches;
    if (slot.label == "active") {
      while (epoch_seconds() < slot_end) {
        if (!launch_once(false)) return 6;
        ++read_dispatches;
        ++write_dispatches;
        ++copy_dispatches;
        ++atomic_dispatches;
      }
    } else {
      if (slot_end > epoch_seconds()) wait_until(slot_end);
    }
    log << index << ',' << slot.label << ',' << slot.seconds << ','
        << static_cast<std::int64_t>(slot_begin * 1e9) << ','
        << static_cast<std::int64_t>(slot_end * 1e9) << ','
        << (read_dispatches - before_read) << ','
        << (write_dispatches - before_write) << ','
        << (copy_dispatches - before_copy) << ','
        << (atomic_dispatches - before_atomic) << '\n';
    log.flush();
    slot_begin = slot_end;
  }
  hipFree(hist_bins);
  hipFree(hist_input);
  hipFree(partial);
  hipFree(write_buffer);
  hipFree(read_buffer);
  std::fprintf(stderr,
               "status=complete mode=%s slots=%zu read=%llu write=%llu copy=%llu atomic=%llu\n",
               mode.c_str(), slots.size(),
               static_cast<unsigned long long>(read_dispatches),
               static_cast<unsigned long long>(write_dispatches),
               static_cast<unsigned long long>(copy_dispatches),
               static_cast<unsigned long long>(atomic_dispatches));
  return 0;
}

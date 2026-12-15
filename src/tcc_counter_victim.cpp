#include <hip/hip_runtime.h>

#include <algorithm>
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

__global__ void read_working_set(const volatile uint32_t* input, uint64_t* partial,
                                 size_t elements, int passes, int pattern) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const size_t stride = static_cast<size_t>(gridDim.x) * blockDim.x;
  uint64_t sum = 0;
  // At 1 MiB, there is exactly one input word per thread. Use one common
  // instruction path for both labels as a pattern negative control.
  if (elements == (1u << 18)) {
    for (int pass = 0; pass < passes; ++pass) sum += input[tid];
  } else if (pattern == 0) {
    for (int pass = 0; pass < passes; ++pass)
      for (size_t i = tid; i < elements; i += stride) sum += input[i];
  } else {
    for (size_t i = tid; i < elements; i += stride)
      for (int pass = 0; pass < passes; ++pass) sum += input[i];
  }
  __shared__ uint64_t block_sum[256];
  block_sum[threadIdx.x] = sum;
  __syncthreads();
  for (unsigned int offset = blockDim.x / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) block_sum[threadIdx.x] += block_sum[threadIdx.x + offset];
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = block_sum[0];
}

struct Slot {
  std::string label;
  double seconds = 0.0;
};

bool hip_ok(hipError_t status, const char* what) {
  if (status == hipSuccess) return true;
  std::fprintf(stderr, "ERROR: %s: %s\n", what, hipGetErrorString(status));
  return false;
}

int64_t epoch_ns() {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void wait_until(double epoch_seconds) {
  const auto target = std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(epoch_seconds)));
  std::this_thread::sleep_until(target);
}

bool read_schedule(const std::string& path, std::vector<Slot>& slots) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);  // header
  while (std::getline(input, line)) {
    std::stringstream row(line);
    std::string index, label, seconds;
    if (!std::getline(row, index, ',') || !std::getline(row, label, ',') ||
        !std::getline(row, seconds, ','))
      continue;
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

}  // namespace

int main(int argc, char** argv) {
  if (argc < 7 || argc > 10) {
    std::fprintf(stderr,
                 "usage: %s DEVICE MODE SCHEDULE.csv START_FILE READY_FILE LOG.csv "
                 "[WORKING_SET_BYTES] [DISPATCHES_PER_ACTIVE_SLOT] "
                 "[GPU_EVENT_SAMPLE_STRIDE]\n",
                 argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string mode = argv[2];  // read_t, read_s, pattern_mix, or sham
  const std::string schedule_path = argv[3];
  const std::string start_path = argv[4];
  const std::string ready_path = argv[5];
  const std::string log_path = argv[6];
  if (device < 0 || (mode != "read_t" && mode != "read_s" &&
                     mode != "pattern_mix" && mode != "sham")) {
    std::fprintf(stderr, "ERROR: invalid device or mode\n");
    return 2;
  }
  std::vector<Slot> slots;
  if (!read_schedule(schedule_path, slots)) {
    std::fprintf(stderr, "ERROR: cannot read schedule: %s\n", schedule_path.c_str());
    return 2;
  }

  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;
  const size_t kBytes = argc >= 8 ? std::stoull(argv[7]) : 64ull * 1024 * 1024;
  const uint64_t dispatch_limit = argc >= 9 ? std::stoull(argv[8]) : 0;
  const uint64_t gpu_event_sample_stride = argc >= 10 ? std::stoull(argv[9]) : 0;
  if (mode == "pattern_mix" && dispatch_limit == 0) {
    std::fprintf(stderr,
                 "ERROR: pattern_mix requires a fixed nonzero dispatch count per slot\n");
    return 2;
  }
  if (kBytes < (1ull << 20) || kBytes > (64ull << 20) ||
      (kBytes & (kBytes - 1))) return 2;
  constexpr unsigned int kThreads = 256;
  constexpr int kPasses = 4;
  const size_t elements = kBytes / sizeof(uint32_t);
  const unsigned int blocks = static_cast<unsigned int>(
      std::min<size_t>((elements + kThreads - 1) / kThreads, 4096));
  uint32_t* device_input = nullptr;
  uint64_t* device_partial = nullptr;
  if (!hip_ok(hipMalloc(&device_input, kBytes), "hipMalloc input") ||
      !hip_ok(hipMalloc(&device_partial, blocks * sizeof(uint64_t)),
              "hipMalloc partial") ||
      !hip_ok(hipMemset(device_input, 1, kBytes), "hipMemset input") ||
      !hip_ok(hipMemset(device_partial, 0, blocks * sizeof(uint64_t)),
              "hipMemset partial") ||
      !hip_ok(hipDeviceSynchronize(), "pre-run synchronize"))
    return 3;

  hipEvent_t gpu_event_start{};
  hipEvent_t gpu_event_stop{};
  if (gpu_event_sample_stride > 0) {
    if (!hip_ok(hipEventCreate(&gpu_event_start), "create GPU timing start event"))
      return 3;
    if (!hip_ok(hipEventCreate(&gpu_event_stop), "create GPU timing stop event")) {
      hipEventDestroy(gpu_event_start);
      return 3;
    }
  }

  std::ofstream ready(ready_path);
  ready << "ready\n";
  ready.close();
  const double start_epoch = wait_for_start_file(start_path);
  wait_until(start_epoch);
  double slot_start = start_epoch;

  std::ofstream log(log_path, std::ios::out | std::ios::trunc);
  if (!log) {
    std::fprintf(stderr, "ERROR: cannot open victim log\n");
    return 4;
  }
  log << "slot,label,mode,begin_epoch_ns,end_epoch_ns,kernel_dispatches,"
         "host_work_elapsed_us,gpu_event_sample_count,gpu_event_elapsed_us,"
         "access_pattern\n";
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double slot_end = slot_start + slot.seconds;
    wait_until(slot_start);
    const int64_t begin_ns = epoch_ns();
    uint64_t dispatches = 0;
    double host_work_elapsed_us = 0.0;
    uint64_t gpu_event_sample_count = 0;
    double gpu_event_elapsed_us = 0.0;
    std::string access_pattern = mode;
    if (mode == "pattern_mix") {
      if (slot.label == "bit0") {
        access_pattern = "read_t";
      } else if (slot.label == "bit1") {
        access_pattern = "read_s";
      } else {
        std::fprintf(stderr,
                     "ERROR: pattern_mix schedule labels must be bit0 or bit1; got %s\n",
                     slot.label.c_str());
        return 4;
      }
    }
    const bool run_work = mode == "pattern_mix" ||
                          (mode != "sham" && slot.label == "active");
    if (run_work) {
      const auto work_begin = std::chrono::steady_clock::now();
      do {
        const bool sample_gpu_event =
            gpu_event_sample_stride > 0 &&
            (dispatches + 1) % gpu_event_sample_stride == 0;
        if (sample_gpu_event &&
            !hip_ok(hipEventRecord(gpu_event_start, 0), "record GPU timing start"))
          return 5;
        hipLaunchKernelGGL(read_working_set, dim3(blocks), dim3(kThreads), 0, 0,
                           device_input, device_partial, elements, kPasses,
                           access_pattern == "read_s" ? 0 : 1);
        if (sample_gpu_event &&
            !hip_ok(hipEventRecord(gpu_event_stop, 0), "record GPU timing stop"))
          return 5;
        if (!hip_ok(hipGetLastError(), "launch read_working_set") ||
            !hip_ok(hipDeviceSynchronize(), "synchronize read_working_set"))
          return 5;
        if (sample_gpu_event) {
          float elapsed_ms = 0.0f;
          if (!hip_ok(hipEventElapsedTime(&elapsed_ms, gpu_event_start,
                                          gpu_event_stop),
                      "read GPU event elapsed time"))
            return 5;
          gpu_event_elapsed_us += static_cast<double>(elapsed_ms) * 1000.0;
          ++gpu_event_sample_count;
        }
        ++dispatches;
      } while (std::chrono::duration<double>(
                   std::chrono::system_clock::now().time_since_epoch()).count() <
                   slot_end &&
               (dispatch_limit == 0 || dispatches < dispatch_limit));
      const double finish_seconds = std::chrono::duration<double>(
          std::chrono::system_clock::now().time_since_epoch()).count();
      if (dispatch_limit > 0 &&
          (dispatches != dispatch_limit || finish_seconds > slot_end)) {
        std::fprintf(stderr,
                     "ERROR: fixed dispatch target missed at slot %zu: got %llu/%llu\n",
                     slot_index, static_cast<unsigned long long>(dispatches),
                     static_cast<unsigned long long>(dispatch_limit));
        return 6;
      }
      host_work_elapsed_us = std::chrono::duration<double, std::micro>(
          std::chrono::steady_clock::now() - work_begin).count();
      wait_until(slot_end);
    } else {
      wait_until(slot_end);
    }
    const int64_t end_ns = epoch_ns();
    log << slot_index << ',' << slot.label << ',' << mode << ',' << begin_ns << ','
        << end_ns << ',' << dispatches << ',' << host_work_elapsed_us << ','
        << gpu_event_sample_count << ',' << gpu_event_elapsed_us << ','
        << access_pattern << '\n';
    log.flush();
    slot_start = slot_end;
  }
  hip_ok(hipDeviceSynchronize(), "final synchronize");
  if (gpu_event_start)
    hip_ok(hipEventDestroy(gpu_event_start), "destroy GPU timing start event");
  if (gpu_event_stop)
    hip_ok(hipEventDestroy(gpu_event_stop), "destroy GPU timing stop event");
  hipFree(device_partial);
  hipFree(device_input);
  std::fprintf(stderr, "status=complete mode=%s slots=%zu\n", mode.c_str(),
               slots.size());
  return 0;
}

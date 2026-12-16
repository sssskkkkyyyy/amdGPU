#include <hip/hip_runtime.h>

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr unsigned int kThreads = 256;
constexpr unsigned int kWordOffsetLane0 = 0;
constexpr unsigned int kWordOffsetLane1 = 256 / sizeof(uint32_t);
constexpr double kMaximumAllowedLatenessUs = 5000.0;

struct Slot {
  std::string symbol;
  double seconds = 0.0;
};

__global__ void atomic_one(uint32_t* base, unsigned int word_offset,
                           unsigned int operations) {
  const unsigned int index = blockIdx.x * blockDim.x + threadIdx.x;
  if (index < operations) atomicAdd(base + word_offset, 1u);
}

__global__ void atomic_two_lanes(uint32_t* base, unsigned int operations) {
  const unsigned int index = blockIdx.x * blockDim.x + threadIdx.x;
  if (index < operations) {
    const unsigned int word = (index & 1u) ? kWordOffsetLane1 : kWordOffsetLane0;
    atomicAdd(base + word, 1u);
  }
}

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

double epoch_seconds() {
  return std::chrono::duration<double>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void wait_until(double epoch_seconds_value) {
  const auto target = std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(epoch_seconds_value)));
  std::this_thread::sleep_until(target);
}

bool read_schedule(const std::string& path, std::vector<Slot>& slots) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);
  while (std::getline(input, line)) {
    const auto first = line.find(',');
    const auto second = first == std::string::npos
                            ? std::string::npos
                            : line.find(',', first + 1);
    if (first == std::string::npos || second == std::string::npos) continue;
    const std::string symbol = line.substr(first + 1, second - first - 1);
    const double seconds = std::atof(line.substr(second + 1).c_str());
    if (symbol.size() != 2 || (symbol[0] != '0' && symbol[0] != '1') ||
        (symbol[1] != '0' && symbol[1] != '1') || seconds <= 0.0)
      return false;
    slots.push_back({symbol, seconds});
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
  if (argc != 9) {
    std::fprintf(stderr,
                 "usage: %s DEVICE target|sham SCHEDULE.csv START_FILE READY_FILE LOG.csv OPS_PER_LANE MAX_LATENESS_US\n",
                 argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string mode = argv[2];
  const unsigned int ops_per_lane = static_cast<unsigned int>(std::strtoul(argv[7], nullptr, 10));
  const double max_lateness_us = std::strtod(argv[8], nullptr);
  if (device < 0 || (mode != "target" && mode != "sham")) {
    std::fprintf(stderr, "ERROR: invalid device or mode\n");
    return 2;
  }
  if (ops_per_lane == 0 || ops_per_lane > (1u << 17)) {
    std::fprintf(stderr, "ERROR: OPS_PER_LANE must be in 1..131072\n");
    return 2;
  }
  if (max_lateness_us <= 0.0 ||
      max_lateness_us > kMaximumAllowedLatenessUs) {
    std::fprintf(stderr, "ERROR: MAX_LATENESS_US must be in (0, 5000]\n");
    return 2;
  }

  std::vector<Slot> slots;
  if (!read_schedule(argv[3], slots)) {
    std::fprintf(stderr, "ERROR: invalid schedule: %s\n", argv[3]);
    return 2;
  }
  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;

  uint32_t* target = nullptr;
  constexpr size_t kAllocationBytes = 4096;
  if (!hip_ok(hipMalloc(&target, kAllocationBytes), "hipMalloc target") ||
      !hip_ok(hipMemset(target, 0, kAllocationBytes), "hipMemset target") ||
      !hip_ok(hipDeviceSynchronize(), "initial synchronize"))
    return 3;
  const uintptr_t base = reinterpret_cast<uintptr_t>(target);
  if ((base & 255u) != 0) {
    std::fprintf(stderr, "ERROR: HIP allocation base is not 256-byte aligned\n");
    hipFree(target);
    return 3;
  }
  std::fprintf(stderr,
               "mode=%s allocation_base=0x%llx lane0_offset=0 lane1_offset=256 ops_per_lane=%u max_lateness_us=%.3f\n",
               mode.c_str(), static_cast<unsigned long long>(base),
               ops_per_lane, max_lateness_us);

  std::ofstream ready(argv[5]);
  ready << "ready\n";
  ready.close();
  const double start_epoch = wait_for_start_file(argv[4]);
  wait_until(start_epoch);

  std::ofstream log(argv[6], std::ios::out | std::ios::trunc);
  if (!log) {
    std::fprintf(stderr, "ERROR: cannot open victim log\n");
    hipFree(target);
    return 4;
  }
  log << "slot,symbol,lane0_bit,lane1_bit,begin_epoch_ns,end_epoch_ns,"
         "dispatches,lane0_atomic_ops,lane1_atomic_ops,host_work_elapsed_us,"
         "slot_lateness_us\n";

  uint64_t expected_lane0 = 0;
  uint64_t expected_lane1 = 0;
  double slot_start = start_epoch;
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double slot_end = slot_start + slot.seconds;
    wait_until(slot_start);
    const int64_t begin_ns = epoch_ns();
    const bool lane0_active = slot.symbol[0] == '1';
    const bool lane1_active = slot.symbol[1] == '1';
    uint64_t dispatches = 0;
    uint64_t lane0_ops = 0;
    uint64_t lane1_ops = 0;
    const auto work_begin = std::chrono::steady_clock::now();

    if (mode == "target" && (lane0_active || lane1_active)) {
      while (epoch_seconds() < slot_end) {
        const unsigned int pair_ops = 2u * ops_per_lane;
        const unsigned int pair_blocks = (pair_ops + kThreads - 1) / kThreads;
        const unsigned int single_blocks =
            (ops_per_lane + kThreads - 1) / kThreads;
        if (lane0_active && lane1_active) {
          hipLaunchKernelGGL(atomic_two_lanes,
                             dim3(pair_blocks),
                             dim3(kThreads), 0, 0, target,
                             pair_ops);
          if (!hip_ok(hipGetLastError(), "launch atomic_two_lanes") ||
              !hip_ok(hipDeviceSynchronize(), "sync atomic_two_lanes")) {
            hipFree(target);
            return 5;
          }
          lane0_ops += ops_per_lane;
          lane1_ops += ops_per_lane;
        } else {
          const unsigned int word = lane0_active ? kWordOffsetLane0
                                                  : kWordOffsetLane1;
          hipLaunchKernelGGL(atomic_one,
                             dim3(single_blocks),
                             dim3(kThreads), 0, 0, target, word,
                             ops_per_lane);
          if (!hip_ok(hipGetLastError(), "launch atomic_one") ||
              !hip_ok(hipDeviceSynchronize(), "sync atomic_one")) {
            hipFree(target);
            return 5;
          }
          if (lane0_active) lane0_ops += ops_per_lane;
          if (lane1_active) lane1_ops += ops_per_lane;
        }
        ++dispatches;
      }
    }
    const double work_us = std::chrono::duration<double, std::micro>(
                               std::chrono::steady_clock::now() - work_begin)
                               .count();
    expected_lane0 += lane0_ops;
    expected_lane1 += lane1_ops;
    wait_until(slot_end);
    const int64_t end_ns = epoch_ns();
    const double lateness_us =
        std::max(0.0, (static_cast<double>(end_ns) - slot_end * 1e9) / 1000.0);
    log << slot_index << ',' << slot.symbol << ',' << (lane0_active ? 1 : 0)
        << ',' << (lane1_active ? 1 : 0) << ',' << begin_ns << ',' << end_ns
        << ',' << dispatches << ',' << lane0_ops << ',' << lane1_ops << ','
        << work_us << ',' << lateness_us << '\n';
    log.flush();
    if (lateness_us > max_lateness_us) {
      std::fprintf(stderr,
                   "ERROR: slot %zu overran by %.3f us (limit %.3f us); stop before labels drift\n",
                   slot_index, lateness_us, max_lateness_us);
      hipFree(target);
      return 9;
    }
    slot_start = slot_end;
  }

  uint32_t observed_lane0 = 0;
  uint32_t observed_lane1 = 0;
  if (!hip_ok(hipMemcpy(&observed_lane0, target + kWordOffsetLane0,
                        sizeof(observed_lane0), hipMemcpyDeviceToHost),
              "copy lane0 total") ||
      !hip_ok(hipMemcpy(&observed_lane1, target + kWordOffsetLane1,
                        sizeof(observed_lane1), hipMemcpyDeviceToHost),
              "copy lane1 total")) {
    hipFree(target);
    return 6;
  }
  if (observed_lane0 != static_cast<uint32_t>(expected_lane0) ||
      observed_lane1 != static_cast<uint32_t>(expected_lane1)) {
    std::fprintf(stderr,
                 "ERROR: atomic totals mismatch lane0=%u/%llu lane1=%u/%llu\n",
                 observed_lane0,
                 static_cast<unsigned long long>(expected_lane0), observed_lane1,
                 static_cast<unsigned long long>(expected_lane1));
    hipFree(target);
    return 7;
  }
  if (!hip_ok(hipFree(target), "hipFree target")) return 8;
  std::fprintf(stderr,
               "status=complete mode=%s slots=%zu lane0_ops=%llu lane1_ops=%llu\n",
               mode.c_str(), slots.size(),
               static_cast<unsigned long long>(expected_lane0),
               static_cast<unsigned long long>(expected_lane1));
  return 0;
}

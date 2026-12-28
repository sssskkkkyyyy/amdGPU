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
constexpr unsigned int kMaxLanes = 32;
constexpr unsigned int kAddressStrideBytes = 256;
constexpr size_t kWindowBytes = 8192;
constexpr size_t kRequestedBytes = 3 * kWindowBytes;
constexpr double kMaximumAllowedLatenessUs = 5000.0;

struct Slot {
  std::string symbol;
  double seconds = 0.0;
};

__global__ void atomic_masked(uint32_t* base, unsigned int lane_mask,
                              unsigned int ops_per_lane, unsigned int lanes) {
  const unsigned int index = blockIdx.x * blockDim.x + threadIdx.x;
  if (index < ops_per_lane) {
    for (unsigned int lane = 0; lane < lanes; ++lane) {
      if (lane_mask & (1u << lane)) {
        atomicAdd(base + lane * (kAddressStrideBytes / sizeof(uint32_t)), 1u);
      }
    }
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

struct StartTime {
  double wall_epoch;
  double steady_epoch;
  bool has_steady;
};

void wait_until_steady(std::chrono::steady_clock::time_point target,
                       bool spin_last_millisecond) {
  if (!spin_last_millisecond) {
    std::this_thread::sleep_until(target);
    return;
  }
  for (;;) {
    const auto now = std::chrono::steady_clock::now();
    if (now >= target) return;
    if (target - now > std::chrono::milliseconds(1)) {
      std::this_thread::sleep_until(target - std::chrono::milliseconds(1));
    } else {
      std::this_thread::yield();
    }
  }
}

bool read_schedule(const std::string& path, std::vector<Slot>& slots,
                   unsigned int& lanes) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);
  lanes = 0;
  while (std::getline(input, line)) {
    if (line.empty()) continue;
    const auto first = line.find(',');
    const auto second = first == std::string::npos
                            ? std::string::npos
                            : line.find(',', first + 1);
    if (first == std::string::npos || second == std::string::npos) return false;
    const std::string symbol = line.substr(first + 1, second - first - 1);
    const double seconds = std::atof(line.substr(second + 1).c_str());
    if (symbol.empty() || symbol.size() > kMaxLanes || seconds <= 0.0)
      return false;
    if (lanes == 0) lanes = static_cast<unsigned int>(symbol.size());
    if (symbol.size() != lanes) return false;
    for (char character : symbol) {
      if (character != '0' && character != '1') return false;
    }
    slots.push_back({symbol, seconds});
  }
  return !slots.empty() && lanes >= 1;
}

StartTime wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double wall_epoch = 0.0;
    double steady_epoch = 0.0;
    if (input >> wall_epoch) {
      const bool has_steady = static_cast<bool>(input >> steady_epoch);
      return {wall_epoch, steady_epoch, has_steady};
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 10) {
    std::fprintf(stderr,
                 "usage: %s DEVICE target|sham SCHEDULE.csv START_FILE READY_FILE LOG.csv OPS_PER_LANE MAX_LATENESS_US DISPATCHES_PER_SLOT\n",
                 argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string mode = argv[2];
  const unsigned int ops_per_lane =
      static_cast<unsigned int>(std::strtoul(argv[7], nullptr, 10));
  const double max_lateness_us = std::strtod(argv[8], nullptr);
  const unsigned int dispatches_per_slot =
      static_cast<unsigned int>(std::strtoul(argv[9], nullptr, 10));
  if (device < 0 || (mode != "target" && mode != "sham")) {
    std::fprintf(stderr, "ERROR: invalid device or mode\n");
    return 2;
  }
  if (ops_per_lane == 0 || ops_per_lane > (1u << 17)) {
    std::fprintf(stderr, "ERROR: OPS_PER_LANE must be in 1..131072\n");
    return 2;
  }
  if (max_lateness_us <= 0.0 || max_lateness_us > kMaximumAllowedLatenessUs) {
    std::fprintf(stderr, "ERROR: MAX_LATENESS_US must be in (0, 5000]\n");
    return 2;
  }
  if (dispatches_per_slot == 0 || dispatches_per_slot > 10000) {
    std::fprintf(stderr, "ERROR: DISPATCHES_PER_SLOT must be in 1..10000\n");
    return 2;
  }

  std::vector<Slot> slots;
  unsigned int lanes = 0;
  if (!read_schedule(argv[3], slots, lanes)) {
    std::fprintf(stderr, "ERROR: invalid schedule: %s\n", argv[3]);
    return 2;
  }
  if (lanes < 1 || lanes > kMaxLanes) {
    std::fprintf(stderr, "ERROR: schedule must contain 1..32 lanes\n");
    return 2;
  }
  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;

  uint32_t* allocation = nullptr;
  if (!hip_ok(hipMalloc(&allocation, kRequestedBytes), "hipMalloc window") ||
      !hip_ok(hipMemset(allocation, 0, kRequestedBytes), "hipMemset window") ||
      !hip_ok(hipDeviceSynchronize(), "initial synchronize")) {
    return 3;
  }
  const uintptr_t raw_base = reinterpret_cast<uintptr_t>(allocation);
  const uintptr_t aligned =
      (raw_base + kWindowBytes - 1) & ~(kWindowBytes - 1);
  if (aligned + kWindowBytes > raw_base + kRequestedBytes) {
    std::fprintf(stderr, "ERROR: cannot align an 8 KiB window\n");
    (void)hipFree(allocation);
    return 3;
  }
  uint32_t* target = reinterpret_cast<uint32_t*>(aligned);
  if (!hip_ok(hipMemset(target, 0, kWindowBytes), "hipMemset target") ||
      !hip_ok(hipDeviceSynchronize(), "synchronize target")) {
    (void)hipFree(allocation);
    return 3;
  }
  std::fprintf(stderr,
               "mode=%s allocation_base=0x%llx window_bytes=%zu lanes=%u "
               "ops_per_lane=%u dispatches_per_slot=%u max_lateness_us=%.3f\n",
               mode.c_str(), static_cast<unsigned long long>(aligned),
               kWindowBytes, lanes, ops_per_lane, dispatches_per_slot,
               max_lateness_us);

  hipLaunchKernelGGL(atomic_masked, dim3(1), dim3(kThreads), 0, 0, target,
                     0u, kThreads, lanes);
  if (!hip_ok(hipGetLastError(), "warmup atomic_masked") ||
      !hip_ok(hipDeviceSynchronize(), "sync warmup")) {
    (void)hipFree(allocation);
    return 3;
  }

  std::ofstream ready(argv[5]);
  ready << "ready\n";
  ready.close();
  const StartTime start_time = wait_for_start_file(argv[4]);
  const auto steady_now = std::chrono::steady_clock::now();
  std::chrono::steady_clock::time_point start_steady;
  if (start_time.has_steady) {
    start_steady = std::chrono::steady_clock::time_point(
        std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(start_time.steady_epoch)));
  } else {
    // Backward compatibility with old single-number start files.
    const double wall_now = static_cast<double>(epoch_ns()) / 1e9;
    start_steady = steady_now + std::chrono::duration_cast<
        std::chrono::steady_clock::duration>(
        std::chrono::duration<double>(start_time.wall_epoch - wall_now));
  }
  wait_until_steady(start_steady, true);

  std::ofstream log(argv[6], std::ios::out | std::ios::trunc);
  if (!log) {
    std::fprintf(stderr, "ERROR: cannot open victim log\n");
    (void)hipFree(allocation);
    return 4;
  }
  log << "slot,symbol,begin_epoch_ns,end_epoch_ns,host_work_elapsed_us,"
         "slot_lateness_us,dispatches";
  for (unsigned int lane = 0; lane < lanes; ++lane)
    log << ",lane" << lane << "_atomic_ops";
  log << '\n';

  uint64_t expected_ops[kMaxLanes] = {0, 0, 0, 0};
  double slot_start = start_time.wall_epoch;
  auto slot_start_steady = start_steady;
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double slot_end = slot_start + slot.seconds;
    const auto slot_end_steady = slot_start_steady + std::chrono::duration_cast<
        std::chrono::steady_clock::duration>(
        std::chrono::duration<double>(slot.seconds));
    wait_until_steady(slot_start_steady, true);
    const int64_t begin_ns = epoch_ns();
    unsigned int lane_mask = 0;
    for (unsigned int lane = 0; lane < lanes; ++lane) {
      if (slot.symbol[lane] == '1') lane_mask |= (1u << lane);
    }
    uint64_t lane_ops[kMaxLanes] = {0, 0, 0, 0};
    uint64_t dispatches = 0;
    const auto work_begin = std::chrono::steady_clock::now();

    if (mode == "target") {
      const auto interval = std::chrono::duration<double>(
          slot.seconds / dispatches_per_slot);
      for (unsigned int dispatch = 0; dispatch < dispatches_per_slot;
           ++dispatch) {
        wait_until_steady(
            slot_start_steady + std::chrono::duration_cast<
                std::chrono::steady_clock::duration>(
                interval * (dispatch + 0.5)),
            false);
        const unsigned int blocks =
            (ops_per_lane + kThreads - 1) / kThreads;
        hipLaunchKernelGGL(atomic_masked, dim3(blocks), dim3(kThreads), 0, 0,
                           target, lane_mask, ops_per_lane, lanes);
        if (!hip_ok(hipGetLastError(), "launch atomic_masked") ||
            !hip_ok(hipDeviceSynchronize(), "sync atomic_masked")) {
          (void)hipFree(allocation);
          return 5;
        }
        ++dispatches;
        for (unsigned int lane = 0; lane < lanes; ++lane) {
          if (slot.symbol[lane] == '1') lane_ops[lane] += ops_per_lane;
        }
      }
    }
    const double work_us = std::chrono::duration<double, std::micro>(
                               std::chrono::steady_clock::now() - work_begin)
                               .count();
    for (unsigned int lane = 0; lane < lanes; ++lane)
      expected_ops[lane] += lane_ops[lane];
    wait_until_steady(slot_end_steady, true);
    const int64_t end_ns = epoch_ns();
    const double lateness_us =
        std::max(0.0, (static_cast<double>(end_ns) - slot_end * 1e9) / 1000.0);
    log << slot_index << ',' << slot.symbol << ',' << begin_ns << ',' << end_ns
        << ',' << work_us << ',' << lateness_us << ',' << dispatches;
    for (unsigned int lane = 0; lane < lanes; ++lane)
      log << ',' << lane_ops[lane];
    log << '\n';
    log.flush();
    if (lateness_us > max_lateness_us) {
      std::fprintf(stderr,
                   "ERROR: slot %zu overran by %.3f us (limit %.3f us); stop before labels drift\n",
                   slot_index, lateness_us, max_lateness_us);
      (void)hipFree(allocation);
      return 9;
    }
    slot_start = slot_end;
    slot_start_steady = slot_end_steady;
  }

  for (unsigned int lane = 0; lane < lanes; ++lane) {
    uint32_t observed = 0;
    if (!hip_ok(hipMemcpy(&observed,
                          target + lane * (kAddressStrideBytes / sizeof(uint32_t)),
                          sizeof(observed), hipMemcpyDeviceToHost),
                "copy lane total")) {
      (void)hipFree(allocation);
      return 6;
    }
    if (observed != static_cast<uint32_t>(expected_ops[lane])) {
      std::fprintf(stderr,
                   "ERROR: atomic totals mismatch lane%u=%u/%llu\n", lane,
                   observed, static_cast<unsigned long long>(expected_ops[lane]));
      (void)hipFree(allocation);
      return 7;
    }
  }
  if (!hip_ok(hipFree(allocation), "hipFree allocation")) return 8;
  std::fprintf(stderr, "status=complete mode=%s slots=%zu lanes=%u", mode.c_str(),
               slots.size(), lanes);
  for (unsigned int lane = 0; lane < lanes; ++lane) {
    std::fprintf(stderr, " lane%u_ops=%llu", lane,
                 static_cast<unsigned long long>(expected_ops[lane]));
  }
  std::fprintf(stderr, "\n");
  return 0;
}

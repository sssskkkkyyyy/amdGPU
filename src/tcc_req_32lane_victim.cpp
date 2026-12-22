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

constexpr unsigned int kLaneCount = 32;
constexpr unsigned int kWaveThreads = 64;  // gfx90a wavefront width
constexpr size_t kAllocationBytes = 8192;
constexpr size_t kRequestedBytes = 3 * kAllocationBytes;

struct Slot {
  std::string phase;
  int lane = -1;
  int replicate = -1;
  std::string symbol;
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

std::chrono::system_clock::time_point epoch_time(double seconds) {
  return std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(seconds)));
}

void wait_until(double seconds) {
  std::this_thread::sleep_until(epoch_time(seconds));
}

double wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double start = 0.0;
    if (input >> start) return start;
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
}

bool parse_schedule(const std::string& path, std::vector<Slot>& slots) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);
  while (std::getline(input, line)) {
    std::stringstream row(line);
    std::string index, phase, lane, replicate, symbol, seconds;
    if (!std::getline(row, index, ',') || !std::getline(row, phase, ',') ||
        !std::getline(row, lane, ',') || !std::getline(row, replicate, ',') ||
        !std::getline(row, symbol, ',') || !std::getline(row, seconds, ','))
      return false;
    Slot slot{phase, std::atoi(lane.c_str()), std::atoi(replicate.c_str()),
              symbol, std::atof(seconds.c_str())};
    if (slot.seconds <= 0.0 ||
        (slot.phase != "calibration" && slot.phase != "payload"))
      return false;
    if (slot.phase == "calibration") {
      if (slot.lane < 0 || slot.lane >= static_cast<int>(kLaneCount) ||
          slot.replicate < 0 || (slot.symbol != "active" && slot.symbol != "idle"))
        return false;
    } else if (slot.lane != -1 || slot.replicate != -1 ||
               slot.symbol.size() != kLaneCount ||
               slot.symbol.find_first_not_of("01") != std::string::npos) {
      return false;
    }
    slots.push_back(std::move(slot));
  }
  return !slots.empty();
}

__global__ void load_selected_addresses(const uint32_t* base,
                                        uint32_t active_mask,
                                        unsigned int loads_per_lane) {
  const unsigned int lane = threadIdx.x;
  if (lane < kLaneCount && (active_mask & (1u << lane))) {
    const uint32_t* address = base + lane * (256u / sizeof(uint32_t));
    uint32_t sum = 0;
    for (unsigned int i = 0; i < loads_per_lane; ++i) {
      uint32_t value;
      // Explicit glc loads match the request type used in the TCC_REQ
      // calibration work. Waiting here prevents repeated reads from being
      // removed or merged across iterations.
      asm volatile("flat_load_dword %0, %1 glc\n\t"
                   "s_waitcnt vmcnt(0) lgkmcnt(0)"
                   : "=v"(value)
                   : "v"(address)
                   : "memory");
      sum += value;
    }
    // Keep the loaded values live without adding a global store to the
    // measured TCC request stream.
    asm volatile("" : : "v"(sum) : "memory");
  }
}

uint32_t slot_mask(const Slot& slot, const std::string& mode) {
  if (mode == "sham") return 0;
  if (slot.phase == "calibration")
    return slot.symbol == "active" ? (1u << static_cast<unsigned int>(slot.lane)) : 0u;
  uint32_t mask = 0;
  for (unsigned int lane = 0; lane < kLaneCount; ++lane)
    if (slot.symbol[lane] == '1') mask |= (1u << lane);
  return mask;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 10) {
    std::fprintf(stderr,
                 "usage: %s DEVICE target|sham SCHEDULE.csv START_FILE READY_FILE LOG.csv "
                 "LOADS_PER_LANE DISPATCHES_PER_SLOT MAX_LATENESS_US\n", argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string mode = argv[2];
  const unsigned int loads_per_lane =
      static_cast<unsigned int>(std::strtoul(argv[7], nullptr, 10));
  const unsigned int dispatches_per_slot =
      static_cast<unsigned int>(std::strtoul(argv[8], nullptr, 10));
  const double max_lateness_us = std::strtod(argv[9], nullptr);
  if (device < 0 || (mode != "target" && mode != "sham") ||
      loads_per_lane == 0 || loads_per_lane > 4096 ||
      dispatches_per_slot == 0 || dispatches_per_slot > 10000 ||
      max_lateness_us <= 0.0 || max_lateness_us > 5000.0) {
    std::fprintf(stderr, "ERROR: invalid device, mode, load count, dispatch count, or lateness limit\n");
    return 2;
  }

  std::vector<Slot> slots;
  if (!parse_schedule(argv[3], slots)) {
    std::fprintf(stderr, "ERROR: invalid schedule: %s\n", argv[3]);
    return 2;
  }
  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;

  uint32_t* allocation = nullptr;
  if (!hip_ok(hipMalloc(&allocation, kRequestedBytes), "hipMalloc 24 KiB") ||
      !hip_ok(hipMemset(allocation, 0x5a, kRequestedBytes), "initialize allocation") ||
      !hip_ok(hipDeviceSynchronize(), "synchronize initialization"))
    return 3;
  const uintptr_t raw_base = reinterpret_cast<uintptr_t>(allocation);
  const uintptr_t aligned = (raw_base + kAllocationBytes - 1) & ~(kAllocationBytes - 1);
  if (aligned + kAllocationBytes > raw_base + kRequestedBytes) {
    std::fprintf(stderr, "ERROR: cannot align an 8 KiB window in allocation\n");
    (void)hipFree(allocation);
    return 3;
  }
  uint32_t* target = reinterpret_cast<uint32_t*>(aligned);
  if (!hip_ok(hipMemset(target, 0x5a, kAllocationBytes), "initialize 8 KiB window") ||
      !hip_ok(hipDeviceSynchronize(), "synchronize window initialization"))
    return 3;
  const uintptr_t base = aligned;

  // Warm up the exact kernel before the observer's scheduled capture.
  hipLaunchKernelGGL(load_selected_addresses, dim3(1), dim3(kWaveThreads),
                     0, 0, target, 0u, loads_per_lane);
  if (!hip_ok(hipGetLastError(), "warm up load kernel") ||
      !hip_ok(hipDeviceSynchronize(), "synchronize warm up")) {
    (void)hipFree(allocation);
    return 3;
  }

  std::ofstream ready(argv[5]);
  if (!ready) {
    std::fprintf(stderr, "ERROR: cannot create ready file\n");
    (void)hipFree(allocation);
    return 4;
  }
  ready << "ready\n";
  ready.close();
  const double start_epoch = wait_for_start_file(argv[4]);
  wait_until(start_epoch);

  std::ofstream log(argv[6], std::ios::out | std::ios::trunc);
  if (!log) {
    std::fprintf(stderr, "ERROR: cannot open victim log\n");
    (void)hipFree(allocation);
    return 4;
  }
  log << "slot,phase,lane,replicate,symbol,mask,begin_epoch_ns,end_epoch_ns,"
         "dispatches,host_work_elapsed_us,slot_lateness_us\n";
  std::fprintf(stderr,
               "mode=%s allocation_base=0x%llx allocation_bytes=%zu address_stride=256 "
               "addresses=32 loads_per_lane=%u dispatches_per_slot=%u\n",
               mode.c_str(), static_cast<unsigned long long>(base),
               kAllocationBytes, loads_per_lane, dispatches_per_slot);

  double slot_start = start_epoch;
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double slot_end = slot_start + slot.seconds;
    wait_until(slot_start);
    const int64_t begin_ns = epoch_ns();
    const uint32_t mask = slot_mask(slot, mode);
    const auto work_begin = std::chrono::steady_clock::now();
    const auto dispatch_interval = slot.seconds / dispatches_per_slot;
    for (unsigned int dispatch = 0; dispatch < dispatches_per_slot; ++dispatch) {
      wait_until(slot_start + dispatch_interval * (dispatch + 0.5));
      hipLaunchKernelGGL(load_selected_addresses, dim3(1), dim3(kWaveThreads),
                         0, 0, target, mask, loads_per_lane);
      if (!hip_ok(hipGetLastError(), "launch load_selected_addresses") ||
          !hip_ok(hipDeviceSynchronize(), "synchronize load_selected_addresses")) {
        (void)hipFree(allocation);
        return 5;
      }
    }
    const double work_us = std::chrono::duration<double, std::micro>(
        std::chrono::steady_clock::now() - work_begin).count();
    wait_until(slot_end);
    const int64_t end_ns = epoch_ns();
    const double lateness_us = std::max(
        0.0, (static_cast<double>(end_ns) - slot_end * 1e9) / 1000.0);
    log << slot_index << ',' << slot.phase << ',' << slot.lane << ','
        << slot.replicate << ',' << slot.symbol << ',' << mask << ','
        << begin_ns << ',' << end_ns << ',' << dispatches_per_slot << ','
        << work_us << ',' << lateness_us << '\n';
    log.flush();
    if (lateness_us > max_lateness_us) {
      std::fprintf(stderr,
                   "ERROR: slot %zu overran by %.3f us (limit %.3f us)\n",
                   slot_index, lateness_us, max_lateness_us);
      (void)hipFree(allocation);
      return 9;
    }
    slot_start = slot_end;
  }

  if (!hip_ok(hipFree(allocation), "hipFree allocation")) return 6;
  std::fprintf(stderr, "status=complete mode=%s slots=%zu\n",
               mode.c_str(), slots.size());
  return 0;
}

#include <hip/hip_runtime.h>

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <map>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

namespace {

constexpr size_t kMinAllocationBytes = 4ull * 1024 * 1024;
constexpr size_t kRequiredAlignment = 2ull * 1024 * 1024;
constexpr unsigned kBlocks = 256;
constexpr unsigned kThreads = 256;
constexpr int kProbeSteps = 2048;
constexpr unsigned kVictimPasses = 32;

void check(hipError_t status) {
  if (status != hipSuccess) throw std::runtime_error(hipGetErrorString(status));
}

double unix_seconds() {
  return std::chrono::duration<double>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void wait_until(double target) {
  while (true) {
    const double remaining = target - unix_seconds();
    if (remaining <= 0) return;
    std::this_thread::sleep_for(std::chrono::duration<double>(
        remaining > 0.05 ? 0.025 : remaining / 2));
  }
}

std::unordered_map<std::string, std::string> parse_args(int argc, char** argv) {
  std::unordered_map<std::string, std::string> result;
  for (int i = 1; i < argc; ++i) {
    const std::string key(argv[i]);
    if (key == "--help" || key == "--list") {
      result[key] = "1";
      continue;
    }
    if (key.rfind("--", 0) != 0 || i + 1 >= argc)
      throw std::runtime_error("Expected --key value arguments");
    result[key] = argv[++i];
  }
  return result;
}

std::string get(const std::unordered_map<std::string, std::string>& args,
                const std::string& key, const std::string& fallback = "") {
  const auto found = args.find(key);
  return found == args.end() ? fallback : found->second;
}

int get_int(const std::unordered_map<std::string, std::string>& args,
            const std::string& key, int fallback) {
  const std::string value = get(args, key);
  return value.empty() ? fallback : std::stoi(value);
}

double get_double(const std::unordered_map<std::string, std::string>& args,
                  const std::string& key, double fallback) {
  const std::string value = get(args, key);
  return value.empty() ? fallback : std::stod(value);
}

void write_ready(const std::string& path) {
  std::ofstream output(path, std::ios::trunc);
  if (!output) throw std::runtime_error("Cannot create ready file: " + path);
  output << "ready\n";
}

double read_start_time(const std::string& path) {
  const double deadline = unix_seconds() + 120.0;
  while (unix_seconds() < deadline) {
    std::ifstream input(path);
    double value = 0;
    if (input >> value) return value;
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
  throw std::runtime_error("Timed out waiting for start file: " + path);
}

struct Slot {
  double begin;
  double end;
  int label;
  int active;
};

std::vector<Slot> read_schedule(const std::string& path) {
  std::ifstream input(path);
  if (!input) throw std::runtime_error("Cannot open schedule: " + path);
  std::string line;
  std::getline(input, line);
  std::vector<Slot> slots;
  while (std::getline(input, line)) {
    if (line.empty()) continue;
    std::stringstream row(line);
    std::string field;
    Slot slot{};
    if (!std::getline(row, field, ',')) throw std::runtime_error("Bad schedule row");
    slot.begin = std::stod(field);
    if (!std::getline(row, field, ',')) throw std::runtime_error("Bad schedule row");
    slot.end = std::stod(field);
    if (!std::getline(row, field, ',')) throw std::runtime_error("Bad schedule row");
    slot.label = std::stoi(field);
    if (!std::getline(row, field, ',')) throw std::runtime_error("Bad schedule row");
    slot.active = std::stoi(field);
    slots.push_back(slot);
  }
  if (slots.empty()) throw std::runtime_error("Schedule has no slots");
  return slots;
}

std::vector<size_t> read_offset_list(const std::string& path) {
  std::ifstream input(path);
  if (!input) throw std::runtime_error("Cannot open offset list: " + path);
  std::vector<size_t> offsets;
  size_t value = 0;
  while (input >> value) offsets.push_back(value);
  if (offsets.empty()) throw std::runtime_error("Offset list is empty: " + path);
  return offsets;
}

hipIpcMemHandle_t read_ipc_handle(const std::string& path) {
  hipIpcMemHandle_t handle{};
  std::ifstream input(path, std::ios::binary);
  if (!input) throw std::runtime_error("Cannot open IPC handle: " + path);
  input.read(reinterpret_cast<char*>(&handle), sizeof(handle));
  if (input.gcount() != static_cast<std::streamsize>(sizeof(handle)))
    throw std::runtime_error("IPC handle has an invalid size: " + path);
  return handle;
}

__global__ void tcc_calibration_kernel(const uint32_t* input,
                                       const size_t* offsets,
                                       size_t offset_count,
                                       bool read_input,
                                       uint64_t* partial) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const size_t byte_offset = offsets[tid % offset_count];
  uint64_t value = read_input
                       ? input[byte_offset / sizeof(uint32_t)]
                       : byte_offset / sizeof(uint32_t);
  __shared__ uint64_t sums[kThreads];
  sums[threadIdx.x] = value;
  __syncthreads();
  for (unsigned step = kThreads / 2; step > 0; step >>= 1) {
    if (threadIdx.x < step) sums[threadIdx.x] += sums[threadIdx.x + step];
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = sums[0];
}

__global__ void pointer_probe_kernel(const uint32_t* input,
                                     const size_t* offsets,
                                     size_t count,
                                     unsigned* sink,
                                     unsigned steps,
                                     unsigned seed) {
  const unsigned lane = threadIdx.x;
  unsigned node = (lane * 73u + seed * 19u + 17u) % count;
  const volatile uint32_t* data = input;
  for (unsigned step = 0; step < steps; ++step) {
    node = data[offsets[node] / sizeof(uint32_t)] % count;
  }
  sink[lane] = node;
}

__global__ void victim_read_kernel(const uint32_t* input,
                                   const size_t* offsets,
                                   size_t count,
                                   unsigned long long* sink,
                                   unsigned passes) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const volatile uint32_t* data = input;
  unsigned long long sum = 0;
  for (unsigned pass = 0; pass < passes; ++pass) {
    const size_t index = (tid * 37 + static_cast<size_t>(pass) * 131) % count;
    sum += data[offsets[index] / sizeof(uint32_t)];
  }
  if (tid == 0) sink[0] = sum;
}

__global__ void victim_compute_kernel(unsigned long long* sink,
                                      unsigned passes) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  __shared__ unsigned long long values[kThreads];
  unsigned long long value = tid + 1;
  for (unsigned pass = 0; pass < passes; ++pass)
    value = (value ^ (value << 7)) * 0x9e3779b185ebca87ull + pass;
  values[threadIdx.x] = value;
  __syncthreads();
  if (threadIdx.x == 0) {
    unsigned long long aggregate = 0;
    for (unsigned lane = 0; lane < kThreads; ++lane) aggregate ^= values[lane];
    sink[blockIdx.x] = aggregate;
  }
}

void run_owner(const std::unordered_map<std::string, std::string>& args) {
  const int device = get_int(args, "--device", 0);
  const size_t bytes = static_cast<size_t>(std::stoull(
      get(args, "--bytes", std::to_string(kMinAllocationBytes))));
  const std::string handle_path = get(args, "--handle-file");
  const std::string ready_path = get(args, "--ready-file");
  const std::string release_path = get(args, "--release-file");
  if (bytes < kMinAllocationBytes || handle_path.empty() || ready_path.empty() ||
      release_path.empty())
    throw std::runtime_error("Invalid owner arguments");
  check(hipSetDevice(device));
  uint32_t* memory = nullptr;
  check(hipMalloc(&memory, bytes));
  if (reinterpret_cast<uintptr_t>(memory) % kRequiredAlignment != 0)
    throw std::runtime_error("Shared allocation is not 2 MiB aligned");
  check(hipMemset(memory, 0, bytes));
  check(hipDeviceSynchronize());
  hipIpcMemHandle_t handle{};
  check(hipIpcGetMemHandle(&handle, memory));
  {
    std::ofstream output(handle_path, std::ios::binary | std::ios::trunc);
    if (!output) throw std::runtime_error("Cannot write IPC handle");
    output.write(reinterpret_cast<const char*>(&handle), sizeof(handle));
    if (!output) throw std::runtime_error("Failed writing IPC handle");
  }
  std::cout << "owner_device_ptr=" << static_cast<void*>(memory)
            << " allocation_bytes=" << bytes << " aligned_2mib=yes\n";
  std::cout.flush();
  write_ready(ready_path);
  const double owner_deadline = unix_seconds() + 3600.0;
  while (!std::ifstream(release_path).good() && unix_seconds() < owner_deadline)
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
  if (!std::ifstream(release_path).good()) {
    check(hipFree(memory));
    throw std::runtime_error("Owner timed out waiting for release marker; allocation freed");
  }
  check(hipFree(memory));
}

struct CalibrationPattern {
  unsigned seq;
  unsigned group;
  unsigned repeat;
  bool read_input;
  std::vector<size_t> offsets;
};

std::vector<size_t> parse_offsets(const std::string& text) {
  std::vector<size_t> values;
  std::stringstream stream(text);
  std::string part;
  while (std::getline(stream, part, ';')) {
    if (!part.empty()) values.push_back(static_cast<size_t>(std::stoull(part)));
  }
  return values;
}

std::vector<CalibrationPattern> read_calibration_patterns(const std::string& path) {
  std::ifstream input(path);
  if (!input) throw std::runtime_error("Cannot open calibration patterns: " + path);
  std::string line;
  std::getline(input, line);
  std::vector<CalibrationPattern> patterns;
  while (std::getline(input, line)) {
    if (line.empty()) continue;
    std::stringstream row(line);
    std::string seq, group, repeat, condition, offsets;
    if (!std::getline(row, seq, ',') || !std::getline(row, group, ',') ||
        !std::getline(row, repeat, ',') || !std::getline(row, condition, ',') ||
        !std::getline(row, offsets))
      throw std::runtime_error("Malformed calibration pattern: " + line);
    CalibrationPattern pattern{};
    pattern.seq = static_cast<unsigned>(std::stoul(seq));
    pattern.group = static_cast<unsigned>(std::stoul(group));
    pattern.repeat = static_cast<unsigned>(std::stoul(repeat));
    if (condition != "read" && condition != "control")
      throw std::runtime_error("Invalid calibration condition: " + condition);
    pattern.read_input = condition == "read";
    pattern.offsets = parse_offsets(offsets);
    if (pattern.offsets.empty()) throw std::runtime_error("Empty calibration address set");
    patterns.push_back(std::move(pattern));
  }
  if (patterns.empty()) throw std::runtime_error("No calibration patterns");
  return patterns;
}

void run_calibration(const std::unordered_map<std::string, std::string>& args) {
  const int device = get_int(args, "--device", 0);
  const std::string handle_path = get(args, "--handle-file");
  const std::string patterns_path = get(args, "--patterns-file");
  if (handle_path.empty() || patterns_path.empty())
    throw std::runtime_error("Calibration requires --handle-file and --patterns-file");
  check(hipSetDevice(device));
  const hipIpcMemHandle_t handle = read_ipc_handle(handle_path);
  uint32_t* input = nullptr;
  check(hipIpcOpenMemHandle(reinterpret_cast<void**>(&input), handle,
                            hipIpcMemLazyEnablePeerAccess));
  std::cout << "calibration_device_ptr=" << static_cast<void*>(input) << '\n';
  uint64_t* partial = nullptr;
  check(hipMalloc(&partial, kBlocks * sizeof(uint64_t)));
  hipStream_t stream{};
  check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));
  for (const CalibrationPattern& pattern : read_calibration_patterns(patterns_path)) {
    size_t* device_offsets = nullptr;
    check(hipMalloc(&device_offsets, pattern.offsets.size() * sizeof(size_t)));
    check(hipMemcpy(device_offsets, pattern.offsets.data(),
                    pattern.offsets.size() * sizeof(size_t), hipMemcpyHostToDevice));
    std::cout << "CAL," << pattern.seq << ',' << pattern.group << ','
              << pattern.repeat << ',' << (pattern.read_input ? "read" : "control")
              << ',' << pattern.offsets.size() << '\n';
    std::cout.flush();
    hipLaunchKernelGGL(tcc_calibration_kernel, dim3(kBlocks), dim3(kThreads), 0,
                       stream, input, device_offsets, pattern.offsets.size(),
                       pattern.read_input, partial);
    check(hipGetLastError());
    check(hipStreamSynchronize(stream));
    check(hipFree(device_offsets));
  }
  check(hipStreamSynchronize(stream));
  check(hipFree(partial));
  check(hipStreamDestroy(stream));
  check(hipIpcCloseMemHandle(input));
}

std::vector<std::pair<size_t, uint32_t>> read_initialization(const std::string& path) {
  std::ifstream input(path);
  if (!input) throw std::runtime_error("Cannot open initialization CSV: " + path);
  std::string line;
  std::getline(input, line);
  std::vector<std::pair<size_t, uint32_t>> rows;
  while (std::getline(input, line)) {
    if (line.empty()) continue;
    std::stringstream row(line);
    std::string offset, value;
    if (!std::getline(row, offset, ',') || !std::getline(row, value, ','))
      throw std::runtime_error("Malformed initialization row");
    rows.emplace_back(static_cast<size_t>(std::stoull(offset)),
                      static_cast<uint32_t>(std::stoul(value)));
  }
  return rows;
}

void run_initialize(const std::unordered_map<std::string, std::string>& args) {
  const int device = get_int(args, "--device", 0);
  const size_t bytes = static_cast<size_t>(std::stoull(
      get(args, "--bytes", std::to_string(kMinAllocationBytes))));
  const std::string handle_path = get(args, "--handle-file");
  const std::string values_path = get(args, "--values-file");
  if (handle_path.empty() || values_path.empty())
    throw std::runtime_error("Initialize requires --handle-file and --values-file");
  check(hipSetDevice(device));
  const hipIpcMemHandle_t handle = read_ipc_handle(handle_path);
  uint32_t* input = nullptr;
  check(hipIpcOpenMemHandle(reinterpret_cast<void**>(&input), handle,
                            hipIpcMemLazyEnablePeerAccess));
  std::cout << "initialize_device_ptr=" << static_cast<void*>(input) << '\n';
  std::vector<uint32_t> host(bytes / sizeof(uint32_t), 0);
  for (const auto& [offset, value] : read_initialization(values_path)) {
    if (offset + sizeof(uint32_t) > bytes || offset % sizeof(uint32_t) != 0)
      throw std::runtime_error("Initialization address is outside allocation or unaligned");
    host[offset / sizeof(uint32_t)] = value;
  }
  check(hipMemcpy(input, host.data(), bytes, hipMemcpyHostToDevice));
  check(hipDeviceSynchronize());
  check(hipIpcCloseMemHandle(input));
}

void load_device_offsets(const std::vector<size_t>& host_offsets,
                         size_t** device_offsets) {
  check(hipMalloc(device_offsets, host_offsets.size() * sizeof(size_t)));
  check(hipMemcpy(*device_offsets, host_offsets.data(),
                  host_offsets.size() * sizeof(size_t), hipMemcpyHostToDevice));
}

void run_probe(const std::unordered_map<std::string, std::string>& args) {
  const int device = get_int(args, "--device", 0);
  const int seed = get_int(args, "--seed", 1);
  const int period_ms = get_int(args, "--sample-period-ms", 2);
  const double guard = get_double(args, "--guard-seconds", 0.10);
  const std::string handle_path = get(args, "--handle-file");
  const std::string offsets_path = get(args, "--offsets-file");
  const std::string schedule_path = get(args, "--schedule");
  const std::string ready_path = get(args, "--ready-file");
  const std::string start_path = get(args, "--start-file");
  const std::string output_path = get(args, "--output");
  if (handle_path.empty() || offsets_path.empty() || schedule_path.empty() ||
      ready_path.empty() || start_path.empty() || output_path.empty() || period_ms < 1)
    throw std::runtime_error("Probe role has invalid arguments");
  check(hipSetDevice(device));
  const hipIpcMemHandle_t handle = read_ipc_handle(handle_path);
  uint32_t* input = nullptr;
  check(hipIpcOpenMemHandle(reinterpret_cast<void**>(&input), handle,
                            hipIpcMemLazyEnablePeerAccess));
  std::cout << "probe_device_ptr=" << static_cast<void*>(input) << '\n';
  const std::vector<size_t> offsets = read_offset_list(offsets_path);
  size_t* device_offsets = nullptr;
  load_device_offsets(offsets, &device_offsets);
  unsigned* sink = nullptr;
  check(hipMalloc(&sink, 64 * sizeof(unsigned)));
  hipStream_t stream{};
  check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));
  hipEvent_t begin{}, end{};
  check(hipEventCreate(&begin));
  check(hipEventCreate(&end));
  for (unsigned warm = 0; warm < 8; ++warm) {
    hipLaunchKernelGGL(pointer_probe_kernel, dim3(1), dim3(64), 0, stream,
                       input, device_offsets, offsets.size(), sink, 128,
                       static_cast<unsigned>(seed));
    check(hipGetLastError());
  }
  check(hipStreamSynchronize(stream));
  write_ready(ready_path);
  const double start_at = read_start_time(start_path);
  const std::vector<Slot> slots = read_schedule(schedule_path);
  std::ofstream output(output_path, std::ios::trunc);
  if (!output) throw std::runtime_error("Cannot create probe output");
  output << std::fixed << std::setprecision(9)
         << "sample,unix_start,unix_end,slot,label,active,elapsed_us\n";
  unsigned long long sample = 0;
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double sample_start = start_at + slot.begin + guard;
    const double sample_end = start_at + slot.end - guard;
    wait_until(sample_start);
    while (unix_seconds() < sample_end) {
      const double before = unix_seconds();
      check(hipEventRecord(begin, stream));
      hipLaunchKernelGGL(pointer_probe_kernel, dim3(1), dim3(64), 0, stream,
                         input, device_offsets, offsets.size(), sink, kProbeSteps,
                         static_cast<unsigned>(seed + sample));
      check(hipGetLastError());
      check(hipEventRecord(end, stream));
      check(hipEventSynchronize(end));
      float elapsed_ms = 0;
      check(hipEventElapsedTime(&elapsed_ms, begin, end));
      const double after = unix_seconds();
      if (before >= sample_start && after <= sample_end)
        output << sample << ',' << before << ',' << after << ',' << slot_index << ','
               << slot.label << ',' << slot.active << ',' << elapsed_ms * 1000.0 << '\n';
      ++sample;
      const double next = before + period_ms / 1000.0;
      if (next > unix_seconds()) wait_until(next);
    }
    output.flush();
  }
  check(hipStreamSynchronize(stream));
  check(hipEventDestroy(end));
  check(hipEventDestroy(begin));
  check(hipStreamDestroy(stream));
  check(hipFree(sink));
  check(hipFree(device_offsets));
  check(hipIpcCloseMemHandle(input));
}

void run_victim(const std::unordered_map<std::string, std::string>& args) {
  const int device = get_int(args, "--device", 0);
  const std::string mode = get(args, "--mode");
  const std::string handle_path = get(args, "--handle-file");
  const std::string offsets_path = get(args, "--offsets-file");
  const std::string schedule_path = get(args, "--schedule");
  const std::string ready_path = get(args, "--ready-file");
  const std::string start_path = get(args, "--start-file");
  const std::string output_path = get(args, "--output");
  if ((mode != "read" && mode != "compute" && mode != "sham") ||
      handle_path.empty() || schedule_path.empty() || ready_path.empty() ||
      start_path.empty() || output_path.empty() || (mode == "read" && offsets_path.empty()))
    throw std::runtime_error("Victim role has invalid arguments");
  check(hipSetDevice(device));
  const hipIpcMemHandle_t handle = read_ipc_handle(handle_path);
  uint32_t* input = nullptr;
  check(hipIpcOpenMemHandle(reinterpret_cast<void**>(&input), handle,
                            hipIpcMemLazyEnablePeerAccess));
  std::cout << "victim_device_ptr=" << static_cast<void*>(input) << '\n';
  std::vector<size_t> offsets;
  size_t* device_offsets = nullptr;
  if (mode == "read") {
    offsets = read_offset_list(offsets_path);
    load_device_offsets(offsets, &device_offsets);
  }
  unsigned long long* sink = nullptr;
  check(hipMalloc(&sink, kBlocks * kThreads * sizeof(unsigned long long)));
  hipStream_t stream{};
  check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));
  for (unsigned warm = 0; warm < 2 && mode != "sham"; ++warm) {
    if (mode == "read")
      hipLaunchKernelGGL(victim_read_kernel, dim3(kBlocks), dim3(kThreads), 0,
                         stream, input, device_offsets, offsets.size(), sink,
                         kVictimPasses);
    else
      hipLaunchKernelGGL(victim_compute_kernel, dim3(kBlocks), dim3(kThreads), 0,
                         stream, sink, kVictimPasses);
    check(hipGetLastError());
  }
  check(hipStreamSynchronize(stream));
  write_ready(ready_path);
  const double start_at = read_start_time(start_path);
  const std::vector<Slot> slots = read_schedule(schedule_path);
  std::ofstream output(output_path, std::ios::trunc);
  if (!output) throw std::runtime_error("Cannot create victim output");
  output << std::fixed << std::setprecision(9)
         << "slot,unix_start,unix_end,label,active,kernel_launches,mode\n";
  hipEvent_t done{};
  check(hipEventCreate(&done));
  for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
    const Slot& slot = slots[slot_index];
    const double slot_start = start_at + slot.begin;
    const double kernel_start = slot_start + 0.05;
    const double kernel_end = start_at + slot.end - 0.05;
    wait_until(kernel_start);
    unsigned long long launches = 0;
    if (slot.active && mode != "sham") {
      while (unix_seconds() < kernel_end) {
        if (mode == "read")
          hipLaunchKernelGGL(victim_read_kernel, dim3(kBlocks), dim3(kThreads), 0,
                             stream, input, device_offsets, offsets.size(), sink,
                             kVictimPasses);
        else
          hipLaunchKernelGGL(victim_compute_kernel, dim3(kBlocks), dim3(kThreads), 0,
                             stream, sink, kVictimPasses);
        check(hipGetLastError());
        ++launches;
        if ((launches & 15ull) == 0) {
          check(hipEventRecord(done, stream));
          check(hipEventSynchronize(done));
        }
      }
    }
    check(hipStreamSynchronize(stream));
    output << slot_index << ',' << slot_start << ',' << (start_at + slot.end)
           << ',' << slot.label << ',' << slot.active << ',' << launches << ','
           << mode << '\n';
    output.flush();
  }
  check(hipEventDestroy(done));
  check(hipStreamDestroy(stream));
  if (device_offsets) check(hipFree(device_offsets));
  check(hipFree(sink));
  check(hipIpcCloseMemHandle(input));
}

void print_help() {
  std::cout << "MI210 TCC same/different-group contention pilot\n"
            << "--role owner|calibrate|initialize|probe|victim|list\n"
            << "HIP IPC handle files keep one allocation fixed across phases.\n";
}

}  // namespace

int main(int argc, char** argv) {
  try {
    const auto args = parse_args(argc, argv);
    if (args.count("--help")) {
      print_help();
      return 0;
    }
    const std::string role = get(args, "--role");
    if (role == "list") {
      int count = 0;
      check(hipGetDeviceCount(&count));
      for (int device = 0; device < count; ++device) {
        hipDeviceProp_t prop{};
        char bdf[32]{};
        check(hipGetDeviceProperties(&prop, device));
        check(hipDeviceGetPCIBusId(bdf, sizeof(bdf), device));
        std::cout << "device=" << device << " bdf=" << bdf << " name=" << prop.name
                  << " arch=" << prop.gcnArchName << '\n';
      }
      return 0;
    }
    if (role == "owner") run_owner(args);
    else if (role == "calibrate") run_calibration(args);
    else if (role == "initialize") run_initialize(args);
    else if (role == "probe") run_probe(args);
    else if (role == "victim") run_victim(args);
    else throw std::runtime_error("Unknown --role; use --help");
  } catch (const std::exception& error) {
    std::cerr << "ERROR: " << error.what() << '\n';
    return 1;
  }
  return 0;
}

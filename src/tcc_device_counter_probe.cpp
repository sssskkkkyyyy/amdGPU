#include <hip/hip_runtime.h>
#include <hsa/hsa.h>

#include <rocprofiler-sdk/agent.h>
#include <rocprofiler-sdk/buffer.h>
#include <rocprofiler-sdk/counters.h>
#include <rocprofiler-sdk/device_counting_service.h>
#if __has_include(<rocprofiler-sdk/profile_config.h>)
#include <rocprofiler-sdk/profile_config.h>
#elif __has_include(<rocprofiler-sdk/deprecated/profile_config.h>)
// ROCprofiler-SDK 1.3 moved profile_config to the deprecated compatibility
// directory and forwards these calls to counter_config. Keep the old API here
// so the same sampler builds against ROCm 6.x and current ROCm Core SDKs.
#include <rocprofiler-sdk/deprecated/profile_config.h>
#else
#error "ROCprofiler-SDK profile_config compatibility header was not found"
#endif
#include <rocprofiler-sdk/registration.h>
#include <rocprofiler-sdk/rocprofiler.h>

#include <cerrno>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include <sys/types.h>
#include <unistd.h>

namespace {

rocprofiler_context_id_t g_context{};
rocprofiler_agent_id_t g_agent{};
rocprofiler_buffer_id_t g_buffer{};
rocprofiler_profile_config_id_t g_profile{};
bool g_context_started = false;
bool g_tool_initialized = false;
int g_device_ordinal = device_ordinal_from_environment();
rocprofiler_status_t g_device_profile_status = ROCPROFILER_STATUS_SUCCESS;
std::map<uint64_t, std::string> g_counter_names;
// The probe's force-configure callback has been observed to run before the
// main argument parser has installed a non-default --device ordinal. The
// environment override is available from static initialization onward, so
// both an early callback and the normal post-parse path see the same device.
int device_ordinal_from_environment() {
  const char* setting = std::getenv("TCC_DEVICE_ORDINAL");
  return (setting && *setting) ? std::atoi(setting) : 0;
}
std::set<std::string> g_requested_counters{
    "TCC_READ", "TCC_REQ", "TCC_BUSY"};

std::set<std::string> requested_counters_from_environment() {
  const char* setting = std::getenv("TCC_COUNTERS");
  if (!setting || !*setting) return g_requested_counters;
  std::set<std::string> result;
  std::stringstream stream(setting);
  std::string name;
  while (std::getline(stream, name, ',')) {
    if (!name.empty()) result.insert(name);
  }
  return result.empty() ? g_requested_counters : result;
}

struct CounterDimension {
  std::string name;
  rocprofiler_counter_dimension_id_t id{};
  size_t instance_size{};
};
struct WorkSlot {
  std::string label;
  double seconds = 0.0;
};
std::map<uint64_t, std::vector<CounterDimension>> g_counter_dimensions;
std::string g_init_error;

bool check_status(rocprofiler_status_t status, const char* what) {
  if (status == ROCPROFILER_STATUS_SUCCESS) return true;
  g_init_error = std::string(what) + " failed with ROCprofiler status " +
                 std::to_string(static_cast<int>(status));
  std::fprintf(stderr, "ERROR: %s\n", g_init_error.c_str());
  return false;
}

void set_device_profile(
    rocprofiler_context_id_t context_id, rocprofiler_agent_id_t,
    rocprofiler_agent_set_profile_callback_t set_config, void*) {
  g_device_profile_status = set_config(context_id, g_profile);
}

void discard_buffer_records(rocprofiler_context_id_t, rocprofiler_buffer_id_t,
                            rocprofiler_record_header_t**, size_t, void*,
                            uint64_t) {
  // Samples are written synchronously to output_records; the required SDK
  // buffer is drained here to avoid retaining a second copy.
}

int tool_initialize(rocprofiler_client_finalize_t, void*) {
  std::vector<rocprofiler_agent_v0_t> gpu_agents;
  auto agent_callback = [](rocprofiler_agent_version_t version,
                           const void** agents, size_t count, void* data) {
    if (version != ROCPROFILER_AGENT_INFO_VERSION_0)
      return ROCPROFILER_STATUS_ERROR;
    auto* output = static_cast<std::vector<rocprofiler_agent_v0_t>*>(data);
    for (size_t i = 0; i < count; ++i) {
      const auto* agent = static_cast<const rocprofiler_agent_v0_t*>(agents[i]);
      if (agent->type == ROCPROFILER_AGENT_TYPE_GPU) output->push_back(*agent);
    }
    return ROCPROFILER_STATUS_SUCCESS;
  };
  if (!check_status(rocprofiler_query_available_agents(
                        ROCPROFILER_AGENT_INFO_VERSION_0, agent_callback,
                        sizeof(rocprofiler_agent_t), &gpu_agents),
                    "query GPU agents"))
    return 1;
  if (g_device_ordinal < 0 ||
      static_cast<size_t>(g_device_ordinal) >= gpu_agents.size()) {
    g_init_error = "requested GPU ordinal is outside the visible GPU list";
    std::fprintf(stderr, "ERROR: %s (visible GPUs=%zu)\n", g_init_error.c_str(),
                 gpu_agents.size());
    return 1;
  }
  g_agent = gpu_agents[static_cast<size_t>(g_device_ordinal)].id;

  const auto wanted = requested_counters_from_environment();
  std::vector<rocprofiler_counter_id_t> selected;
  auto counter_callback = [](rocprofiler_agent_id_t,
                             rocprofiler_counter_id_t* counters, size_t count,
                             void* data) {
    auto* pair = static_cast<std::pair<std::set<std::string>,
                                       std::vector<rocprofiler_counter_id_t>>*>(data);
    auto* names = &pair->first;
    auto* ids = &pair->second;
    for (size_t i = 0; i < count; ++i) {
      rocprofiler_counter_info_v0_t info{};
      if (rocprofiler_query_counter_info(
              counters[i], ROCPROFILER_COUNTER_INFO_VERSION_0, &info) !=
          ROCPROFILER_STATUS_SUCCESS)
        continue;
      if (info.name && names->count(info.name)) {
        ids->push_back(counters[i]);
        g_counter_names[counters[i].handle] = info.name;
        auto dimension_callback = [](
            rocprofiler_counter_id_t,
            const rocprofiler_record_dimension_info_t* dimensions,
            size_t dimension_count, void* dimension_data) {
          auto* output = static_cast<std::vector<CounterDimension>*>(dimension_data);
          for (size_t j = 0; j < dimension_count; ++j) {
            output->push_back({dimensions[j].name ? dimensions[j].name : "",
                               dimensions[j].id,
                               static_cast<size_t>(dimensions[j].instance_size)});
          }
          return ROCPROFILER_STATUS_SUCCESS;
        };
        auto& dimensions = g_counter_dimensions[counters[i].handle];
        const auto dimension_status = rocprofiler_iterate_counter_dimensions(
            counters[i], dimension_callback, &dimensions);
        if (dimension_status != ROCPROFILER_STATUS_SUCCESS) {
          std::fprintf(stderr,
                       "WARNING: enumerate dimensions for %s failed with status %d\n",
                       info.name ? info.name : "unknown",
                       static_cast<int>(dimension_status));
        }
      }
    }
    return ROCPROFILER_STATUS_SUCCESS;
  };
  std::pair<std::set<std::string>, std::vector<rocprofiler_counter_id_t>> query{
      wanted, {}};
  if (!check_status(rocprofiler_iterate_agent_supported_counters(
                        g_agent, counter_callback, &query),
                    "query supported counters"))
    return 1;
  selected = std::move(query.second);
  if (selected.empty()) {
    g_init_error = "none of the requested TCC counters are available";
    std::fprintf(stderr, "ERROR: %s\n", g_init_error.c_str());
    return 1;
  }
  for (const auto& name : wanted) {
    const bool found = std::any_of(
        g_counter_names.begin(), g_counter_names.end(),
        [&name](const auto& item) { return item.second == name; });
    if (!found) {
      g_init_error = "requested TCC counter is unavailable: " + name;
      std::fprintf(stderr, "ERROR: %s\n", g_init_error.c_str());
      return 1;
    }
  }

  if (!check_status(rocprofiler_create_profile_config(
                        g_agent, selected.data(), selected.size(), &g_profile),
                    "create device counter profile"))
    return 1;
  if (!check_status(rocprofiler_create_context(&g_context), "create context"))
    return 1;
  if (!check_status(rocprofiler_create_buffer(
                        g_context, 4 * 1024 * 1024, 2 * 1024 * 1024,
                        ROCPROFILER_BUFFER_POLICY_LOSSLESS,
                        discard_buffer_records, nullptr, &g_buffer),
                    "create counter buffer"))
    return 1;
  if (!check_status(rocprofiler_configure_device_counting_service(
                        g_context, g_buffer, g_agent, set_device_profile,
                        nullptr),
                    "configure device counting"))
    return 1;
  // The context is started by main() after HSA/HIP initialization.  Starting
  // it here fails with "HSA is loaded" status 22 on ROCm 10.x.
  std::fprintf(stderr, "device_counter_ready device=%d selected=",
               g_device_ordinal);
  bool first = true;
  for (const auto& item : g_counter_names) {
    std::fprintf(stderr, "%s%s", first ? "" : ",", item.second.c_str());
    first = false;
  }
  std::fprintf(stderr, "\n");
  for (const auto& item : g_counter_dimensions) {
    const auto counter_name = g_counter_names.find(item.first);
    const char* name = counter_name == g_counter_names.end()
                           ? "unknown"
                           : counter_name->second.c_str();
    for (const auto& dimension : item.second) {
      std::fprintf(stderr,
                   "counter_dimension counter=%s name=%s id=%llu extent=%zu\n",
                   name, dimension.name.c_str(),
                   static_cast<unsigned long long>(dimension.id),
                   dimension.instance_size);
    }
  }
  g_tool_initialized = true;
  return 0;
}

void tool_finalize(void*) {
  if (g_context_started) {
    rocprofiler_stop_context(g_context);
    g_context_started = false;
  }
  if (g_buffer.handle != 0) {
    rocprofiler_flush_buffer(g_buffer);
    rocprofiler_destroy_buffer(g_buffer);
    g_buffer = {};
  }
  if (g_profile.handle != 0) rocprofiler_destroy_profile_config(g_profile);
}

}  // namespace

extern "C" rocprofiler_tool_configure_result_t* rocprofiler_configure(
    uint32_t, const char*, uint32_t priority, rocprofiler_client_id_t* client_id) {
  if (priority > 0) return nullptr;
  client_id->name = "MI210-TCC-device-counter-probe";
  static rocprofiler_tool_configure_result_t result{
      sizeof(rocprofiler_tool_configure_result_t), &tool_initialize,
      &tool_finalize, nullptr};
  return &result;
}

namespace {

struct StartTime {
  double wall_epoch;
  double steady_epoch;
  bool has_steady;
};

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

void write_capabilities(std::ostream& out) {
  out << "euid=" << static_cast<unsigned long>(geteuid()) << "\n";
  out << "egid=" << static_cast<unsigned long>(getegid()) << "\n";
  std::ifstream status("/proc/self/status");
  std::string line;
  while (std::getline(status, line)) {
    if (line.rfind("CapEff:", 0) == 0) out << line << "\n";
  }
}

__global__ void scope_read_working_set(const volatile uint32_t* input,
                                       uint64_t* partial, size_t elements) {
  const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  const size_t stride = static_cast<size_t>(gridDim.x) * blockDim.x;
  uint64_t sum = 0;
  // Match the existing read_t victim: four reads of each address before
  // advancing, followed by the same reduction/store traffic.
  for (size_t i = tid; i < elements; i += stride)
    for (int pass = 0; pass < 4; ++pass) sum += input[i];
  __shared__ uint64_t block_sum[256];
  block_sum[threadIdx.x] = sum;
  __syncthreads();
  for (unsigned int offset = blockDim.x / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset)
      block_sum[threadIdx.x] += block_sum[threadIdx.x + offset];
    __syncthreads();
  }
  if (threadIdx.x == 0) partial[blockIdx.x] = block_sum[0];
}

bool read_work_schedule(const std::string& path, std::vector<WorkSlot>& slots) {
  std::ifstream input(path);
  if (!input) return false;
  std::string line;
  std::getline(input, line);
  while (std::getline(input, line)) {
    const auto first = line.find(',');
    const auto second = first == std::string::npos
                            ? std::string::npos : line.find(',', first + 1);
    if (first == std::string::npos || second == std::string::npos) continue;
    const auto third = line.find(',', second + 1);
    const std::string label = line.substr(first + 1, second - first - 1);
    const std::string seconds = line.substr(
        second + 1, third == std::string::npos ? std::string::npos
                                               : third - second - 1);
    const double duration = std::atof(seconds.c_str());
    if ((label != "active" && label != "idle") || duration <= 0.0) return false;
    slots.push_back({label, duration});
  }
  return !slots.empty();
}

void run_local_workload(int device, const std::string& mode,
                        const std::vector<WorkSlot>& slots, double start_epoch,
                        uint32_t* input, uint64_t* partial, size_t elements,
                        unsigned int blocks, const std::string& log_path,
                        std::atomic<int>& worker_status) {
  if (hipSetDevice(device) != hipSuccess) {
    worker_status.store(1);
    return;
  }
  std::ofstream log(log_path, std::ios::out | std::ios::trunc);
  if (!log) {
    worker_status.store(2);
    return;
  }
  log << "slot,label,mode,begin_epoch_ns,end_epoch_ns,kernel_dispatches\n";
  const auto epoch = std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(start_epoch)));
  std::this_thread::sleep_until(epoch);
  auto slot_start = epoch;
  constexpr unsigned int kThreads = 256;
  for (size_t i = 0; i < slots.size(); ++i) {
    const auto slot_end = slot_start + std::chrono::duration_cast<
        std::chrono::system_clock::duration>(
            std::chrono::duration<double>(slots[i].seconds));
    std::this_thread::sleep_until(slot_start);
    const auto begin = std::chrono::system_clock::now();
    uint64_t dispatches = 0;
    if (mode == "read_t" && slots[i].label == "active") {
      do {
        hipLaunchKernelGGL(scope_read_working_set, dim3(blocks), dim3(kThreads),
                           0, 0, input, partial, elements);
        if (hipGetLastError() != hipSuccess ||
            hipDeviceSynchronize() != hipSuccess) {
          worker_status.store(3);
          return;
        }
        ++dispatches;
      } while (std::chrono::system_clock::now() < slot_end);
    } else {
      std::this_thread::sleep_until(slot_end);
    }
    const auto finish = std::chrono::system_clock::now();
    const auto begin_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                              begin.time_since_epoch()).count();
    const auto end_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                            finish.time_since_epoch()).count();
    log << i << ',' << slots[i].label << ',' << mode << ',' << begin_ns << ','
        << end_ns << ',' << dispatches << '\n';
    log.flush();
    slot_start = slot_end;
  }
}

}  // namespace

int main(int argc, char** argv) {
  int device = 0;
  double seconds = 16.0;
  int period_us = 100000;
  bool fast_sample = false;
  bool fast_instances = false;
  std::string counters_csv = "TCC_READ,TCC_REQ,TCC_BUSY";
  std::string output_path;
  std::string ready_path;
  std::string start_path;
  std::string local_mode;
  std::string schedule_path;
  std::string work_log_path;
  size_t working_set_bytes = 64ull * 1024 * 1024;
  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--device" && i + 1 < argc) device = std::atoi(argv[++i]);
    else if (arg == "--seconds" && i + 1 < argc) seconds = std::atof(argv[++i]);
    else if (arg == "--period-ms" && i + 1 < argc)
      period_us = std::atoi(argv[++i]) * 1000;
    else if (arg == "--period-us" && i + 1 < argc)
      period_us = std::atoi(argv[++i]);
    else if (arg == "--fast-sample") fast_sample = true;
    else if (arg == "--fast-instances") fast_instances = true;
    else if (arg == "--counters" && i + 1 < argc) counters_csv = argv[++i];
    else if (arg == "--out" && i + 1 < argc) output_path = argv[++i];
    else if (arg == "--ready-file" && i + 1 < argc) ready_path = argv[++i];
    else if (arg == "--start-file" && i + 1 < argc) start_path = argv[++i];
    else if (arg == "--local-mode" && i + 1 < argc) local_mode = argv[++i];
    else if (arg == "--schedule" && i + 1 < argc) schedule_path = argv[++i];
    else if (arg == "--work-log" && i + 1 < argc) work_log_path = argv[++i];
    else if (arg == "--working-set-bytes" && i + 1 < argc)
      working_set_bytes = std::strtoull(argv[++i], nullptr, 10);
    else {
      std::fprintf(stderr,
                   "usage: %s --device N --seconds S "
                   "(--period-ms MS | --period-us US) --out CSV "
                   "--ready-file PATH --start-file PATH "
                   "[--counters TCC_A,TCC_B] [--fast-sample|--fast-instances] "
                   "[--local-mode read_t|sham --schedule CSV --work-log CSV "
                   "--working-set-bytes N]\n", argv[0]);
      return 2;
    }
  }
  const char* env_device_ordinal = std::getenv("TCC_DEVICE_ORDINAL");
  if (env_device_ordinal && *env_device_ordinal) {
    const int env_device = std::atoi(env_device_ordinal);
    if (env_device != device)
      std::fprintf(stderr, "NOTE: TCC_DEVICE_ORDINAL=%d overrides --device %d\n",
                   env_device, device);
    device = env_device;
  }
  if (device < 0 || seconds <= 0.0 || period_us < 0 || output_path.empty() ||
      ready_path.empty() || start_path.empty()) {
    std::fprintf(stderr, "ERROR: invalid or missing argument\n");
    return 2;
  }
  g_requested_counters.clear();
  std::stringstream counter_stream(counters_csv);
  std::string counter_name;
  while (std::getline(counter_stream, counter_name, ',')) {
    if (!counter_name.empty()) g_requested_counters.insert(counter_name);
  }
  if (g_requested_counters.empty()) {
    std::fprintf(stderr, "ERROR: --counters must contain at least one name\n");
    return 2;
  }
  if (fast_sample && fast_instances) {
    std::fprintf(stderr, "ERROR: choose only one fast sampling mode\n");
    return 2;
  }
  if (fast_instances && g_requested_counters.size() != 1) {
    std::fprintf(stderr, "ERROR: --fast-instances requires exactly one counter\n");
    return 2;
  }
  if (!local_mode.empty() &&
      ((local_mode != "read_t" && local_mode != "sham") ||
       schedule_path.empty() || work_log_path.empty() ||
       working_set_bytes < (1ull << 20) || working_set_bytes > (64ull << 20) ||
       (working_set_bytes & (working_set_bytes - 1)))) {
    std::fprintf(stderr, "ERROR: invalid local workload options\n");
    return 2;
  }
  g_device_ordinal = device;

  // Record the sampler's effective credentials before profiler initialization:
  // initialization itself may fail due to the exact permission being measured.
  std::ofstream meta(output_path + ".meta.txt", std::ios::out | std::ios::trunc);
  if (!meta) {
    std::fprintf(stderr, "ERROR: cannot open metadata output\n");
    return 5;
  }
  write_capabilities(meta);
  meta << "device=" << device << "\nperiod_us=" << period_us
       << "\nperiod_ms=" << (static_cast<double>(period_us) / 1000.0)
       << "\nfast_sample=" << (fast_sample ? 1 : 0)
       << "\nfast_instances=" << (fast_instances ? 1 : 0) << "\n";
  meta << "counters=";
  bool first_counter = true;
  for (const auto& name : g_requested_counters) {
    meta << (first_counter ? "" : ",") << name;
    first_counter = false;
  }
  meta << "\n";
  meta.flush();

  const auto configured = rocprofiler_force_configure(&rocprofiler_configure);
  if (!g_tool_initialized) {
    std::fprintf(stderr, "ERROR: device counter tool initialization failed, "
                         "status=%d detail=%s\n",
                 static_cast<int>(configured), g_init_error.c_str());
    return 3;
  }
  if (configured != ROCPROFILER_STATUS_SUCCESS) {
    std::fprintf(stderr,
                 "WARNING: force-configure returned status=%d; continuing\n",
                 static_cast<int>(configured));
  }

  // Load HSA/HIP only after force-configure has registered the tool.  Starting
  // the device-counting context before this point fails with status 22 on
  // ROCm 10.x; starting it before force-configure fails to register the tool.
  const hsa_status_t hsa_init_status = hsa_init();
  if (hsa_init_status != HSA_STATUS_SUCCESS) {
    std::fprintf(stderr, "ERROR: hsa_init after force-configure: status=%d\n",
                 static_cast<int>(hsa_init_status));
    return 4;
  }
  const hipError_t hip_init_status = hipInit(0);
  if (hip_init_status != hipSuccess) {
    std::fprintf(stderr, "ERROR: hipInit after force-configure: %s\n",
                 hipGetErrorString(hip_init_status));
    return 4;
  }
  int visible_gpu_count = 0;
  const hipError_t device_count_status = hipGetDeviceCount(&visible_gpu_count);
  if (device_count_status != hipSuccess || device >= visible_gpu_count) {
    std::fprintf(stderr,
                 "ERROR: HIP device enumeration after force-configure failed: "
                 "status=%s visible_gpus=%d requested_device=%d\n",
                 hipGetErrorString(device_count_status), visible_gpu_count, device);
    return 4;
  }
  const hipError_t hip_status = hipSetDevice(device);
  if (hip_status != hipSuccess) {
    std::fprintf(stderr, "ERROR: hipSetDevice(%d): %s\n", device,
                 hipGetErrorString(hip_status));
    return 4;
  }
  if (!check_status(rocprofiler_start_context(g_context), "start context"))
    return 3;
  g_context_started = true;
  if (!check_status(g_device_profile_status, "set device profile")) return 3;
  std::vector<WorkSlot> work_slots;
  uint32_t* local_input = nullptr;
  uint64_t* local_partial = nullptr;
  size_t local_elements = 0;
  unsigned int local_blocks = 0;
  if (!local_mode.empty()) {
    if (!read_work_schedule(schedule_path, work_slots)) {
      std::fprintf(stderr, "ERROR: cannot read local schedule %s\n",
                   schedule_path.c_str());
      return 2;
    }
    constexpr unsigned int kThreads = 256;
    local_elements = working_set_bytes / sizeof(uint32_t);
    local_blocks = static_cast<unsigned int>(std::min<size_t>(
        (local_elements + kThreads - 1) / kThreads, 4096));
    if (hipMalloc(&local_input, working_set_bytes) != hipSuccess ||
        hipMalloc(&local_partial, local_blocks * sizeof(uint64_t)) != hipSuccess ||
        hipMemset(local_input, 1, working_set_bytes) != hipSuccess ||
        hipMemset(local_partial, 0, local_blocks * sizeof(uint64_t)) != hipSuccess ||
        hipDeviceSynchronize() != hipSuccess) {
      std::fprintf(stderr, "ERROR: local workload allocation/init failed\n");
      return 4;
    }
  }

  std::ofstream output(output_path, std::ios::out | std::ios::trunc);
  if (!output) {
    std::fprintf(stderr, "ERROR: cannot open output CSV: %s\n", output_path.c_str());
    return 5;
  }
  output << "sample,epoch_ns,counter,record_index,dimensions,value,"
            "record_id,dimension_query_status,dimension_zero_probe,"
            "sample_begin_steady_ns,sample_end_steady_ns,sample_call_ns,"
            "sample_start_interval_ns\n";
  std::ofstream ready(ready_path);
  ready << "ready\n";
  ready.close();

  const StartTime start_time = wait_for_start_file(start_path);
  const double start_epoch = start_time.wall_epoch;
  const auto steady_now = std::chrono::steady_clock::now();
  std::chrono::steady_clock::time_point start_steady;
  if (start_time.has_steady) {
    start_steady = std::chrono::steady_clock::time_point(
        std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(start_time.steady_epoch)));
  } else {
    // Backward compatibility with old single-number start files.
    const double wall_now = static_cast<double>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count()) / 1e9;
    start_steady = steady_now + std::chrono::duration_cast<
        std::chrono::steady_clock::duration>(
        std::chrono::duration<double>(start_epoch - wall_now));
  }
  wait_until_steady(start_steady, true);
  const auto end = start_steady + std::chrono::duration_cast<
                                  std::chrono::steady_clock::duration>(
                                  std::chrono::duration<double>(seconds));

  std::atomic<int> worker_status{0};
  std::thread local_worker;
  if (!local_mode.empty()) {
    local_worker = std::thread(run_local_workload, device, local_mode,
                               std::cref(work_slots), start_epoch, local_input,
                               local_partial, local_elements, local_blocks,
                               work_log_path, std::ref(worker_status));
  }

  std::vector<rocprofiler_record_counter_t> records(
      std::max<size_t>(256, g_counter_names.size() * 64));
  uint64_t sample = 0;
  std::chrono::steady_clock::time_point previous_sample_begin{};
  while (std::chrono::steady_clock::now() < end) {
    const auto sample_begin_steady = std::chrono::steady_clock::now();
    const auto sample_begin_steady_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            sample_begin_steady.time_since_epoch()).count();
    const auto sample_start_interval_ns = sample == 0
        ? 0
        : std::chrono::duration_cast<std::chrono::nanoseconds>(
              sample_begin_steady - previous_sample_begin).count();
    previous_sample_begin = sample_begin_steady;
    size_t record_count = records.size();
    rocprofiler_user_data_t user_data{};
    const auto status = rocprofiler_sample_device_counting_service(
        g_context, user_data, static_cast<rocprofiler_counter_flag_t>(0),
        records.data(), &record_count);
    const auto sample_end_steady = std::chrono::steady_clock::now();
    const auto sample_end_steady_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            sample_end_steady.time_since_epoch()).count();
    const auto sample_call_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            sample_end_steady - sample_begin_steady).count();
    const auto now = std::chrono::system_clock::now();
    const auto epoch_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                              now.time_since_epoch()).count();
    if (status != ROCPROFILER_STATUS_SUCCESS) {
      std::fprintf(stderr, "ERROR: sample %llu failed with status %d\n",
                   static_cast<unsigned long long>(sample),
                   static_cast<int>(status));
      output.flush();
      if (local_worker.joinable()) local_worker.join();
      if (local_partial) hipFree(local_partial);
      if (local_input) hipFree(local_input);
      return 6;
    }
    if (fast_sample && g_counter_names.size() == 1) {
      double aggregate_value = 0.0;
      for (size_t i = 0; i < record_count; ++i)
        aggregate_value += records[i].counter_value;
      output << sample << ',' << epoch_ns << ','
             << g_counter_names.begin()->second << ",-1,aggregate_records="
             << record_count << ','
             << aggregate_value << ",0,not_queried,not_queried,"
             << sample_begin_steady_ns << ',' << sample_end_steady_ns << ','
             << sample_call_ns << ',' << sample_start_interval_ns << '\n';
    } else for (size_t i = 0; i < record_count; ++i) {
      rocprofiler_counter_id_t counter_id{};
      std::string name = "unknown";
      const bool infer_single_counter =
          (fast_sample || fast_instances) && g_counter_names.size() == 1;
      rocprofiler_status_t counter_id_status = ROCPROFILER_STATUS_SUCCESS;
      if (infer_single_counter) {
        counter_id.handle = g_counter_names.begin()->first;
        name = g_counter_names.begin()->second;
      } else {
        counter_id_status =
            rocprofiler_query_record_counter_id(records[i].id, &counter_id);
      }
      if (counter_id_status == ROCPROFILER_STATUS_SUCCESS) {
        if (!infer_single_counter) {
          auto found = g_counter_names.find(counter_id.handle);
          if (found != g_counter_names.end()) name = found->second;
          else {
            rocprofiler_counter_info_v0_t info{};
            if (rocprofiler_query_counter_info(
                    counter_id, ROCPROFILER_COUNTER_INFO_VERSION_0, &info) ==
                    ROCPROFILER_STATUS_SUCCESS && info.name)
              name = info.name;
          }
        }
      }
      std::string dimensions = fast_instances
          ? "VECTOR_SLOT=" + std::to_string(i)
          : "none";
      std::string dimension_query_statuses = "none";
      std::string dimension_zero_probes = "none";
      if (counter_id_status == ROCPROFILER_STATUS_SUCCESS && fast_instances) {
        dimension_query_statuses = "DIMENSION_INSTANCE:not_enumerated";
        dimension_zero_probes = "not_queried";
        auto found = g_counter_dimensions.find(counter_id.handle);
        if (found != g_counter_dimensions.end()) {
          for (const auto& dimension : found->second) {
            if (dimension.name != "DIMENSION_INSTANCE") continue;
            size_t position = 0;
            const auto query_status = rocprofiler_query_record_dimension_position(
                records[i].id, dimension.id, &position);
            dimensions += ";" + dimension.name + "=" +
                (query_status == ROCPROFILER_STATUS_SUCCESS
                     ? std::to_string(position)
                     : std::string("error"));
            dimension_query_statuses = dimension.name + ":" +
                std::to_string(static_cast<int>(query_status));
            dimension_zero_probes = "not_queried";
            break;
          }
        }
      } else if (counter_id_status == ROCPROFILER_STATUS_SUCCESS && !fast_sample) {
        auto found = g_counter_dimensions.find(counter_id.handle);
        if (found != g_counter_dimensions.end() && !found->second.empty()) {
          dimensions.clear();
          dimension_query_statuses.clear();
          dimension_zero_probes.clear();
          for (size_t dimension_index = 0;
               dimension_index < found->second.size(); ++dimension_index) {
            size_t position = 0;
            size_t zero_position = 0;
            const auto& dimension = found->second[dimension_index];
            const auto query_status = rocprofiler_query_record_dimension_position(
                records[i].id, dimension.id, &position);
            const auto zero_query_status =
                rocprofiler_query_record_dimension_position(
                    records[i].id,
                    static_cast<rocprofiler_counter_dimension_id_t>(0),
                    &zero_position);
            if (dimension_index) {
              dimensions += ';';
              dimension_query_statuses += ';';
              dimension_zero_probes += ';';
            }
            dimensions += dimension.name + '=';
            if (query_status == ROCPROFILER_STATUS_SUCCESS) {
              dimensions += std::to_string(position);
            } else {
              dimensions += "error";
            }
            dimension_query_statuses += dimension.name + ':' +
                std::to_string(static_cast<int>(query_status));
            dimension_zero_probes += dimension.name + ':' +
                std::to_string(static_cast<int>(zero_query_status)) + '=' +
                (zero_query_status == ROCPROFILER_STATUS_SUCCESS
                     ? std::to_string(zero_position)
                     : std::string("error"));
          }
        }
      }
      output << sample << ',' << epoch_ns << ',' << name << ',' << i << ','
             << dimensions << ',' << records[i].counter_value << ','
             << static_cast<unsigned long long>(records[i].id) << ','
             << dimension_query_statuses << ',' << dimension_zero_probes << ','
             << sample_begin_steady_ns << ',' << sample_end_steady_ns
             << ',' << sample_call_ns << ',' << sample_start_interval_ns << '\n';
    }
    if ((!fast_sample && !fast_instances) || sample % 20 == 19)
      output.flush();
    ++sample;
    std::this_thread::sleep_for(std::chrono::microseconds(period_us));
  }
  if (local_worker.joinable()) local_worker.join();
  if (worker_status.load() != 0) {
    std::fprintf(stderr, "ERROR: local workload thread failed status=%d\n",
                 worker_status.load());
    return 7;
  }
  if (local_partial) hipFree(local_partial);
  if (local_input) hipFree(local_input);
  std::fprintf(stderr, "status=complete samples=%llu\n",
               static_cast<unsigned long long>(sample));
  return 0;
}

#include <hip/hip_runtime.h>

#include <rocprofiler-sdk/agent.h>
#include <rocprofiler-sdk/buffer.h>
#include <rocprofiler-sdk/counters.h>
#include <rocprofiler-sdk/device_counting_service.h>
#include <rocprofiler-sdk/profile_config.h>
#include <rocprofiler-sdk/registration.h>
#include <rocprofiler-sdk/rocprofiler.h>

#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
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
int g_device_ordinal = 0;
rocprofiler_status_t g_device_profile_status = ROCPROFILER_STATUS_SUCCESS;
std::map<uint64_t, std::string> g_counter_names;
struct CounterDimension {
  std::string name;
  rocprofiler_counter_dimension_id_t id{};
  size_t instance_size{};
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

  const std::set<std::string> wanted{"TCC_READ", "TCC_REQ", "TCC_BUSY"};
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
    g_init_error = "none of TCC_READ/TCC_REQ/TCC_BUSY are available";
    std::fprintf(stderr, "ERROR: %s\n", g_init_error.c_str());
    return 1;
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
  if (!check_status(rocprofiler_start_context(g_context), "start context"))
    return 1;
  g_context_started = true;
  if (!check_status(g_device_profile_status, "set device profile")) return 1;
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

double wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double start = 0.0;
    if (input >> start) return start;
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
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

}  // namespace

int main(int argc, char** argv) {
  int device = 0;
  double seconds = 16.0;
  int period_ms = 100;
  std::string output_path;
  std::string ready_path;
  std::string start_path;
  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--device" && i + 1 < argc) device = std::atoi(argv[++i]);
    else if (arg == "--seconds" && i + 1 < argc) seconds = std::atof(argv[++i]);
    else if (arg == "--period-ms" && i + 1 < argc) period_ms = std::atoi(argv[++i]);
    else if (arg == "--out" && i + 1 < argc) output_path = argv[++i];
    else if (arg == "--ready-file" && i + 1 < argc) ready_path = argv[++i];
    else if (arg == "--start-file" && i + 1 < argc) start_path = argv[++i];
    else {
      std::fprintf(stderr,
                   "usage: %s --device N --seconds S --period-ms MS --out CSV "
                   "--ready-file PATH --start-file PATH\n", argv[0]);
      return 2;
    }
  }
  if (device < 0 || seconds <= 0.0 || period_ms < 10 || output_path.empty() ||
      ready_path.empty() || start_path.empty()) {
    std::fprintf(stderr, "ERROR: invalid or missing argument\n");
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
  meta << "device=" << device << "\nperiod_ms=" << period_ms << "\n";
  meta.flush();

  const auto configured = rocprofiler_force_configure(&rocprofiler_configure);
  if (configured != ROCPROFILER_STATUS_SUCCESS || !g_context_started) {
    std::fprintf(stderr, "ERROR: device counter tool initialization failed, "
                         "status=%d detail=%s\n",
                 static_cast<int>(configured), g_init_error.c_str());
    return 3;
  }
  const hipError_t hip_status = hipSetDevice(device);
  if (hip_status != hipSuccess) {
    std::fprintf(stderr, "ERROR: hipSetDevice(%d): %s\n", device,
                 hipGetErrorString(hip_status));
    return 4;
  }

  std::ofstream output(output_path, std::ios::out | std::ios::trunc);
  if (!output) {
    std::fprintf(stderr, "ERROR: cannot open output CSV: %s\n", output_path.c_str());
    return 5;
  }
  output << "sample,epoch_ns,counter,record_index,dimensions,value,"
            "record_id,dimension_query_status,dimension_zero_probe\n";
  std::ofstream ready(ready_path);
  ready << "ready\n";
  ready.close();

  const double start_epoch = wait_for_start_file(start_path);
  const auto start = std::chrono::system_clock::time_point(
      std::chrono::duration_cast<std::chrono::system_clock::duration>(
          std::chrono::duration<double>(start_epoch)));
  std::this_thread::sleep_until(start);
  const auto end = start + std::chrono::duration_cast<
                                std::chrono::system_clock::duration>(
                                std::chrono::duration<double>(seconds));

  std::vector<rocprofiler_record_counter_t> records(256);
  uint64_t sample = 0;
  while (std::chrono::system_clock::now() < end) {
    size_t record_count = records.size();
    rocprofiler_user_data_t user_data{};
    const auto status = rocprofiler_sample_device_counting_service(
        g_context, user_data, static_cast<rocprofiler_counter_flag_t>(0),
        records.data(), &record_count);
    const auto now = std::chrono::system_clock::now();
    const auto epoch_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                              now.time_since_epoch()).count();
    if (status != ROCPROFILER_STATUS_SUCCESS) {
      std::fprintf(stderr, "ERROR: sample %llu failed with status %d\n",
                   static_cast<unsigned long long>(sample),
                   static_cast<int>(status));
      output.flush();
      return 6;
    }
    for (size_t i = 0; i < record_count; ++i) {
      rocprofiler_counter_id_t counter_id{};
      std::string name = "unknown";
      const auto counter_id_status =
          rocprofiler_query_record_counter_id(records[i].id, &counter_id);
      if (counter_id_status == ROCPROFILER_STATUS_SUCCESS) {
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
      std::string dimensions = "none";
      std::string dimension_query_statuses = "none";
      std::string dimension_zero_probes = "none";
      if (counter_id_status == ROCPROFILER_STATUS_SUCCESS) {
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
             << dimension_query_statuses << ',' << dimension_zero_probes << '\n';
    }
    output.flush();
    ++sample;
    std::this_thread::sleep_for(std::chrono::milliseconds(period_ms));
  }
  std::fprintf(stderr, "status=complete samples=%llu\n",
               static_cast<unsigned long long>(sample));
  return 0;
}

#include <rocprofiler-sdk/agent.h>
#include <rocprofiler-sdk/counters.h>
#include <rocprofiler-sdk/registration.h>
#include <rocprofiler-sdk/rocprofiler.h>

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <utility>
#include <vector>

namespace {

int g_device = 0;
std::string g_output_path;
bool g_inventory_written = false;
std::string g_error;

struct CounterRow {
  std::string name;
  std::string description;
  std::string block;
  std::string expression;
  std::string dimensions;
  uint64_t id = 0;
  size_t instances = 0;
  bool is_constant = false;
  bool is_derived = false;
};

std::string csv_escape(const std::string& value) {
  std::string escaped = "\"";
  for (char ch : value) {
    if (ch == '"') escaped += '"';
    escaped += ch;
  }
  escaped += '"';
  return escaped;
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
  auto status = rocprofiler_query_available_agents(
      ROCPROFILER_AGENT_INFO_VERSION_0, agent_callback,
      sizeof(rocprofiler_agent_t), &gpu_agents);
  if (status != ROCPROFILER_STATUS_SUCCESS) {
    g_error = "query_available_agents status=" +
              std::to_string(static_cast<int>(status));
    return 1;
  }
  if (g_device < 0 || static_cast<size_t>(g_device) >= gpu_agents.size()) {
    g_error = "device ordinal outside visible GPU list; visible=" +
              std::to_string(gpu_agents.size());
    return 1;
  }

  const auto agent_id = gpu_agents[static_cast<size_t>(g_device)].id;
  std::vector<CounterRow> rows;
  auto counter_callback = [](rocprofiler_agent_id_t agent,
                             rocprofiler_counter_id_t* counters, size_t count,
                             void* data) {
    auto* output = static_cast<std::vector<CounterRow>*>(data);
    for (size_t i = 0; i < count; ++i) {
      rocprofiler_counter_info_v0_t info{};
      if (rocprofiler_query_counter_info(
              counters[i], ROCPROFILER_COUNTER_INFO_VERSION_0, &info) !=
              ROCPROFILER_STATUS_SUCCESS ||
          !info.name)
        continue;
      CounterRow row;
      row.name = info.name;
      row.description = info.description ? info.description : "";
      row.block = info.block ? info.block : "";
      row.expression = info.expression ? info.expression : "";
      row.id = counters[i].handle;
      row.is_constant = info.is_constant;
      row.is_derived = info.is_derived;
      (void) rocprofiler_query_counter_instance_count(agent, counters[i],
                                                       &row.instances);
      auto dimension_callback = [](
          rocprofiler_counter_id_t,
          const rocprofiler_record_dimension_info_t* dimensions,
          size_t dimension_count, void* dimension_data) {
        auto* output = static_cast<std::string*>(dimension_data);
        for (size_t j = 0; j < dimension_count; ++j) {
          if (!output->empty()) *output += ';';
          *output += dimensions[j].name ? dimensions[j].name : "unknown";
          *output += '=';
          *output += std::to_string(dimensions[j].instance_size);
        }
        return ROCPROFILER_STATUS_SUCCESS;
      };
      (void) rocprofiler_iterate_counter_dimensions(
          counters[i], dimension_callback, &row.dimensions);
      output->push_back(std::move(row));
    }
    return ROCPROFILER_STATUS_SUCCESS;
  };
  status = rocprofiler_iterate_agent_supported_counters(
      agent_id, counter_callback, &rows);
  if (status != ROCPROFILER_STATUS_SUCCESS) {
    g_error = "iterate_agent_supported_counters status=" +
              std::to_string(static_cast<int>(status));
    return 1;
  }

  std::ofstream output(g_output_path);
  if (!output) {
    g_error = "cannot open output CSV: " + g_output_path;
    return 1;
  }
  output << "device_ordinal,agent_id,counter_id,counter_name,instance_count,"
            "block,description,expression,is_derived,is_constant,dimensions\n";
  for (const auto& row : rows) {
    output << g_device << ',' << agent_id.handle << ',' << row.id << ','
           << csv_escape(row.name) << ',' << row.instances << ','
           << csv_escape(row.block) << ',' << csv_escape(row.description) << ','
           << csv_escape(row.expression) << ',' << (row.is_derived ? 1 : 0)
           << ',' << (row.is_constant ? 1 : 0) << ','
           << csv_escape(row.dimensions) << '\n';
  }
  g_inventory_written = !rows.empty();
  if (!g_inventory_written) g_error = "SDK returned zero counters for agent";
  return g_inventory_written ? 0 : 1;
}

void tool_finalize(void*) {}

}  // namespace

extern "C" rocprofiler_tool_configure_result_t* rocprofiler_configure(
    uint32_t, const char*, uint32_t priority, rocprofiler_client_id_t* client_id) {
  if (priority > 0) return nullptr;
  client_id->name = "MI210-TCC-counter-inventory";
  static rocprofiler_tool_configure_result_t result{
      sizeof(rocprofiler_tool_configure_result_t), &tool_initialize,
      &tool_finalize, nullptr};
  return &result;
}

int main(int argc, char** argv) {
  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    if (arg == "--device" && i + 1 < argc)
      g_device = std::atoi(argv[++i]);
    else if (arg == "--out" && i + 1 < argc)
      g_output_path = argv[++i];
    else {
      std::fprintf(stderr, "usage: %s --device N --out CSV\n", argv[0]);
      return 2;
    }
  }
  if (g_device < 0 || g_output_path.empty()) {
    std::fprintf(stderr, "ERROR: invalid or missing argument\n");
    return 2;
  }
  const auto status = rocprofiler_force_configure(&rocprofiler_configure);
  if (status != ROCPROFILER_STATUS_SUCCESS || !g_inventory_written) {
    std::fprintf(stderr, "ERROR: %s (configure_status=%d)\n",
                 g_error.empty() ? "inventory initialization failed" : g_error.c_str(),
                 static_cast<int>(status));
    return 1;
  }
  std::fprintf(stderr, "inventory_complete device=%d\n", g_device);
  return 0;
}

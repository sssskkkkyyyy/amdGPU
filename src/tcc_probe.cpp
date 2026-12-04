#include <hip/hip_runtime.h>

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

namespace {
constexpr int kCandidates = 32;
constexpr size_t kCandidateSpacing = 256;
constexpr size_t kProbeStride = 8192;
constexpr int kRingNodes = 512;
constexpr int kProbeSteps = 2048;
constexpr size_t kVictimAddresses = 2048;
constexpr unsigned kVictimPasses = 64;

void check(hipError_t status) {
    if (status != hipSuccess) throw std::runtime_error(hipGetErrorString(status));
}

template <typename T>
void device_malloc(T** pointer, size_t bytes) {
    check(hipMalloc(reinterpret_cast<void**>(pointer), bytes));
}

double unix_seconds() {
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

void wait_until(double target) {
    while (true) {
        const double remaining = target - unix_seconds();
        if (remaining <= 0) return;
        std::this_thread::sleep_for(std::chrono::duration<double>(remaining > 0.05 ? 0.025 : remaining / 2));
    }
}

std::unordered_map<std::string, std::string> arguments(int argc, char** argv) {
    std::unordered_map<std::string, std::string> result;
    for (int i = 1; i < argc; ++i) {
        const std::string key(argv[i]);
        if (key == "--help" || key == "--list") {
            result[key] = "1";
            continue;
        }
        if (key.rfind("--", 0) != 0 || i + 1 >= argc) throw std::runtime_error("Expected --key value arguments");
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
    std::getline(input, line);  // header
    std::vector<Slot> slots;
    while (std::getline(input, line)) {
        if (line.empty()) continue;
        std::stringstream row(line);
        std::string field;
        Slot slot{};
        if (!std::getline(row, field, ',')) throw std::runtime_error("Malformed schedule row");
        slot.begin = std::stod(field);
        if (!std::getline(row, field, ',')) throw std::runtime_error("Malformed schedule row");
        slot.end = std::stod(field);
        if (!std::getline(row, field, ',')) throw std::runtime_error("Malformed schedule row");
        slot.label = std::stoi(field);
        if (!std::getline(row, field, ',')) throw std::runtime_error("Malformed schedule row");
        slot.active = std::stoi(field);
        slots.push_back(slot);
    }
    if (slots.empty()) throw std::runtime_error("Schedule has no slots");
    return slots;
}

double read_start_time(const std::string& path) {
    const double deadline = unix_seconds() + 120.0;
    while (unix_seconds() < deadline) {
        std::ifstream input(path);
        double value = 0;
        if (input >> value) return value;
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    throw std::runtime_error("Timed out waiting for shared start file: " + path);
}

__global__ void pointer_probe(const char* base, unsigned int* sink, int candidate,
                             int ring_nodes, int steps) {
    const int lane = threadIdx.x;
    unsigned int node = (static_cast<unsigned int>(lane) * 73u + 19u) % ring_nodes;
    const char* candidate_base = base + static_cast<size_t>(candidate) * kCandidateSpacing;
    for (int step = 0; step < steps; ++step) {
        const auto* address = reinterpret_cast<const volatile unsigned int*>(
            candidate_base + static_cast<size_t>(node) * kProbeStride);
        node = *address;
    }
    sink[lane] = node;
}

__global__ void victim_read(const char* base, unsigned long long* sink,
                            size_t bytes, int candidate, unsigned passes) {
    const size_t stride_words = kProbeStride / sizeof(unsigned int);
    const size_t offset_words = static_cast<size_t>(candidate) * kCandidateSpacing / sizeof(unsigned int);
    const size_t available = (bytes - static_cast<size_t>(candidate) * kCandidateSpacing) / kProbeStride;
    const size_t count = available < kVictimAddresses ? available : kVictimAddresses;
    const size_t tid = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
    const size_t threads = static_cast<size_t>(gridDim.x) * blockDim.x;
    const auto* data = reinterpret_cast<const volatile unsigned int*>(base);
    unsigned long long sum = 0;
    for (unsigned pass = 0; pass < passes; ++pass) {
        for (size_t i = tid; i < count; i += threads) {
            sum += data[offset_words + i * stride_words];
        }
    }
    sink[blockIdx.x * blockDim.x + threadIdx.x] = sum;
}

void print_help() {
    std::cout << "TCC/L2 cross-process probe\n"
              << "--role probe|victim --device N --mode read|sham --victim-offset N\n"
              << "--schedule CSV --ready-file PATH --start-file PATH --output CSV\n"
              << "--bytes N --sample-period-ms N --guard-seconds N --seed N\n"
              << "--list prints HIP devices\n";
}

}  // namespace

int main(int argc, char** argv) {
    try {
        const auto args = arguments(argc, argv);
        if (args.count("--help")) {
            print_help();
            return 0;
        }
        if (args.count("--list")) {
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

        const std::string role = get(args, "--role");
        const std::string mode = get(args, "--mode", "read");
        const int device = get_int(args, "--device", 0);
        const int victim_offset = get_int(args, "--victim-offset", 0);
        const int seed = get_int(args, "--seed", 1);
        const int sample_period_ms = get_int(args, "--sample-period-ms", 2);
        const double guard_seconds = get_double(args, "--guard-seconds", 0.15);
        const size_t bytes = static_cast<size_t>(std::stoull(get(args, "--bytes", std::to_string(64 * 1024 * 1024ULL))));
        const std::string schedule_path = get(args, "--schedule");
        const std::string ready_path = get(args, "--ready-file");
        const std::string start_path = get(args, "--start-file");
        const std::string output_path = get(args, "--output");
        if ((role != "probe" && role != "victim") || (mode != "read" && mode != "sham") ||
            victim_offset < 0 || victim_offset >= kCandidates || sample_period_ms < 1 ||
            guard_seconds < 0 ||
            bytes < 16 * 1024 * 1024 || schedule_path.empty() || ready_path.empty() ||
            start_path.empty() || output_path.empty()) {
            throw std::runtime_error("Invalid arguments; use --help");
        }
        if (role == "victim" && mode == "read" && bytes < (victim_offset + 1) * kCandidateSpacing + kProbeStride) {
            throw std::runtime_error("Victim buffer too small for selected offset");
        }

        check(hipSetDevice(device));
        const std::vector<Slot> slots = read_schedule(schedule_path);
        hipStream_t stream{};
        check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));

        char* probe_buffer = nullptr;
        unsigned int* probe_sink = nullptr;
        char* victim_buffer = nullptr;
        unsigned long long* victim_sink = nullptr;
        hipEvent_t event_begin{}, event_end{};
        if (role == "probe") {
            const size_t probe_bytes = static_cast<size_t>(kRingNodes) * kProbeStride;
            std::vector<unsigned int> host(probe_bytes / sizeof(unsigned int), 0);
            std::vector<unsigned int> permutation(kRingNodes);
            for (int i = 0; i < kRingNodes; ++i) permutation[i] = static_cast<unsigned int>(i);
            // A deterministic, nonsequential cycle reduces the chance that hardware prefetch dominates.
            for (int i = kRingNodes - 1; i > 0; --i) {
                const int j = (i * 109 + seed * 37 + 17) % (i + 1);
                std::swap(permutation[i], permutation[j]);
            }
            for (int candidate = 0; candidate < kCandidates; ++candidate) {
                for (int position = 0; position < kRingNodes; ++position) {
                    const unsigned int node = permutation[position];
                    const size_t byte_offset = static_cast<size_t>(candidate) * kCandidateSpacing +
                                               static_cast<size_t>(node) * kProbeStride;
                    host[byte_offset / sizeof(unsigned int)] = permutation[(position + 1) % kRingNodes];
                }
            }
            device_malloc(&probe_buffer, probe_bytes);
            check(hipMemcpy(probe_buffer, host.data(), probe_bytes, hipMemcpyHostToDevice));
            device_malloc(&probe_sink, 64 * sizeof(unsigned int));
            check(hipEventCreate(&event_begin));
            check(hipEventCreate(&event_end));
            for (int candidate = 0; candidate < kCandidates; ++candidate) {
                hipLaunchKernelGGL(pointer_probe, dim3(1), dim3(64), 0, stream,
                                   probe_buffer, probe_sink, candidate, kRingNodes, kProbeSteps);
                check(hipGetLastError());
            }
            check(hipStreamSynchronize(stream));
        } else if (mode == "read") {
            device_malloc(&victim_buffer, bytes);
            check(hipMemset(victim_buffer, 0x5a, bytes));
            device_malloc(&victim_sink, 256 * 256 * sizeof(unsigned long long));
            hipLaunchKernelGGL(victim_read, dim3(256), dim3(256), 0, stream,
                               victim_buffer, victim_sink, bytes, victim_offset, kVictimPasses);
            check(hipGetLastError());
            check(hipStreamSynchronize(stream));
        }
        check(hipStreamSynchronize(stream));

        {
            std::ofstream ready(ready_path, std::ios::trunc);
            if (!ready) throw std::runtime_error("Cannot create ready file: " + ready_path);
            ready << "ready\n";
        }
        const double start_at = read_start_time(start_path);

        std::ofstream output(output_path, std::ios::trunc);
        if (!output) throw std::runtime_error("Cannot create output: " + output_path);
        output << std::fixed << std::setprecision(9);
        if (role == "probe") {
            output << "sample,unix_start,unix_end,slot,label,active,probe_offset_index,probe_offset_bytes,elapsed_us\n";
            unsigned long long sample = 0;
            for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
                const Slot& slot = slots[slot_index];
                const double slot_start = start_at + slot.begin;
                const double sample_start = slot_start + guard_seconds;
                const double sample_end = start_at + slot.end - guard_seconds;
                wait_until(sample_start);
                while (unix_seconds() < sample_end) {
                    const double before = unix_seconds();
                    const int candidate = static_cast<int>((sample * 13ULL + static_cast<unsigned>(seed)) % kCandidates);
                    check(hipEventRecord(event_begin, stream));
                    hipLaunchKernelGGL(pointer_probe, dim3(1), dim3(64), 0, stream,
                                       probe_buffer, probe_sink, candidate, kRingNodes, kProbeSteps);
                    check(hipGetLastError());
                    check(hipEventRecord(event_end, stream));
                    check(hipEventSynchronize(event_end));
                    float elapsed_ms = 0;
                    check(hipEventElapsedTime(&elapsed_ms, event_begin, event_end));
                    const double after = unix_seconds();
                    if (before >= sample_start && after <= sample_end) {
                        output << sample << ',' << before << ',' << after << ',' << slot_index << ','
                               << slot.label << ',' << slot.active << ',' << candidate << ','
                               << candidate * kCandidateSpacing << ',' << elapsed_ms * 1000.0 << '\n';
                    }
                    ++sample;
                    const double next = before + sample_period_ms / 1000.0;
                    if (next > unix_seconds()) wait_until(next);
                }
                output.flush();
            }
        } else {
            output << "slot,unix_start,unix_end,label,active,kernel_launches,mode,victim_offset_index,victim_offset_bytes\n";
            for (size_t slot_index = 0; slot_index < slots.size(); ++slot_index) {
                const Slot& slot = slots[slot_index];
                const double slot_start = start_at + slot.begin;
                const double work_start = slot_start + guard_seconds;
                const double work_end = start_at + slot.end - guard_seconds;
                wait_until(work_start);
                const double actual_begin = unix_seconds();
                unsigned long long launches = 0;
                if (mode == "read" && slot.active) {
                    while (unix_seconds() < work_end) {
                        hipLaunchKernelGGL(victim_read, dim3(256), dim3(256), 0, stream,
                                           victim_buffer, victim_sink, bytes, victim_offset, kVictimPasses);
                        check(hipGetLastError());
                        check(hipStreamSynchronize(stream));
                        ++launches;
                    }
                } else {
                    wait_until(work_end);
                }
                const double actual_end = unix_seconds();
                output << slot_index << ',' << actual_begin << ',' << actual_end << ','
                       << slot.label << ',' << slot.active << ',' << launches
                       << ',' << mode << ',' << victim_offset << ',' << victim_offset * kCandidateSpacing << '\n';
                output.flush();
                wait_until(start_at + slot.end);
            }
        }

        if (probe_buffer) check(hipFree(probe_buffer));
        if (probe_sink) check(hipFree(probe_sink));
        if (victim_buffer) check(hipFree(victim_buffer));
        if (victim_sink) check(hipFree(victim_sink));
        if (event_begin) check(hipEventDestroy(event_begin));
        if (event_end) check(hipEventDestroy(event_end));
        check(hipStreamDestroy(stream));
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "ERROR: " << error.what() << '\n';
        return 1;
    }
}

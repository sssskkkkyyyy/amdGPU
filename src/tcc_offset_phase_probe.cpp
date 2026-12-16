#include <hip/hip_runtime.h>

#include <cstdint>
#include <cstdio>
#include <fstream>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
constexpr unsigned kBlock = 256;
constexpr unsigned kAccesses = 1u << 18;
constexpr unsigned kMaxMiB = 64;
constexpr unsigned kMaxElements = kMaxMiB * 1024u * 1024u / sizeof(uint32_t);

void check(hipError_t status, const char* expression) {
    if (status != hipSuccess)
        throw std::runtime_error(std::string(expression) + ": " + hipGetErrorString(status));
}
#define HIP(call) check((call), #call)

__global__ void counter_atomic_address(uint32_t* base, unsigned word_offset,
                                       unsigned accesses) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index < accesses) atomicAdd(base + word_offset, 1u);
}

__global__ void counter_atomic_address_pair(uint32_t* base, unsigned word_a,
                                            unsigned word_b, unsigned accesses) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index < accesses) atomicAdd(base + ((index & 1u) ? word_b : word_a), 1u);
}

__global__ void counter_scrub(const volatile uint32_t* input, uint32_t* sink,
                              unsigned elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    const uint32_t value = input[index];
    if (index == 0) sink[0] = value ^ elements;
}

struct Condition {
    unsigned phase_bytes;  // 0, 64, 128, or 192 within each 256B group
    unsigned chunk_index;
    unsigned byte_offset;
    unsigned word_offset;
    unsigned byte_offset_b;
    unsigned word_offset_b;
    unsigned accesses;
    bool pair;
    std::string token;
};

Condition parse_condition(const std::string& token) {
    if (token == "A") return {0, 0, 0, 0, 0, 0, 1u << 17, false, token};
    if (token == "B") return {0, 0, 8192, 8192 / sizeof(uint32_t), 0, 0,
                               1u << 17, false, token};
    if (token == "C") return {0, 0, 256, 256 / sizeof(uint32_t), 0, 0,
                               1u << 17, false, token};
    if (token == "S") return {0, 0, 0, 0, 8192, 8192 / sizeof(uint32_t),
                               1u << 18, true, token};
    if (token == "D") return {0, 0, 0, 0, 256, 256 / sizeof(uint32_t),
                               1u << 18, true, token};
    const size_t separator = token.find('_');
    if (token.size() < 4 || token[0] != 'P' || separator == std::string::npos)
        throw std::runtime_error("Expected P{0|64|128|192}_{00..63}: " + token);
    const unsigned phase = static_cast<unsigned>(std::stoul(token.substr(1, separator - 1)));
    const unsigned chunk = static_cast<unsigned>(std::stoul(token.substr(separator + 1)));
    if ((phase != 0 && phase != 64 && phase != 128 && phase != 192) || chunk >= 64)
        throw std::runtime_error("Phase or chunk index out of range: " + token);
    const unsigned byte_offset = phase + chunk * 256u;
    return {phase, chunk, byte_offset,
            static_cast<unsigned>(byte_offset / sizeof(uint32_t)), 0, 0,
            kAccesses, false, token};
}

unsigned grid_for(unsigned elements) { return elements / kBlock; }
}  // namespace

int main(int argc, char** argv) {
    if (argc != 5) {
        std::fprintf(stderr, "usage: %s DEVICE CONDITION_LIST TIMES_CSV RUN_TAG\n", argv[0]);
        return 2;
    }
    try {
        const int device = std::stoi(argv[1]);
        HIP(hipSetDevice(device));
        hipDeviceProp_t properties{};
        HIP(hipGetDeviceProperties(&properties, device));
        std::printf("GPU=%s arch=%s\n", properties.name, properties.gcnArchName);

        std::vector<Condition> conditions;
        std::string encoded(argv[2]);
        size_t begin = 0;
        while (begin < encoded.size()) {
            const size_t end = encoded.find(';', begin);
            const auto token = encoded.substr(begin, end == std::string::npos ? end : end - begin);
            conditions.push_back(parse_condition(token));
            if (end == std::string::npos) break;
            begin = end + 1;
        }
        if (conditions.empty()) throw std::runtime_error("Empty condition schedule");

        uint32_t *atomic_target = nullptr, *flush_input = nullptr, *sink = nullptr;
        HIP(hipMalloc(&atomic_target, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&flush_input, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&sink, sizeof(uint32_t)));
        HIP(hipMemset(atomic_target, 0, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(flush_input, 0x3c, kMaxElements * sizeof(uint32_t)));
        const auto base_address = reinterpret_cast<uintptr_t>(atomic_target);
        if ((base_address & 127u) != 0)
            throw std::runtime_error("Atomic allocation base is not 128-byte aligned");
        std::printf("atomic_base=0x%llx allocation_bytes=%llu\n",
                    static_cast<unsigned long long>(base_address),
                    static_cast<unsigned long long>(kMaxElements) * sizeof(uint32_t));

        hipEvent_t start{}, stop{};
        HIP(hipEventCreate(&start));
        HIP(hipEventCreate(&stop));
        std::ofstream times(argv[3]);
        if (!times) throw std::runtime_error("Cannot open timing CSV");
        times << "condition,phase_bytes,chunk_index,byte_offset,word_offset,byte_offset_b,word_offset_b,device_address,device_address_b,atomic_operations\n";
        const unsigned flush_blocks = grid_for(kMaxElements);
        const unsigned blocks = grid_for(kAccesses);
        for (const auto& condition : conditions) {
            HIP(hipEventRecord(start, nullptr));
            counter_scrub<<<flush_blocks, kBlock>>>(flush_input, sink, kMaxElements);
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << "F,0,0,0,0,0,0,0,0," << kMaxElements << '\n';
            times.flush();

            const uintptr_t address = base_address + uintptr_t(condition.byte_offset);
            HIP(hipEventRecord(start, nullptr));
            if (condition.pair) {
                counter_atomic_address_pair<<<blocks, kBlock>>>(atomic_target,
                    condition.word_offset, condition.word_offset_b, condition.accesses);
            } else {
                counter_atomic_address<<<grid_for(condition.accesses), kBlock>>>(
                    atomic_target, condition.word_offset, condition.accesses);
            }
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << condition.token << ',' << condition.phase_bytes << ',' << condition.chunk_index
                  << ',' << condition.byte_offset << ',' << condition.word_offset
                  << ',' << condition.byte_offset_b << ',' << condition.word_offset_b << ',' << address
                  << ',' << (condition.pair ? base_address + uintptr_t(condition.byte_offset_b) : 0)
                  << ',' << condition.accesses << '\n';
            times.flush();
            if (!times) throw std::runtime_error("Failed writing timing CSV");
        }

        std::vector<uint32_t> host(kMaxElements);
        HIP(hipMemcpy(host.data(), atomic_target, kMaxElements * sizeof(uint32_t), hipMemcpyDeviceToHost));
        std::map<unsigned, uint64_t> expected;
        for (const auto& condition : conditions) {
            if (condition.pair) {
                expected[condition.word_offset] += condition.accesses / 2;
                expected[condition.word_offset_b] += condition.accesses / 2;
            } else {
                expected[condition.word_offset] += condition.accesses;
            }
        }
        uint64_t total = 0;
        for (const uint32_t value : host) total += value;
        uint64_t expected_total = 0;
        for (const auto& item : expected) expected_total += item.second;
        if (total != expected_total)
            throw std::runtime_error("Atomic output total mismatch");
        for (const auto& item : expected) {
            if (host[item.first] != item.second)
                throw std::runtime_error("Per-address atomic output mismatch");
        }

        HIP(hipEventDestroy(start));
        HIP(hipEventDestroy(stop));
        HIP(hipFree(atomic_target));
        HIP(hipFree(flush_input));
        HIP(hipFree(sink));
        std::printf("DISPATCHES=%zu correctness=passed tag=%s\n", conditions.size(), argv[4]);
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "ERROR: %s\n", error.what());
        return 1;
    }
}

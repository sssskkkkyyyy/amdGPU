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
constexpr unsigned kHighOffsets[8] = {0, 1u << 13, 1u << 14, 1u << 15,
                                      1u << 16, 1u << 17, 1u << 18, 1u << 19};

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

__global__ void counter_scrub(const volatile uint32_t* input, uint32_t* sink,
                              unsigned elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    const uint32_t value = input[index];
    if (index == 0) sink[0] = value ^ elements;
}

struct Condition {
    unsigned high_group;
    unsigned chunk_index;
    std::string token;
};

Condition parse_condition(const std::string& token) {
    const size_t separator = token.find('_');
    if (token.size() < 4 || token[0] != 'H' || separator == std::string::npos)
        throw std::runtime_error("Expected H{0..7}_{00..31}: " + token);
    const unsigned group = static_cast<unsigned>(std::stoul(token.substr(1, separator - 1)));
    const unsigned chunk = static_cast<unsigned>(std::stoul(token.substr(separator + 1)));
    if (group >= 8 || chunk >= 32)
        throw std::runtime_error("High-bit group or chunk index out of range: " + token);
    return {group, chunk, token};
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
        // Use a 1 MiB-aligned anchor inside the allocation. XORing bits 13..19
        // then changes exactly the selected address bit while keeping bits 0..12
        // (including the 256-byte chunk position) fixed. The interior anchor
        // leaves room for both upward and downward XOR targets.
        const uintptr_t anchor_address =
            ((base_address + (1u << 20) + ((1u << 20) - 1)) & ~uintptr_t((1u << 20) - 1)) + (1u << 20);
        if (anchor_address + (1u << 19) + 8192u >=
            base_address + uintptr_t(kMaxElements) * sizeof(uint32_t))
            throw std::runtime_error("Address anchor does not leave enough allocation headroom");
        std::printf("atomic_base=0x%llx anchor=0x%llx allocation_bytes=%llu\n",
                    static_cast<unsigned long long>(base_address),
                    static_cast<unsigned long long>(anchor_address),
                    static_cast<unsigned long long>(kMaxElements) * sizeof(uint32_t));

        hipEvent_t start{}, stop{};
        HIP(hipEventCreate(&start));
        HIP(hipEventCreate(&stop));
        std::ofstream times(argv[3]);
        if (!times) throw std::runtime_error("Cannot open timing CSV");
        times << "condition,high_group,address_xor_mask,chunk_index,byte_offset,word_offset,device_address,atomic_operations\n";
        const unsigned flush_blocks = grid_for(kMaxElements);
        const unsigned blocks = grid_for(kAccesses);
        for (const auto& condition : conditions) {
            HIP(hipEventRecord(start, nullptr));
            counter_scrub<<<flush_blocks, kBlock>>>(flush_input, sink, kMaxElements);
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << "F,0,0,0,0,0,0," << kMaxElements << '\n';
            times.flush();

            const uintptr_t chunk_address = anchor_address + uintptr_t(condition.chunk_index) * 256u;
            const uintptr_t address = chunk_address ^ uintptr_t(kHighOffsets[condition.high_group]);
            if (address < base_address ||
                address + sizeof(uint32_t) > base_address + uintptr_t(kMaxElements) * sizeof(uint32_t) ||
                (address & 8191u) != (chunk_address & 8191u))
                throw std::runtime_error("Generated address is out of range or changed low 13 bits");
            const unsigned byte_offset = static_cast<unsigned>(address - base_address);
            const unsigned word_offset = byte_offset / sizeof(uint32_t);
            HIP(hipEventRecord(start, nullptr));
            counter_atomic_address<<<blocks, kBlock>>>(atomic_target, word_offset, kAccesses);
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << condition.token << ',' << condition.high_group << ','
                  << kHighOffsets[condition.high_group] << ',' << condition.chunk_index << ','
                  << byte_offset << ',' << word_offset << ',' << address
                  << ',' << kAccesses << '\n';
            times.flush();
            if (!times) throw std::runtime_error("Failed writing timing CSV");
        }

        std::vector<uint32_t> host(kMaxElements);
        HIP(hipMemcpy(host.data(), atomic_target, kMaxElements * sizeof(uint32_t), hipMemcpyDeviceToHost));
        std::map<unsigned, unsigned> expected;
        for (const auto& condition : conditions) {
            const uintptr_t chunk_address = anchor_address + uintptr_t(condition.chunk_index) * 256u;
            const uintptr_t address = chunk_address ^ uintptr_t(kHighOffsets[condition.high_group]);
            ++expected[static_cast<unsigned>((address - base_address) / sizeof(uint32_t))];
        }
        uint64_t total = 0;
        for (const uint32_t value : host) total += value;
        if (total != uint64_t(conditions.size()) * kAccesses)
            throw std::runtime_error("Atomic output total mismatch");
        for (const auto& item : expected) {
            if (host[item.first] != item.second * kAccesses)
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

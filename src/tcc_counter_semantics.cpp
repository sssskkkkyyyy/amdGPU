#include <hip/hip_runtime.h>

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
constexpr unsigned kBlock = 256;
constexpr unsigned kMaxMiB = 64;
constexpr unsigned kMaxElements = kMaxMiB * 1024u * 1024u / sizeof(uint32_t);
constexpr unsigned kHotElements = (512u * 1024u) / sizeof(uint32_t);
constexpr unsigned kComputeElements = 1u << 20;

void check(hipError_t status, const char* expression) {
    if (status != hipSuccess)
        throw std::runtime_error(std::string(expression) + ": " + hipGetErrorString(status));
}
#define HIP(call) check((call), #call)

__global__ void counter_read_stream(const volatile uint32_t* input, uint32_t* sums,
                                    unsigned elements) {
    __shared__ uint32_t partial[kBlock];
    const unsigned lane = threadIdx.x;
    const unsigned index = blockIdx.x * blockDim.x + lane;
    partial[lane] = input[index];
    __syncthreads();
    for (unsigned step = kBlock / 2; step; step >>= 1) {
        if (lane < step) partial[lane] += partial[lane + step];
        __syncthreads();
    }
    if (lane == 0) sums[blockIdx.x] = partial[0] ^ elements;
}

__global__ void counter_read_hot(const volatile uint32_t* input, uint32_t* sums,
                                 unsigned elements, unsigned hot_elements) {
    __shared__ uint32_t partial[kBlock];
    const unsigned lane = threadIdx.x;
    const unsigned index = (blockIdx.x * blockDim.x + lane) & (hot_elements - 1);
    partial[lane] = input[index];
    __syncthreads();
    for (unsigned step = kBlock / 2; step; step >>= 1) {
        if (lane < step) partial[lane] += partial[lane + step];
        __syncthreads();
    }
    if (lane == 0) sums[blockIdx.x] = partial[0] ^ elements;
}

__global__ void counter_write_stream(uint32_t* output) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    output[index] = 0x6d2b79f5u ^ index;
}

__global__ void counter_atomic_stream(uint32_t* output) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    atomicAdd(output + index, 1u);
}

__global__ void counter_compute(uint32_t* output) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    uint32_t value = index ^ 0xa511e9b3u;
    #pragma unroll 1
    for (unsigned i = 0; i < 8; ++i)
        value = (value ^ (value >> 13)) * 1664525u + i;
    if (threadIdx.x == 0) output[blockIdx.x] = value;
}

struct Condition {
    char op;
    unsigned mib;
    std::string token;
};

Condition parse_condition(const std::string& token) {
    if (token.size() == 1 && token[0] == 'C') return {'C', 0, token};
    if (token.size() < 2 || token.size() > 3) throw std::runtime_error("Bad condition token: " + token);
    const char op = token[0];
    if (op != 'R' && op != 'H' && op != 'W' && op != 'A')
        throw std::runtime_error("Unknown condition operation: " + token);
    const unsigned mib = static_cast<unsigned>(std::stoul(token.substr(1)));
    if (mib != 1 && mib != 16 && mib != 64)
        throw std::runtime_error("Working set must be 1, 16, or 64 MiB: " + token);
    return {op, mib, token};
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

        uint32_t *input = nullptr, *write_target = nullptr, *atomic_target = nullptr;
        uint32_t *flush_input = nullptr, *sums = nullptr;
        HIP(hipMalloc(&input, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&write_target, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&atomic_target, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&flush_input, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&sums, grid_for(kMaxElements) * sizeof(uint32_t)));
        HIP(hipMemset(input, 1, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(write_target, 0, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(atomic_target, 0, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(flush_input, 0x3c, kMaxElements * sizeof(uint32_t)));

        hipEvent_t start{}, stop{};
        HIP(hipEventCreate(&start));
        HIP(hipEventCreate(&stop));
        std::ofstream times(argv[3]);
        if (!times) throw std::runtime_error("Cannot open timing CSV");
        times << "condition,logical_bytes,unique_bytes,elapsed_ms\n";

        const unsigned flush_blocks = grid_for(kMaxElements);
        for (const auto& condition : conditions) {
            // A disjoint 64 MiB sweep starts each measured dispatch from a more
            // repeatable, mostly cold cache state. Its dispatch is recorded as F.
            HIP(hipEventRecord(start, nullptr));
            counter_read_stream<<<flush_blocks, kBlock>>>(flush_input, sums, kMaxElements);
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            float ignored_ms = 0;
            HIP(hipEventElapsedTime(&ignored_ms, start, stop));
            times << "F," << uint64_t(kMaxElements) * sizeof(uint32_t) << ','
                  << uint64_t(kMaxElements) * sizeof(uint32_t) << ',' << ignored_ms << '\n';
            times.flush();

            const unsigned elements = condition.mib
                ? condition.mib * 1024u * 1024u / sizeof(uint32_t)
                : kComputeElements;
            const unsigned blocks = grid_for(elements);
            const uint64_t bytes = condition.op == 'C' ? 0ull : uint64_t(elements) * sizeof(uint32_t);
            const uint64_t unique_bytes = condition.op == 'H'
                ? uint64_t(std::min(elements, kHotElements)) * sizeof(uint32_t)
                : (condition.op == 'C' ? 0ull : bytes);

            HIP(hipEventRecord(start, nullptr));
            switch (condition.op) {
                case 'R': counter_read_stream<<<blocks, kBlock>>>(input, sums, elements); break;
                case 'H': counter_read_hot<<<blocks, kBlock>>>(input, sums, elements,
                                      std::min(elements, kHotElements)); break;
                case 'W': counter_write_stream<<<blocks, kBlock>>>(write_target); break;
                case 'A': counter_atomic_stream<<<blocks, kBlock>>>(atomic_target); break;
                case 'C': counter_compute<<<blocks, kBlock>>>(sums); break;
                default: throw std::runtime_error("Invalid operation");
            }
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            float elapsed_ms = 0;
            HIP(hipEventElapsedTime(&elapsed_ms, start, stop));
            times << condition.token << ',' << bytes << ',' << unique_bytes << ','
                  << elapsed_ms << '\n';
            times.flush();
            if (!times) throw std::runtime_error("Failed writing timing CSV");
            if (condition.op == 'R' || condition.op == 'H') {
                std::vector<uint32_t> host_sums(blocks);
                HIP(hipMemcpy(host_sums.data(), sums, host_sums.size() * sizeof(uint32_t), hipMemcpyDeviceToHost));
                const uint32_t expected = (256u * 0x01010101u) ^ elements;
                for (const auto value : host_sums)
                    if (value != expected) throw std::runtime_error("Read checksum mismatch");
            }
        }

        // Correctness checks are done after the profiled sequence. They do not
        // add dispatches to the per-condition measurements.
        const unsigned sample_indices[] = {0u, 1u << 18, 1u << 22, kMaxElements - 1};
        std::vector<uint32_t> samples(4);
        for (unsigned i = 0; i < 4; ++i)
            HIP(hipMemcpy(&samples[i], write_target + sample_indices[i], sizeof(uint32_t), hipMemcpyDeviceToHost));
        for (unsigned i = 0; i < 4; ++i) {
            const uint32_t expected = 0x6d2b79f5u ^ sample_indices[i];
            // Every schedule contains W64, so each sample must be written.
            if (samples[i] != expected) throw std::runtime_error("Write output check failed");
        }

        unsigned atomics_by_mib[3] = {0, 0, 0};
        for (const auto& condition : conditions) {
            if (condition.op == 'A') {
                const unsigned slot = condition.mib == 1 ? 0 : (condition.mib == 16 ? 1 : 2);
                ++atomics_by_mib[slot];
            }
        }
        const unsigned expected_atomic[] = {
            atomics_by_mib[0] + atomics_by_mib[1] + atomics_by_mib[2],
            atomics_by_mib[1] + atomics_by_mib[2],
            atomics_by_mib[2], atomics_by_mib[2]
        };
        for (unsigned i = 0; i < 4; ++i) {
            uint32_t value = 0;
            HIP(hipMemcpy(&value, atomic_target + sample_indices[i], sizeof(uint32_t), hipMemcpyDeviceToHost));
            if (value != expected_atomic[i]) throw std::runtime_error("Atomic output check failed");
        }

        HIP(hipEventDestroy(start));
        HIP(hipEventDestroy(stop));
        HIP(hipFree(input));
        HIP(hipFree(write_target));
        HIP(hipFree(atomic_target));
        HIP(hipFree(flush_input));
        HIP(hipFree(sums));
        std::printf("DISPATCHES=%zu correctness=passed seed=%s\n", conditions.size(), argv[4]);
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "ERROR: %s\n", error.what());
        return 1;
    }
}

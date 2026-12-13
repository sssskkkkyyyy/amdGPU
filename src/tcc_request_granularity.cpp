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
constexpr unsigned kAccesses = 1u << 18;

void check(hipError_t status, const char* expression) {
    if (status != hipSuccess)
        throw std::runtime_error(std::string(expression) + ": " + hipGetErrorString(status));
}
#define HIP(call) check((call), #call)

__global__ void counter_read_stride(const volatile uint32_t* input, uint32_t* sink,
                                    unsigned accesses, unsigned stride_elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    const uint32_t value = input[index * stride_elements];
    if (index == 0) sink[0] = value ^ accesses ^ stride_elements;
}

__global__ void counter_scrub(const volatile uint32_t* input, uint32_t* sink,
                              unsigned elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    const uint32_t value = input[index];
    if (index == 0) sink[0] = value ^ elements;
}

__global__ void counter_write_stride(uint32_t* output, unsigned stride_elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    output[index * stride_elements] = 0x6d2b79f5u ^ index;
}

__global__ void counter_atomic_stride(uint32_t* output, unsigned stride_elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    atomicAdd(output + index * stride_elements, 1u);
}

__global__ void counter_atomic_same(uint32_t* output, unsigned accesses) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index < accesses) atomicAdd(output, 1u);
}

struct Condition {
    char op;
    unsigned stride_bytes;
    std::string token;
};

Condition parse_condition(const std::string& token) {
    if (token.size() == 1 && token[0] == 'Q') return {'Q', 0, token};
    if (token.size() < 2 || token.size() > 4) throw std::runtime_error("Bad condition token: " + token);
    const char op = token[0];
    if (op != 'R' && op != 'W' && op != 'A')
        throw std::runtime_error("Unknown condition operation: " + token);
    const unsigned stride = static_cast<unsigned>(std::stoul(token.substr(1)));
    if (stride != 4 && stride != 32 && stride != 64 && stride != 128 && stride != 256)
        throw std::runtime_error("Stride must be 4, 32, 64, 128, or 256 bytes: " + token);
    return {op, stride, token};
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
        times << "condition,accesses,logical_bytes,unique_bytes,address_span_bytes\n";

        const unsigned flush_blocks = grid_for(kMaxElements);
        for (const auto& condition : conditions) {
            // A disjoint 64 MiB sweep starts each measured dispatch from a more
            // repeatable, mostly cold cache state. Its dispatch is recorded as F.
            HIP(hipEventRecord(start, nullptr));
            counter_scrub<<<flush_blocks, kBlock>>>(flush_input, sums, kMaxElements);
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << "F," << kMaxElements << ','
                  << uint64_t(kMaxElements) * sizeof(uint32_t) << ','
                  << uint64_t(kMaxElements) * sizeof(uint32_t) << ','
                  << uint64_t(kMaxElements) * sizeof(uint32_t) << '\n';
            times.flush();

            const unsigned accesses = kAccesses;
            const unsigned blocks = grid_for(accesses);
            const unsigned stride_elements = condition.stride_bytes / sizeof(uint32_t);
            const uint64_t bytes = uint64_t(accesses) * sizeof(uint32_t);
            const uint64_t unique_bytes = condition.op == 'Q' ? sizeof(uint32_t) : bytes;
            const uint64_t span_bytes = condition.op == 'Q' ? sizeof(uint32_t)
                : uint64_t(accesses - 1) * condition.stride_bytes + sizeof(uint32_t);

            HIP(hipEventRecord(start, nullptr));
            switch (condition.op) {
                case 'R': counter_read_stride<<<blocks, kBlock>>>(input, sums, accesses, stride_elements); break;
                case 'W': counter_write_stride<<<blocks, kBlock>>>(write_target, stride_elements); break;
                case 'A': counter_atomic_stride<<<blocks, kBlock>>>(atomic_target, stride_elements); break;
                case 'Q': counter_atomic_same<<<blocks, kBlock>>>(atomic_target, accesses); break;
                default: throw std::runtime_error("Invalid operation");
            }
            HIP(hipGetLastError());
            HIP(hipEventRecord(stop, nullptr));
            HIP(hipEventSynchronize(stop));
            times << condition.token << ',' << accesses << ',' << bytes << ','
                  << unique_bytes << ',' << span_bytes << '\n';
            times.flush();
            if (!times) throw std::runtime_error("Failed writing timing CSV");
            if (condition.op == 'R') {
                uint32_t host_value = 0;
                HIP(hipMemcpy(&host_value, sums, sizeof(uint32_t), hipMemcpyDeviceToHost));
                const uint32_t expected = 0x01010101u ^ accesses ^ stride_elements;
                if (host_value != expected) throw std::runtime_error("Read output check failed");
            }
        }

        // Correctness checks are done after the profiled sequence. They do not
        // add dispatches to the per-condition measurements.
        uint32_t first_write = 0;
        HIP(hipMemcpy(&first_write, write_target, sizeof(uint32_t), hipMemcpyDeviceToHost));
        if (first_write != 0x6d2b79f5u) throw std::runtime_error("Write output check failed");

        unsigned atomic_conditions = 0;
        for (const auto& condition : conditions) {
            if (condition.op == 'A' || condition.op == 'Q') ++atomic_conditions;
        }
        std::vector<uint32_t> host_atomic(kMaxElements);
        HIP(hipMemcpy(host_atomic.data(), atomic_target, kMaxElements * sizeof(uint32_t), hipMemcpyDeviceToHost));
        uint64_t atomic_sum = 0;
        for (const uint32_t value : host_atomic) atomic_sum += value;
        if (atomic_sum != uint64_t(atomic_conditions) * kAccesses)
            throw std::runtime_error("Atomic output check failed");

        HIP(hipEventDestroy(start));
        HIP(hipEventDestroy(stop));
        HIP(hipFree(input));
        HIP(hipFree(write_target));
        HIP(hipFree(atomic_target));
        HIP(hipFree(flush_input));
        HIP(hipFree(sums));
        std::printf("DISPATCHES=%zu correctness=passed tag=%s\n", conditions.size(), argv[4]);
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "ERROR: %s\n", error.what());
        return 1;
    }
}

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
constexpr unsigned kStrideBytes = 128;
constexpr unsigned kStrideWords = kStrideBytes / sizeof(uint32_t);
constexpr unsigned kFlushBytes = 64u * 1024u * 1024u;
constexpr unsigned kMaxElements = kFlushBytes / sizeof(uint32_t);
constexpr unsigned kCounts[] = {1, 32, 256, 4096, 65536, 262144};

void check(hipError_t status, const char* expression) {
    if (status != hipSuccess)
        throw std::runtime_error(std::string(expression) + ": " + hipGetErrorString(status));
}
#define HIP(call) check((call), #call)

enum class Op : unsigned { Control = 0, Read = 1, Write = 2, AtomicUnique = 3, AtomicSame = 4 };

struct Condition {
    Op op;
    unsigned count;
    std::string name;
    std::string token;
};

Condition parse_condition(const std::string& token) {
    if (token.size() < 2) throw std::runtime_error("Bad condition token: " + token);
    std::string name;
    size_t digits = 1;
    Op op{};
    if (token.rfind("AU", 0) == 0) {
        name = "AU"; digits = 2; op = Op::AtomicUnique;
    } else if (token.rfind("AS", 0) == 0) {
        name = "AS"; digits = 2; op = Op::AtomicSame;
    } else {
        name = token.substr(0, 1);
        if (name == "C") op = Op::Control;
        else if (name == "R") op = Op::Read;
        else if (name == "W") op = Op::Write;
        else throw std::runtime_error("Unknown condition: " + token);
    }
    const unsigned count = static_cast<unsigned>(std::stoul(token.substr(digits)));
    bool allowed = false;
    for (const auto candidate : kCounts) allowed |= count == candidate;
    if (!allowed || token != name + std::to_string(count))
        throw std::runtime_error("Unexpected operation count or token: " + token);
    return {op, count, name, token};
}

__global__ void counter_scrub(const volatile uint32_t* input, uint32_t* sink,
                              unsigned elements) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    const uint32_t value = input[index];
    if (index == 0) sink[0] = value ^ elements;
}

__global__ void counter_semantics_probe(const volatile uint32_t* input,
                                        uint32_t* write_target,
                                        uint32_t* atomic_target,
                                        uint32_t* sink,
                                        unsigned operation,
                                        unsigned count) {
    const unsigned index = blockIdx.x * blockDim.x + threadIdx.x;
    if (index >= count) return;

    uint32_t value = 0x9e3779b9u ^ index ^ count;
    #pragma unroll 1
    for (unsigned i = 0; i < 4; ++i)
        value = (value ^ (value >> 13)) * 1664525u + i;

    switch (static_cast<Op>(operation)) {
        case Op::Control:
            break;
        case Op::Read:
            value ^= input[index * kStrideWords];
            break;
        case Op::Write:
            write_target[index * kStrideWords] = value;
            break;
        case Op::AtomicUnique:
            atomicAdd(atomic_target + index * kStrideWords, 1u);
            break;
        case Op::AtomicSame:
            atomicAdd(atomic_target, 1u);
            break;
    }
    if (index == 0) sink[0] = value ^ operation ^ count;
}

unsigned blocks_for(unsigned count) { return (count + kBlock - 1) / kBlock; }

uint32_t base_value(unsigned index, unsigned count) {
    uint32_t value = 0x9e3779b9u ^ index ^ count;
    for (unsigned i = 0; i < 4; ++i)
        value = (value ^ (value >> 13)) * 1664525u + i;
    return value;
}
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
        uint32_t *flush_input = nullptr, *sink = nullptr;
        HIP(hipMalloc(&input, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&write_target, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&atomic_target, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&flush_input, kMaxElements * sizeof(uint32_t)));
        HIP(hipMalloc(&sink, sizeof(uint32_t)));
        HIP(hipMemset(input, 0x01, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(write_target, 0, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(atomic_target, 0, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(flush_input, 0x3c, kMaxElements * sizeof(uint32_t)));
        HIP(hipMemset(sink, 0, sizeof(uint32_t)));

        std::ofstream times(argv[3]);
        if (!times) throw std::runtime_error("Cannot open timing CSV");
        times << "condition,op,operation_count,stride_bytes,payload_bytes,address_span_bytes\n";
        const unsigned flush_blocks = blocks_for(kMaxElements);
        unsigned expected_same_atomic = 0;
        unsigned expected_unique_atomic_at_zero = 0;
        uint64_t expected_atomic_total = 0;
        bool have_write = false;
        unsigned last_write_count = 0;

        for (const auto& condition : conditions) {
            counter_scrub<<<flush_blocks, kBlock>>>(flush_input, sink, kMaxElements);
            HIP(hipGetLastError());
            HIP(hipDeviceSynchronize());
            times << "F,F,0,0," << kFlushBytes << ',' << kFlushBytes << '\n';
            times.flush();

            const unsigned op = static_cast<unsigned>(condition.op);
            counter_semantics_probe<<<blocks_for(condition.count), kBlock>>>(
                input, write_target, atomic_target, sink, op, condition.count);
            HIP(hipGetLastError());
            HIP(hipDeviceSynchronize());
            const uint64_t payload = uint64_t(condition.count) * sizeof(uint32_t);
            const uint64_t span = condition.count
                ? uint64_t(condition.count - 1) * kStrideBytes + sizeof(uint32_t) : 0;
            times << condition.token << ',' << condition.name << ',' << condition.count << ','
                  << kStrideBytes << ',' << payload << ',' << span << '\n';
            times.flush();
            if (!times) throw std::runtime_error("Failed writing timing CSV");

            if (condition.op == Op::AtomicSame) {
                expected_same_atomic += condition.count;
                expected_atomic_total += condition.count;
            }
            if (condition.op == Op::AtomicUnique) {
                expected_unique_atomic_at_zero++;
                expected_atomic_total += condition.count;
            }
            if (condition.op == Op::Write) {
                have_write = true;
                last_write_count = condition.count;
            }
        }

        std::vector<uint32_t> atomic_values(kMaxElements);
        HIP(hipMemcpy(atomic_values.data(), atomic_target,
                      kMaxElements * sizeof(uint32_t), hipMemcpyDeviceToHost));
        uint64_t observed_atomic_total = 0;
        for (const uint32_t value : atomic_values) observed_atomic_total += value;
        if (observed_atomic_total != expected_atomic_total)
            throw std::runtime_error("Atomic total validation failed");
        uint32_t value = atomic_values[0];
        if (value != expected_same_atomic + expected_unique_atomic_at_zero)
            throw std::runtime_error("Atomic address-zero validation failed");
        if (have_write) {
            HIP(hipMemcpy(&value, write_target, sizeof(uint32_t), hipMemcpyDeviceToHost));
            if (value != base_value(0, last_write_count))
                throw std::runtime_error("Store output validation failed");
        }
        HIP(hipMemcpy(&value, sink, sizeof(uint32_t), hipMemcpyDeviceToHost));
        const auto& last = conditions.back();
        uint32_t expected_sink = base_value(0, last.count);
        if (last.op == Op::Read) expected_sink ^= 0x01010101u;
        expected_sink ^= static_cast<unsigned>(last.op) ^ last.count;
        if (value != expected_sink) throw std::runtime_error("Sink output validation failed");

        HIP(hipFree(input));
        HIP(hipFree(write_target));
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

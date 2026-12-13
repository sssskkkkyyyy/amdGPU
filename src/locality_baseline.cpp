#include <hip/hip_runtime.h>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <vector>

#define HIP(call) do { auto err = (call); if (err != hipSuccess) { \
    std::fprintf(stderr, "%s: %s\n", #call, hipGetErrorString(err)); return 1; \
} } while (0)

constexpr unsigned lanes = 1u << 18;

// Both orders perform 256 reads per thread and cover the same addresses equally.
__global__ void locality_read(const volatile uint32_t* input, uint32_t* output,
                              unsigned shift, unsigned tiles) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    uint32_t sum = 0;
    for (unsigned j = 0; j < 256; ++j) {
        unsigned tile = (j >> shift) & (tiles - 1);
        sum += input[tile * lanes + i];
    }
    output[i] = sum;
}

__global__ void locality_compute(uint32_t* output) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    uint32_t x = i;
    for (unsigned j = 0; j < 512; ++j) x = (x ^ (x >> 13)) * 1664525u + j;
    output[i] = x;
}

int main(int argc, char** argv) {
    if (argc != 4 && argc != 5) return 2;
    const unsigned tiles = argc == 5 ? std::stoul(argv[4]) : 64;
    if (!tiles || tiles > 64 || (tiles & (tiles - 1))) return 2;
    for (char c : std::string(argv[2])) if (c != 'T' && c != 'S' && c != 'C') return 2;
    HIP(hipSetDevice(std::stoi(argv[1])));
    hipDeviceProp_t prop{};
    HIP(hipGetDeviceProperties(&prop, std::stoi(argv[1])));
    std::printf("GPU=%s arch=%s\n", prop.name, prop.gcnArchName);
    uint32_t *input = nullptr, *output = nullptr;
    HIP(hipMalloc(&input, lanes * tiles * sizeof(uint32_t)));
    HIP(hipMalloc(&output, lanes * sizeof(uint32_t)));
    for (unsigned t = 0; t < tiles; ++t) {
        HIP(hipMemset(input + t * lanes, t, lanes * sizeof(uint32_t)));
    }
    hipEvent_t begin, end;
    HIP(hipEventCreate(&begin));
    HIP(hipEventCreate(&end));
    std::ofstream timings(argv[3]);
    timings << "condition,elapsed_ms\n";
    std::vector<uint32_t> host(lanes);
    for (char c : std::string(argv[2])) {
        HIP(hipEventRecord(begin, nullptr));
        if (c == 'C') locality_compute<<<lanes / 256, 256>>>(output);
        else locality_read<<<lanes / 256, 256>>>(input, output, c == 'T' ? 2u : 0u, tiles);
        HIP(hipGetLastError());
        HIP(hipEventRecord(end, nullptr));
        HIP(hipEventSynchronize(end));
        float ms = 0;
        HIP(hipEventElapsedTime(&ms, begin, end));
        timings << c << ',' << ms << std::endl;
        HIP(hipMemcpy(host.data(), output, lanes * sizeof(uint32_t), hipMemcpyDeviceToHost));
        if (c != 'C') {
            const uint32_t expected = 128u * (tiles - 1) * 0x01010101u;
            for (auto v : host) if (v != expected) {
                std::fprintf(stderr, "Read checksum mismatch\n");
                return 3;
            }
        }
    }
    HIP(hipEventDestroy(begin));
    HIP(hipEventDestroy(end));
    HIP(hipFree(input));
    HIP(hipFree(output));
    return timings.good() ? 0 : 4;
}

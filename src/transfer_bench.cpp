#include <hip/hip_runtime.h>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>

static void check(hipError_t status) {
    if (status != hipSuccess) throw std::runtime_error(hipGetErrorString(status));
}
static double wall_seconds() {
    return std::chrono::duration<double>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}
int main(int argc, char** argv) {
    try {
        int device = 0;
        size_t bytes = 16 * 1024 * 1024;
        double seconds = 20, start_at = 0;
        std::string direction = "h2d", memory = "pinned";
        for (int i = 1; i < argc; ++i) {
            std::string arg = argv[i];
            if (arg == "--list") {
                int count = 0;
                check(hipGetDeviceCount(&count));
                for (int index = 0; index < count; ++index) {
                    hipDeviceProp_t info{};
                    char bdf[32]{};
                    check(hipGetDeviceProperties(&info, index));
                    check(hipDeviceGetPCIBusId(bdf, sizeof(bdf), index));
                    std::cout << "device=" << index << " bdf=" << bdf
                              << " name=" << info.name << '\n';
                }
                return 0;
            }
            if (arg == "--help") {
                std::cout << "--device N --bytes N --seconds N --direction h2d|d2h "
                             "--memory pinned|pageable --start-at UNIX_SECONDS; --list\n";
                return 0;
            }
            if (i + 1 == argc) throw std::runtime_error("Missing value for " + arg);
            std::string value = argv[++i];
            if (arg == "--device") device = std::stoi(value);
            else if (arg == "--bytes") bytes = std::stoull(value);
            else if (arg == "--seconds") seconds = std::stod(value);
            else if (arg == "--direction") direction = value;
            else if (arg == "--memory") memory = value;
            else if (arg == "--start-at") start_at = std::stod(value);
            else throw std::runtime_error("Unknown option " + arg);
        }
        if (!bytes || bytes > (size_t(1) << 30) || !(seconds > 0 && seconds <= 3600))
            throw std::runtime_error("bytes must be 1..1GiB; seconds must be 0..3600");
        if ((direction != "h2d" && direction != "d2h") ||
            (memory != "pinned" && memory != "pageable"))
            throw std::runtime_error("Invalid direction or memory type");
        check(hipSetDevice(device));
        hipDeviceProp_t properties{};
        check(hipGetDeviceProperties(&properties, device));
        char bdf[32]{};
        check(hipDeviceGetPCIBusId(bdf, sizeof(bdf), device));
        std::cerr << "device=" << device << " bdf=" << bdf << " name=" << properties.name
                  << " arch=" << properties.gcnArchName << " SDMA="
                  << (std::getenv("HSA_ENABLE_SDMA") ? std::getenv("HSA_ENABLE_SDMA") : "default")
                  << "\n";
        void* host = nullptr;
        void* gpu = nullptr;
        if (memory == "pinned") check(hipHostMalloc(&host, bytes));
        else {
            host = std::malloc(bytes);
            if (!host) throw std::runtime_error("Host allocation failed");
        }
        std::memset(host, 0x5a, bytes);
        check(hipMalloc(&gpu, bytes));
        check(hipMemcpy(gpu, host, bytes, hipMemcpyHostToDevice));
        hipStream_t stream;
        check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));
        auto copy = [&]() {
            check(hipMemcpyAsync(direction == "h2d" ? gpu : host,
                                 direction == "h2d" ? host : gpu, bytes,
                                 direction == "h2d" ? hipMemcpyHostToDevice : hipMemcpyDeviceToHost,
                                 stream));
            check(hipStreamSynchronize(stream));
        };
        for (int i = 0; i < 10; ++i) copy();
        while (wall_seconds() < start_at)
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        std::cout << "sample,unix_start,device,direction,memory,bytes,elapsed_us,gb_s\n";
        const auto begin = std::chrono::steady_clock::now();
        size_t sample = 0;
        do {
            double timestamp = wall_seconds();
            auto a = std::chrono::steady_clock::now();
            copy();
            auto b = std::chrono::steady_clock::now();
            double us = std::chrono::duration<double, std::micro>(b - a).count();
            std::cout << sample++ << ',' << std::fixed << std::setprecision(6)
                      << timestamp << ',' << device << ',' << direction << ',' << memory
                      << ',' << bytes << ',' << us << ',' << bytes / us / 1000.0 << '\n';
        } while (std::chrono::duration<double>(std::chrono::steady_clock::now() - begin).count() < seconds);
        // Verify the transfer contents outside the measured region.
        if (direction == "h2d") check(hipMemcpy(host, gpu, bytes, hipMemcpyDeviceToHost));
        auto data = static_cast<unsigned char*>(host);
        for (size_t i = 0; i < bytes; ++i)
            if (data[i] != 0x5a) throw std::runtime_error("Data validation failed");
        check(hipStreamDestroy(stream));
        check(hipFree(gpu));
        if (memory == "pinned") check(hipHostFree(host));
        else std::free(host);
    } catch (const std::exception& e) {
        std::cerr << "ERROR: " << e.what() << '\n';
        return 1;
    }
}

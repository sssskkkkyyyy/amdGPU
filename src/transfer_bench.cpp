#include <hip/hip_runtime.h>
#include <algorithm>
#include <chrono>
#include <cmath>
#include <fstream>
#include <sstream>
#include <cstdlib>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#ifdef __linux__
#include <sched.h>
#endif

static void check(hipError_t status) {
    if (status != hipSuccess) throw std::runtime_error(hipGetErrorString(status));
}
static double wall_seconds() {
    return std::chrono::duration<double>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}
int main(int argc, char** argv) {
    try {
        int device = 0, cpu = -1;
        size_t bytes = 16 * 1024 * 1024, copy_bytes = 0;
        double seconds = 20, start_at = 0, target_gb_s = 0;
        size_t footprint = 0;
        std::string direction = "h2d", memory = "pinned";
        std::string schedule_path, timeline_path, placement_path, footprint_layout = "reuse";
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
                             "--memory pinned|pageable --start-at UNIX_SECONDS --cpu N "
                             "--schedule CSV(begin,end,label,active[,copy_bytes]) --timeline CSV "
                             "--placement FILE --footprint N "
                             "--footprint-layout reuse|spread --copy-bytes N "
                             "--target-gb-s GB_S; --list\n";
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
            else if (arg == "--target-gb-s") target_gb_s = std::stod(value);
            else if (arg == "--cpu") cpu = std::stoi(value);
            else if (arg == "--schedule") schedule_path = value;
            else if (arg == "--timeline") timeline_path = value;
            else if (arg == "--placement") placement_path = value;
            else if (arg == "--footprint") footprint = std::stoull(value);
            else if (arg == "--footprint-layout") footprint_layout = value;
            else if (arg == "--copy-bytes") copy_bytes = std::stoull(value);
            else throw std::runtime_error("Unknown option " + arg);
        }
        if (!bytes || bytes > (size_t(1) << 30) || !(seconds > 0 && seconds <= 3600)
            || !std::isfinite(seconds) || !std::isfinite(start_at)
            || !std::isfinite(target_gb_s) || target_gb_s < 0 || target_gb_s > 1000)
            throw std::runtime_error("bytes must be 1..1GiB; seconds must be 0..3600");
        if ((direction != "h2d" && direction != "d2h") ||
            (memory != "pinned" && memory != "pageable"))
            throw std::runtime_error("Invalid direction or memory type");
        if (!copy_bytes) copy_bytes = footprint ? footprint : bytes;
        if (copy_bytes > bytes || bytes % copy_bytes != 0 || copy_bytes % 4096 != 0)
            throw std::runtime_error("copy-bytes must divide bytes and be a multiple of 4096");
        if (footprint && (footprint > bytes || footprint % 4096 != 0 || footprint < copy_bytes || footprint % copy_bytes != 0))
            throw std::runtime_error("footprint must be a multiple of copy-bytes, at least one copy, and not exceed bytes");
        if (footprint_layout != "reuse" && footprint_layout != "spread")
            throw std::runtime_error("footprint-layout must be reuse or spread");
        if (footprint_layout == "spread" && footprint && footprint != bytes)
            throw std::runtime_error("spread layout must cover the full transfer buffer");
        if (cpu >= 0) {
#ifdef __linux__
            if (cpu >= CPU_SETSIZE) throw std::runtime_error("CPU exceeds CPU_SETSIZE");
            cpu_set_t affinity;
            CPU_ZERO(&affinity);
            CPU_SET(cpu, &affinity);
            if (sched_setaffinity(0, sizeof(affinity), &affinity) != 0)
                throw std::runtime_error("Unable to set CPU affinity");
#else
            throw std::runtime_error("--cpu requires Linux");
#endif
        }
        struct Slot { double begin, end; int label, active; size_t copy_bytes; };
        std::vector<Slot> slots;
        std::ofstream timeline;
        if (!schedule_path.empty()) {
            if (timeline_path.empty()) throw std::runtime_error("Schedule requires --timeline");
            std::ifstream schedule(schedule_path);
            if (!schedule) throw std::runtime_error("Unable to open schedule");
            std::string line;
            std::getline(schedule, line);
            const bool variable_copy_schedule = line == "begin,end,label,active,copy_bytes";
            if (!variable_copy_schedule && line != "begin,end,label,active")
                throw std::runtime_error("Invalid schedule header");
            double previous = 0;
            while (std::getline(schedule, line)) {
                for (char& c : line) if (c == ',') c = ' ';
                std::istringstream input(line);
                Slot slot{};
                std::string extra;
                if (!(input >> slot.begin >> slot.end >> slot.label >> slot.active)
                    || (variable_copy_schedule && !(input >> slot.copy_bytes)))
                    throw std::runtime_error("Invalid or non-contiguous schedule");
                if (!variable_copy_schedule) slot.copy_bytes = copy_bytes;
                if ((input >> extra) || !std::isfinite(slot.begin) || !std::isfinite(slot.end)
                    || std::abs(slot.begin - previous) > 1e-6 || slot.end <= slot.begin
                    || (slot.label != 0 && slot.label != 1) || (slot.active != 0 && slot.active != 1))
                    throw std::runtime_error("Invalid or non-contiguous schedule");
                if (!slot.copy_bytes || slot.copy_bytes > bytes || bytes % slot.copy_bytes != 0
                    || slot.copy_bytes % 4096 != 0
                    || (footprint && (slot.copy_bytes > footprint || footprint % slot.copy_bytes != 0)))
                    throw std::runtime_error("Scheduled copy-bytes must divide bytes and fit the footprint");
                slots.push_back(slot);
                previous = slot.end;
            }
            if (slots.empty() || std::abs(previous - seconds) > 1e-6)
                throw std::runtime_error("Schedule duration must equal --seconds");
            timeline.open(timeline_path);
            if (!timeline) throw std::runtime_error("Unable to open timeline");
            timeline << "slot,label,active,unix_start,unix_end,copies\n";
        } else if (!timeline_path.empty()) throw std::runtime_error("Timeline requires schedule");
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
        std::memset(host, 0, bytes);
        const size_t active_bytes = footprint ? footprint : bytes;
        const size_t touched_bytes = footprint && footprint_layout == "reuse" ? active_bytes : bytes;
        std::memset(host, 0x5a, touched_bytes);
        check(hipMalloc(&gpu, bytes));
        check(hipMemset(gpu, 0, bytes));
        if (direction == "d2h") {
            check(hipMemset(gpu, 0x5a, touched_bytes));
        }
        hipStream_t stream;
        check(hipStreamCreateWithFlags(&stream, hipStreamNonBlocking));
        auto copy = [&](size_t batch_copy_bytes) {
            const size_t repetitions = bytes / batch_copy_bytes;
            for (size_t i = 0; i < repetitions; ++i)
                check(hipMemcpyAsync((direction == "h2d" ? static_cast<unsigned char*>(gpu) : static_cast<unsigned char*>(host)) +
                                         (footprint_layout == "spread" ? i * batch_copy_bytes : 0),
                                     (direction == "h2d" ? static_cast<unsigned char*>(host) : static_cast<unsigned char*>(gpu)) +
                                         (footprint_layout == "spread" ? i * batch_copy_bytes : 0), batch_copy_bytes,
                                     direction == "h2d" ? hipMemcpyHostToDevice : hipMemcpyDeviceToHost,
                                     stream));
            check(hipStreamSynchronize(stream));
        };
        std::vector<size_t> warm_copy_sizes{copy_bytes};
        for (const auto& slot : slots)
            if (std::find(warm_copy_sizes.begin(), warm_copy_sizes.end(), slot.copy_bytes) == warm_copy_sizes.end())
                warm_copy_sizes.push_back(slot.copy_bytes);
        for (size_t warm_size : warm_copy_sizes)
            for (int i = 0; i < 10; ++i) copy(warm_size);
        auto placement = [&](const char* phase) {
            if (placement_path.empty()) return;
            std::ofstream output(placement_path, std::ios::app);
            if (!output) throw std::runtime_error("Unable to record placement");
            output << "phase=" << phase << " host_address=" << host << " bytes=" << bytes << '\n';
#ifdef __linux__
            for (const char* path : {"/proc/self/status", "/proc/self/maps", "/proc/self/numa_maps"}) {
                std::ifstream input(path);
                output << path << '\n' << input.rdbuf() << '\n';
            }
#endif
        };
        placement("before");
        while (wall_seconds() < start_at)
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        if (!slots.empty() && wall_seconds() - start_at > .25)
            throw std::runtime_error("Scheduled peer missed shared start deadline");
        std::cout << "sample,unix_start,device,direction,memory,bytes,copy_bytes,footprint,footprint_layout,elapsed_us,gb_s,period_us,paced_gb_s\n";
        const auto begin = std::chrono::steady_clock::now();
        size_t sample = 0;
        auto measured_copy = [&](size_t batch_copy_bytes) {
            double timestamp = wall_seconds();
            auto a = std::chrono::steady_clock::now();
            copy(batch_copy_bytes);
            auto b = std::chrono::steady_clock::now();
            double us = std::chrono::duration<double, std::micro>(b - a).count();
            double target_period_us = target_gb_s > 0
                ? static_cast<double>(bytes) / (target_gb_s * 1000.0) : 0.0;
            if (target_period_us > us) {
                const auto pace_deadline = a + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                    std::chrono::duration<double, std::micro>(target_period_us));
                const auto spin_window = std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                    std::chrono::duration<double, std::micro>(100.0));
                const auto sleep_deadline = pace_deadline - spin_window;
                if (std::chrono::steady_clock::now() < sleep_deadline)
                    std::this_thread::sleep_until(sleep_deadline);
                while (std::chrono::steady_clock::now() < pace_deadline) {}
            }
            double period_us = std::chrono::duration<double, std::micro>(
                std::chrono::steady_clock::now() - a).count();
            std::cout << sample++ << ',' << std::fixed << std::setprecision(6)
                      << timestamp << ',' << device << ',' << direction << ',' << memory
                      << ',' << bytes << ',' << batch_copy_bytes << ',' << active_bytes << ',' << footprint_layout << ',' << us << ','
                      << bytes / us / 1000.0 << ',' << period_us << ',' << bytes / period_us / 1000.0 << '\n';
        };
        auto deadline = [&](double offset) {
            return begin + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                std::chrono::duration<double>(offset));
        };
        if (slots.empty()) {
            do { measured_copy(copy_bytes); } while (std::chrono::steady_clock::now() < deadline(seconds));
        } else {
            for (size_t index = 0; index < slots.size(); ++index) {
                const auto& slot = slots[index];
                std::this_thread::sleep_until(deadline(slot.begin));
                double actual_start = wall_seconds();
                size_t first_sample = sample;
                if (slot.active) {
                    while (std::chrono::steady_clock::now() < deadline(slot.end)) measured_copy(slot.copy_bytes);
                } else std::this_thread::sleep_until(deadline(slot.end));
                double actual_end = wall_seconds();
                timeline << index << ',' << slot.label << ',' << slot.active << ','
                         << std::fixed << std::setprecision(6) << actual_start << ','
                         << actual_end << ',' << sample - first_sample << '\n';
                timeline.flush();
                if (!timeline) throw std::runtime_error("Timeline write failed");
            }
        }
        placement("after");
        // Verify the transfer contents outside the measured region.
        if (direction == "h2d") check(hipMemcpy(host, gpu, bytes, hipMemcpyDeviceToHost));
        auto data = static_cast<unsigned char*>(host);
        for (size_t i = 0; i < bytes; ++i)
            if (data[i] != (i >= touched_bytes ? 0 : 0x5a))
                throw std::runtime_error("Data validation failed");
        check(hipStreamDestroy(stream));
        check(hipFree(gpu));
        if (memory == "pinned") check(hipHostFree(host));
        else std::free(host);
    } catch (const std::exception& e) {
        std::cerr << "ERROR: " << e.what() << '\n';
        return 1;
    }
}

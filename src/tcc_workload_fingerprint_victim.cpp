#include <hip/hip_runtime.h>

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr int kThreads = 256;

struct StartTime {
  double wall_epoch;
  double steady_epoch;
  bool has_steady;
};

StartTime wait_for_start_file(const std::string& path) {
  for (;;) {
    std::ifstream input(path);
    double wall_epoch = 0.0;
    double steady_epoch = 0.0;
    if (input >> wall_epoch) {
      const bool has_steady = static_cast<bool>(input >> steady_epoch);
      return {wall_epoch, steady_epoch, has_steady};
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
}

void wait_until_steady(std::chrono::steady_clock::time_point target) {
  for (;;) {
    const auto now = std::chrono::steady_clock::now();
    if (now >= target) return;
    if (target - now > std::chrono::milliseconds(1))
      std::this_thread::sleep_until(target - std::chrono::milliseconds(1));
    else
      std::this_thread::yield();
  }
}

bool hip_ok(hipError_t status, const char* what) {
  if (status == hipSuccess) return true;
  std::fprintf(stderr, "ERROR: %s: %s\n", what, hipGetErrorString(status));
  return false;
}

__global__ void vector_add_kernel(const float* a, const float* b, float* c,
                                  size_t n) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) c[i] = a[i] + b[i];
}

__global__ void copy_kernel(const float* in, float* out, size_t n) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) out[i] = in[i];
}

__global__ void transpose_kernel(const float* in, float* out, int n) {
  __shared__ float tile[32][33];
  const int x = blockIdx.x * 32 + threadIdx.x;
  const int y = blockIdx.y * 32 + threadIdx.y;
  if (x < n && y < n) tile[threadIdx.y][threadIdx.x] = in[y * n + x];
  __syncthreads();
  const int x2 = blockIdx.y * 32 + threadIdx.x;
  const int y2 = blockIdx.x * 32 + threadIdx.y;
  if (x2 < n && y2 < n) out[y2 * n + x2] = tile[threadIdx.x][threadIdx.y];
}

__global__ void reduction_kernel(const float* in, float* out, size_t n) {
  float sum = 0.0f;
  const size_t stride = static_cast<size_t>(gridDim.x) * blockDim.x;
  for (size_t i = blockIdx.x * blockDim.x + threadIdx.x; i < n; i += stride)
    sum += in[i];
  __shared__ float scratch[kThreads];
  scratch[threadIdx.x] = sum;
  __syncthreads();
  for (int offset = kThreads / 2; offset > 0; offset >>= 1) {
    if (threadIdx.x < offset) scratch[threadIdx.x] += scratch[threadIdx.x + offset];
    __syncthreads();
  }
  if (threadIdx.x == 0) out[blockIdx.x] = scratch[0];
}

__global__ void gemm_kernel(const float* a, const float* b, float* c, int n) {
  __shared__ float as[16][16];
  __shared__ float bs[16][16];
  const int row = blockIdx.y * 16 + threadIdx.y;
  const int col = blockIdx.x * 16 + threadIdx.x;
  float sum = 0.0f;
  for (int tile = 0; tile < n; tile += 16) {
    as[threadIdx.y][threadIdx.x] =
        (row < n && tile + threadIdx.x < n) ? a[row * n + tile + threadIdx.x] : 0.0f;
    bs[threadIdx.y][threadIdx.x] =
        (tile + threadIdx.y < n && col < n) ? b[(tile + threadIdx.y) * n + col] : 0.0f;
    __syncthreads();
    for (int k = 0; k < 16; ++k) sum += as[threadIdx.y][k] * bs[k][threadIdx.x];
    __syncthreads();
  }
  if (row < n && col < n) c[row * n + col] = sum;
}

__global__ void conv5_kernel(const float* in, float* out, int n) {
  const int x = blockIdx.x * 32 + threadIdx.x;
  const int y = blockIdx.y * 32 + threadIdx.y;
  if (x >= n || y >= n) return;
  float sum = 0.0f;
  for (int dy = -2; dy <= 2; ++dy) {
    int yy = y + dy;
    if (yy < 0) yy = 0;
    if (yy >= n) yy = n - 1;
    for (int dx = -2; dx <= 2; ++dx) {
      int xx = x + dx;
      if (xx < 0) xx = 0;
      if (xx >= n) xx = n - 1;
      sum += in[yy * n + xx] * 0.04f;
    }
  }
  out[y * n + x] = sum;
}

__global__ void histogram_kernel(const uint32_t* data, uint32_t* bins, size_t n) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i < n) atomicAdd(&bins[data[i] & 255u], 1u);
}

__global__ void random_kernel(float* out, size_t n, uint32_t seed) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i >= n) return;
  uint32_t x = static_cast<uint32_t>(i) * 1664525u + seed;
  x ^= x << 13;
  x ^= x >> 17;
  x ^= x << 5;
  out[i] = static_cast<float>(x & 0x00ffffffu) / 16777216.0f;
}

__global__ void fill_u32_kernel(uint32_t* out, size_t n, uint32_t seed) {
  const size_t i = static_cast<size_t>(blockIdx.x) * blockDim.x + threadIdx.x;
  if (i >= n) return;
  uint32_t x = static_cast<uint32_t>(i) * 1103515245u + seed;
  x ^= x << 13;
  x ^= x >> 17;
  x ^= x << 5;
  out[i] = x;
}

enum class Workload { VectorAdd, Copy, Transpose, Reduction, Gemm, Conv, AtomicHist, Random };

bool parse_workload(const std::string& name, Workload& workload) {
  if (name == "vector_add") workload = Workload::VectorAdd;
  else if (name == "copy") workload = Workload::Copy;
  else if (name == "transpose") workload = Workload::Transpose;
  else if (name == "reduction") workload = Workload::Reduction;
  else if (name == "gemm") workload = Workload::Gemm;
  else if (name == "conv") workload = Workload::Conv;
  else if (name == "atomic_hist") workload = Workload::AtomicHist;
  else if (name == "random") workload = Workload::Random;
  else return false;
  return true;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 7) {
    std::fprintf(stderr,
                 "usage: %s DEVICE WORKLOAD SECONDS START_FILE READY_FILE LOG_FILE\n",
                 argv[0]);
    return 2;
  }
  const int device = std::atoi(argv[1]);
  const std::string workload_name = argv[2];
  const double seconds = std::atof(argv[3]);
  const std::string start_file = argv[4];
  const std::string ready_file = argv[5];
  const std::string log_file = argv[6];
  Workload workload = Workload::VectorAdd;
  if (device < 0 || seconds <= 0.0 || !parse_workload(workload_name, workload)) {
    std::fprintf(stderr, "ERROR: invalid device/workload/seconds\n");
    return 2;
  }
  if (!hip_ok(hipSetDevice(device), "hipSetDevice")) return 3;

  void* buffer_a = nullptr;
  void* buffer_b = nullptr;
  void* buffer_c = nullptr;
  const size_t n_float = 1u << 24;   // 16M floats = 64 MiB
  const size_t n_copy = 1u << 24;
  const size_t n_hist = 1u << 24;
  const int n_matrix = 2048;         // transpose/conv
  const int n_gemm = 512;
  size_t a_bytes = 0, b_bytes = 0, c_bytes = 0;
  if (workload == Workload::VectorAdd) {
    a_bytes = b_bytes = c_bytes = n_float * sizeof(float);
  } else if (workload == Workload::Copy || workload == Workload::Reduction ||
             workload == Workload::Random) {
    a_bytes = n_float * sizeof(float);
    if (workload == Workload::Copy) b_bytes = n_float * sizeof(float);
    if (workload == Workload::Reduction) b_bytes = 1024 * sizeof(float);
  } else if (workload == Workload::Transpose || workload == Workload::Conv) {
    a_bytes = b_bytes = static_cast<size_t>(n_matrix) * n_matrix * sizeof(float);
  } else if (workload == Workload::Gemm) {
    a_bytes = b_bytes = c_bytes = static_cast<size_t>(n_gemm) * n_gemm * sizeof(float);
  } else if (workload == Workload::AtomicHist) {
    a_bytes = n_hist * sizeof(uint32_t);
    b_bytes = 256 * sizeof(uint32_t);
  }
  if (!hip_ok(hipMalloc(&buffer_a, a_bytes), "hipMalloc a") ||
      (b_bytes && !hip_ok(hipMalloc(&buffer_b, b_bytes), "hipMalloc b")) ||
      (c_bytes && !hip_ok(hipMalloc(&buffer_c, c_bytes), "hipMalloc c"))) {
    return 4;
  }
  if (workload == Workload::AtomicHist) {
    hipLaunchKernelGGL(fill_u32_kernel, dim3((n_hist + kThreads - 1) / kThreads),
                       dim3(kThreads), 0, 0,
                       static_cast<uint32_t*>(buffer_a), n_hist, 12345u);
    if (!hip_ok(hipGetLastError(), "launch fill histogram") ||
        !hip_ok(hipDeviceSynchronize(), "sync fill histogram")) return 5;
  }

  auto launch_once = [&](uint32_t iteration) -> bool {
    switch (workload) {
      case Workload::VectorAdd:
        hipLaunchKernelGGL(vector_add_kernel, dim3((n_float + kThreads - 1) / kThreads),
                           dim3(kThreads), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b),
                           static_cast<float*>(buffer_c), n_float);
        break;
      case Workload::Copy:
        hipLaunchKernelGGL(copy_kernel, dim3((n_copy + kThreads - 1) / kThreads),
                           dim3(kThreads), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b), n_copy);
        break;
      case Workload::Transpose:
        hipLaunchKernelGGL(transpose_kernel, dim3(n_matrix / 32, n_matrix / 32),
                           dim3(32, 32), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b), n_matrix);
        break;
      case Workload::Reduction:
        hipLaunchKernelGGL(reduction_kernel, dim3(1024), dim3(kThreads), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b), n_float);
        break;
      case Workload::Gemm:
        hipLaunchKernelGGL(gemm_kernel, dim3(n_gemm / 16, n_gemm / 16), dim3(16, 16), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b),
                           static_cast<float*>(buffer_c), n_gemm);
        break;
      case Workload::Conv:
        hipLaunchKernelGGL(conv5_kernel, dim3(n_matrix / 32, n_matrix / 32), dim3(32, 32), 0, 0,
                           static_cast<float*>(buffer_a), static_cast<float*>(buffer_b), n_matrix);
        break;
      case Workload::AtomicHist:
        if (!hip_ok(hipMemset(buffer_b, 0, 256 * sizeof(uint32_t)), "clear histogram")) return false;
        hipLaunchKernelGGL(histogram_kernel, dim3((n_hist + kThreads - 1) / kThreads),
                           dim3(kThreads), 0, 0,
                           static_cast<uint32_t*>(buffer_a), static_cast<uint32_t*>(buffer_b), n_hist);
        break;
      case Workload::Random:
        hipLaunchKernelGGL(random_kernel, dim3((n_float + kThreads - 1) / kThreads),
                           dim3(kThreads), 0, 0, static_cast<float*>(buffer_a), n_float,
                           iteration + 12345u);
        break;
    }
    return hip_ok(hipGetLastError(), "launch workload kernel") &&
           hip_ok(hipDeviceSynchronize(), "synchronize workload kernel");
  };

  // Warm up the CUDA/HIP runtime, kernel module, allocator, and caches before the
  // labelled window. The monitor is already waiting on the shared future start.
  if (!launch_once(0) || !launch_once(1)) {
    if (buffer_c) hipFree(buffer_c);
    if (buffer_b) hipFree(buffer_b);
    if (buffer_a) hipFree(buffer_a);
    return 5;
  }

  std::ofstream ready(ready_file);
  ready << "ready\n";
  ready.close();
  const StartTime start_time = wait_for_start_file(start_file);
  const auto steady_now = std::chrono::steady_clock::now();
  std::chrono::steady_clock::time_point start_steady;
  if (start_time.has_steady) {
    start_steady = std::chrono::steady_clock::time_point(
        std::chrono::duration_cast<std::chrono::steady_clock::duration>(
            std::chrono::duration<double>(start_time.steady_epoch)));
  } else {
    const double wall_now = static_cast<double>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count()) / 1e9;
    start_steady = steady_now + std::chrono::duration_cast<
        std::chrono::steady_clock::duration>(
        std::chrono::duration<double>(start_time.wall_epoch - wall_now));
  }
  wait_until_steady(start_steady);
  const auto deadline = start_steady + std::chrono::duration_cast<
      std::chrono::steady_clock::duration>(std::chrono::duration<double>(seconds));
  uint32_t iterations = 0;
  while (std::chrono::steady_clock::now() < deadline) {
    if (!launch_once(iterations)) {
      if (buffer_c) hipFree(buffer_c);
      if (buffer_b) hipFree(buffer_b);
      if (buffer_a) hipFree(buffer_a);
      return 6;
    }
    ++iterations;
  }
  if (buffer_c) hipFree(buffer_c);
  if (buffer_b) hipFree(buffer_b);
  if (buffer_a) hipFree(buffer_a);
  std::ofstream log(log_file);
  log << "status=complete workload=" << workload_name << " seconds=" << seconds
      << " iterations=" << iterations << "\n";
  std::fprintf(stderr, "status=complete workload=%s seconds=%.6f iterations=%u\n",
               workload_name.c_str(), seconds, iterations);
  return 0;
}

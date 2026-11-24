cmake_minimum_required(VERSION 3.21)
project(mi210_transfer_lab LANGUAGES CXX)
find_program(HIPCC hipcc HINTS /opt/rocm/bin REQUIRED)
set(BENCH "${CMAKE_CURRENT_BINARY_DIR}/transfer_bench")
add_custom_command(OUTPUT "${BENCH}"
  COMMAND "${HIPCC}" -O2 -std=c++17 "${CMAKE_CURRENT_SOURCE_DIR}/src/transfer_bench.cpp" -o "${BENCH}"
  DEPENDS src/transfer_bench.cpp VERBATIM)
add_custom_target(transfer_benchmark ALL DEPENDS "${BENCH}")

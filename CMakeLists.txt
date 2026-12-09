cmake_minimum_required(VERSION 3.21)
project(mi210_transfer_lab LANGUAGES CXX)
find_program(HIPCC hipcc HINTS /opt/rocm/bin REQUIRED)
set(BENCH "${CMAKE_CURRENT_BINARY_DIR}/transfer_bench")
add_custom_command(OUTPUT "${BENCH}"
  COMMAND "${HIPCC}" -O2 -std=c++17 "${CMAKE_CURRENT_SOURCE_DIR}/src/transfer_bench.cpp" -o "${BENCH}"
  DEPENDS src/transfer_bench.cpp VERBATIM)
add_custom_target(transfer_benchmark ALL DEPENDS "${BENCH}")

set(TCC_BENCH "${CMAKE_CURRENT_BINARY_DIR}/tcc_probe")
add_custom_command(OUTPUT "${TCC_BENCH}"
  COMMAND "${HIPCC}" -O2 -std=c++17 "${CMAKE_CURRENT_SOURCE_DIR}/src/tcc_probe.cpp" -o "${TCC_BENCH}"
  DEPENDS src/tcc_probe.cpp VERBATIM)
add_custom_target(tcc_probe_benchmark ALL DEPENDS "${TCC_BENCH}")

set(TCC_CONTENTION_PILOT "${CMAKE_CURRENT_BINARY_DIR}/tcc_contention_pilot")
add_custom_command(OUTPUT "${TCC_CONTENTION_PILOT}"
  COMMAND "${HIPCC}" -O2 -std=c++17 "${CMAKE_CURRENT_SOURCE_DIR}/src/tcc_contention_pilot.cpp" -o "${TCC_CONTENTION_PILOT}"
  DEPENDS src/tcc_contention_pilot.cpp VERBATIM)
add_custom_target(tcc_contention_pilot DEPENDS "${TCC_CONTENTION_PILOT}")

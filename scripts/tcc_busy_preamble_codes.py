#!/usr/bin/env python3
"""32-slot simultaneous balanced calibration codes for TCC_BUSY lanes."""

from __future__ import annotations

CODE_LENGTH = 32
# Balanced 32nd code when 32 lanes are needed.  The other 31 codes are the
# nonzero rows of the Sylvester Hadamard matrix of order 32.  This extra
# weight-16 code has maximum absolute correlation 8 with those rows.
_EXTRA_CODE = "00011111101010111110010100000100"


def hadamard_signs(order: int) -> list[list[int]]:
    if order < 1 or order & (order - 1):
        raise ValueError("order must be a power of two")
    matrix = [[1]]
    while len(matrix) < order:
        matrix = [row + row for row in matrix] + [
            [-value for value in row] + row for row in matrix
        ]
    return matrix


def codes_for_lanes(lanes: int) -> list[list[int]]:
    """Return one balanced binary code of length 32 for each lane."""
    if not 1 <= lanes <= 32:
        raise ValueError("lanes must be in 1..32")
    matrix = hadamard_signs(CODE_LENGTH)
    codes: list[list[int]] = []
    for index in range(1, lanes + 1):
        if index < CODE_LENGTH:
            codes.append([1 if value == 1 else 0 for value in matrix[index]])
        else:
            codes.append([1 if character == "1" else 0
                          for character in _EXTRA_CODE])
    return codes


def symbols_for_codes(codes: list[list[int]]) -> list[str]:
    """One calibration symbol per slot; lanes are serialized in index order."""
    return ["".join(str(code[slot]) for code in codes)
            for slot in range(CODE_LENGTH)]

// Copyright (c) 2026 The Shbeeb Chain developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_PRIMITIVES_SHBEEBHASH_H
#define BITCOIN_PRIMITIVES_SHBEEBHASH_H

#include <uint256.h>

#include <span>

/**
 * ShbeebHash v1, Shbeeb Chain's proof of work: one 32x512x512 integer matrix multiply per guess,
 * the math AI models run on. Specification: contrib/shbeeb/shbeebhash.py.
 * @param header the 80-byte serialized block header
 */
uint256 ShbeebPowHash(std::span<const unsigned char> header);

#endif // BITCOIN_PRIMITIVES_SHBEEBHASH_H

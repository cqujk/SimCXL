/* SPDX-License-Identifier: BSD-3-Clause
 * Process-independent SimBricks THLink envelope ABI. No simulator pointers,
 * compiler-specific bitfields or gem5 object dependencies are allowed here.
 */
#ifndef __SIMBRICKS_THLink_TRANSPORT_MESSAGE_HH__
#define __SIMBRICKS_THLink_TRANSPORT_MESSAGE_HH__
#include <cstddef>
#include <cstdint>

namespace gem5::simbricks::THLink
{

enum WireType : uint8_t {
    ReadReq = 0x40, WriteReq = 0x41, ReadResp = 0x42,
    WriteResp = 0x43, Credit = 0x44, BISnoop = 0x45, BIResponse = 0x46,
    PackedFlit = 0x47
};
enum Role : uint32_t {
    Host = 1, SwitchUp = 2, SwitchDown = 3, Device = 4, SwitchFabric = 5
};

// Protocol 1 uses host/context as host labels. Protocols 2/3 use packed
// PID/LD/opcode fields; v3 adds coherence/BI via THLink_pbr_wire.hh. Versions cannot mix.
// Timestamp and ownership stay at the SimBricks base-protocol ABI offsets.
struct Message
{
    uint64_t transaction;
    uint64_t address;
    uint64_t sequence;
    uint32_t host;
    uint16_t length;
    uint16_t flags;
    uint64_t context;
    uint32_t status;
    uint32_t reserved;
    uint64_t timestamp;
    uint8_t pad[7];
    uint8_t own_type;
    uint8_t data[64];
};
static_assert(sizeof(Message) == 128);
static_assert(offsetof(Message, timestamp) == 48);
static_assert(offsetof(Message, own_type) == 63);
inline uint8_t type(const Message &m) { return m.own_type & 0x7f; }
inline void setType(Message &m, WireType t) { m.own_type = t; }

} // namespace gem5::simbricks::THLink
#endif

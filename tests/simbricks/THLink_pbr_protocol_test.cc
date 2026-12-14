/* SPDX-License-Identifier: BSD-3-Clause
 * Standalone ABI/semantic checks; no gem5 simulator is instantiated.
 */
#include <cassert>
#include <functional>
#include <iostream>
#include <stdexcept>
#include "simbricks/THLink_pbr_wire.hh"

using namespace gem5::simbricks::THLink;
namespace p = gem5::simbricks::THLink::pbr;

static unsigned checks = 0;
static void check(bool value)
{
    ++checks;
    if (!value) throw std::runtime_error("protocol assertion " + std::to_string(checks));
}
static void rejects(const std::function<void()> &f)
{
    ++checks;
    try { f(); } catch (const std::invalid_argument &) { return; }
    throw std::runtime_error("expected rejection at assertion " + std::to_string(checks));
}
static void roundTrip(const p::Transaction &original)
{
    const auto encoded = p::encode(original);
    const auto t = p::decode(encoded);
    check(t.tag == original.tag && t.hpa == original.hpa &&
          t.spid == original.spid && t.dpid == original.dpid &&
          t.ldid == original.ldid && t.length == original.length &&
          t.byteEnable == original.byteEnable && t.opcode == original.opcode &&
          t.format == original.format && t.status == original.status &&
          t.data == original.data);
}

int main()
{
    try {
        check(p::validWindow(0x100000000, 256ULL << 20));
        check(!p::validWindow(0x100000000, 60ULL << 20));
        check(!p::validWindow(1, 256ULL << 20));
        check(!p::validWindow(~uint64_t(0) - (128ULL << 20), 256ULL << 20));
        check(!p::validWindow(0xfffffffff0000000ULL, 256ULL << 20));
        check(p::flitSerializationTicks(128000000000ULL) == 2000);
        check(p::flitSerializationTicks(3000000000ULL) == 85334);
        rejects([] { p::flitSerializationTicks(0); });

        p::Transaction read;
        read.hpa = 0x100000000;
        read.tag = 0; // Tags need not be globally unique or nonzero.
        roundTrip(read);
        check(p::creditChannel(read) == 0);
        auto readResponse = p::responseFor(read, p::Status::Success);
        check(readResponse.hpa == 0 && readResponse.byteEnable == 0);
        check(p::creditChannel(readResponse) == 2);
        for (unsigned i = 0; i < 64; ++i) readResponse.data[i] = i ^ 0x5a;
        roundTrip(readResponse);
        check(p::Flit(readResponse).dataBytes() == 64);

        p::Transaction write = read;
        write.opcode = p::Opcode::MemWr;
        write.byteEnable = ~uint64_t(0);
        for (unsigned i = 0; i < 64; ++i) write.data[i] = i * 7;
        check(p::creditChannel(write) == 1);
        roundTrip(write);
        auto writeResponse = p::responseFor(write, p::Status::Success);
        check(p::creditChannel(writeResponse) == 3);
        check(p::Flit(writeResponse).dataBytes() == 0);
        roundTrip(writeResponse);

        for (const auto format : {p::Format::Host, p::Format::MLD, p::Format::PBR}) {
            for (auto request : {read, write}) {
                request.format = format;
                if (format == p::Format::MLD) request.ldid = 15;
                if (format == p::Format::PBR) {
                    request.spid = 0x10;
                    request.dpid = 0x40;
                }
                roundTrip(request);
                const auto response = p::responseFor(request, p::Status::AccessDenied);
                roundTrip(response);
                check(response.hpa == 0 && response.spid == 0);
                if (format == p::Format::PBR) check(response.dpid == 0x10);
                if (format == p::Format::MLD) check(response.ldid == 15);
                check(p::Flit(request).unusedBytes() > 0);
            }
        }

        p::Transaction partial = write;
        partial.opcode = p::Opcode::MemWrPtl;
        partial.hpa += 8;
        partial.length = 8;
        partial.byteEnable = 0xff00;
        roundTrip(partial);
        check(p::byteMask(63, 1) == (1ULL << 63));
        rejects([] { p::byteMask(63, 2); });
        rejects([&] { auto t = partial; t.byteEnable = 0xff; p::validate(t); });
        rejects([&] { auto t = partial; t.opcode = p::Opcode::MemWr; p::validate(t); });
        rejects([&] { auto t = read; t.opcode = p::Opcode::BISnp; p::validate(t); });
        rejects([&] { auto t = read; t.opcode = static_cast<p::Opcode>(255); p::validate(t); });
        rejects([&] { auto t = read; t.format = p::Format::PBR; t.dpid = 0xfff; p::validate(t); });
        rejects([&] { auto t = read; t.ldid = 1; p::validate(t); });
        rejects([&] { auto t = read; t.spid = 1; p::validate(t); });
        rejects([&] { auto t = readResponse; t.hpa = 64; p::validate(t); });
        rejects([&] { auto t = readResponse; t.format = p::Format::PBR; t.spid = 1; p::validate(t); });
        rejects([&] { auto m = p::encode(read); m.reserved ^= 1; p::decode(m); });
        rejects([&] { auto m = p::encode(read); m.context ^= 1ULL << 24; p::decode(m); });
        rejects([&] { auto m = p::encode(read); setType(m, WriteResp); p::decode(m); });
        rejects([&] { auto m = p::encode(read); m.flags = 128; p::decode(m); });

        auto ld0 = read, ld1 = read;
        ld0.format = ld1.format = p::Format::MLD;
        ld1.ldid = 1;
        check(p::encode(ld0).transaction == p::encode(ld1).transaction);
        check(p::encode(ld0).context != p::encode(ld1).context);
        std::cout << "THLink PBR PROTOCOL PASS: " << checks << " checks\n";
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}

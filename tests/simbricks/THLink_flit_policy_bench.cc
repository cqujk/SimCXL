/* SPDX-License-Identifier: BSD-3-Clause
 * Standalone production semantic-slot engine experiment, NOT gem5/network.
 * Inputs are a frozen saturated replay queue. Credit/dependency readiness is
 * assumed; this is not a closed-loop coherent transaction-flow generator.
 */
#include <algorithm>
#include <array>
#include <cstdint>
#include <iostream>
#include <map>
#include <numeric>
#include <random>
#include <stdexcept>
#include <string>
#include <vector>
#include "simbricks/THLink_flit_engine.hh"

namespace pbr = gem5::simbricks::THLink::pbr;
namespace sl = pbr::slot;

void check(bool okay, const char *why)
{
    if (!okay) throw std::runtime_error(why);
}

uint64_t identity(const pbr::Transaction &t)
{
    if (pbr::isBISnp(t) || pbr::isBIRsp(t))
        return (uint64_t(1) << 40) | (uint64_t(pbr::creditChannel(t)) << 24) |
            (uint64_t(t.biId) << 12) | t.biTag;
    return t.tag;
}

pbr::Transaction makeMessage(unsigned id, unsigned channel, pbr::Format fmt,
                             bool partial)
{
    pbr::Transaction t;
    t.tag = id + 1;
    t.hpa = uint64_t(id + 1) * 64;
    t.format = fmt;
    if (fmt == pbr::Format::PBR) { t.spid = 16; t.dpid = 48; }
    switch (pbr::Channel(channel)) {
      case pbr::Channel::Req: t.opcode = pbr::Opcode::MemRd; break;
      case pbr::Channel::RwD:
        t.opcode = partial ? pbr::Opcode::MemWrPtl : pbr::Opcode::MemWr;
        t.length = partial ? 8 : 64;
        t.byteEnable = partial ? 0xff : ~uint64_t(0);
        break;
      case pbr::Channel::DRS:
        t.opcode = pbr::Opcode::MemData;
        t.hpa = 0; t.spid = 0;
        if (fmt==pbr::Format::PBR) t.dpid=16;
        break;
      case pbr::Channel::NDR:
        t.opcode = pbr::Opcode::Cmp;
        t.hpa = 0; t.spid = 0;
        if (fmt==pbr::Format::PBR) t.dpid=16;
        break;
      case pbr::Channel::BISnp:
        t.opcode = pbr::Opcode::BISnp;
        t.coherent = true; t.biTag = id + 1; t.tag = 0;
        if (fmt==pbr::Format::PBR) { t.spid=48; t.dpid=16; }
        break;
      case pbr::Channel::BIRsp:
        t.opcode = pbr::Opcode::BIRsp;
        t.coherent = true; t.biTag = id + 1; t.tag = 0; t.hpa = 0;
        break;
    }
    if (pbr::hasData(t))
        for (unsigned byte = 0; byte < 64; ++byte)
            t.data[byte] = ((id + 1) * 71 + byte * 29) & 255;
    pbr::validate(t);
    return t;
}

void equal(const pbr::Transaction &a, const pbr::Transaction &b)
{
    check(a.tag==b.tag && a.hpa==b.hpa && a.byteEnable==b.byteEnable &&
        a.spid==b.spid && a.dpid==b.dpid && a.ldid==b.ldid && a.length==b.length &&
        a.coherent==b.coherent && a.needExclusive==b.needExclusive &&
        a.metaValue==b.metaValue && a.snoopType==b.snoopType &&
        a.biId==b.biId && a.biTag==b.biTag && a.format==b.format &&
        a.opcode==b.opcode && a.status==b.status && a.data==b.data,
        "RX reconstruction differs from frozen input");
}

struct Profile {
    std::string name, direction;
    std::array<unsigned, 6> counts;
};

std::vector<pbr::Transaction> inputFor(const Profile &p, pbr::Format fmt,
                                      const std::string &order, bool partial)
{
    std::array<unsigned,6> remaining = p.counts;
    std::vector<unsigned> classes;
    if (order=="alternating") {
        while (std::accumulate(remaining.begin(),remaining.end(),0U))
            for (unsigned c=0;c<6;++c)
                if (remaining[c]) { --remaining[c]; classes.push_back(c); }
    } else {
        for (unsigned c=0;c<6;++c)
            for (unsigned i=0;i<remaining[c];++i) classes.push_back(c);
        if (order=="shuffled") {
            std::mt19937 rng(9471);
            std::shuffle(classes.begin(),classes.end(),rng);
        }
    }
    std::vector<pbr::Transaction> result;
    unsigned rwds = 0;
    for (unsigned i=0;i<classes.size();++i) {
        if (classes[i]==unsigned(pbr::Channel::RwD)) ++rwds;
        result.push_back(makeMessage(i,classes[i],fmt,
            partial && classes[i]==unsigned(pbr::Channel::RwD) && rwds%2));
    }
    return result;
}

void experiment(const Profile &profile, pbr::Format fmt, const std::string &order,
                bool partial, sl::Policy policy, const std::string &policyName)
{
    auto queue = inputFor(profile,fmt,order,partial);
    std::map<uint64_t,pbr::Transaction> expected;
    std::array<std::vector<uint64_t>,6> orderExpected;
    std::array<size_t,6> received{};
    for (const auto &t : queue) {
        check(expected.emplace(identity(t),t).second,"duplicate frozen identity");
        orderExpected[pbr::creditChannel(t)].push_back(identity(t));
    }
    sl::Packer packer;
    sl::Decoder decoder;
    uint64_t flits=0,headers=0,headerSlots=0,dataSlots=0,beSlots=0,occupied=0,carry=0;
    uint64_t completed=0,expectedDataBytes=0,expectedBE=0;
    std::array<uint64_t,6> sumFirst{},maxFirst{},sumComplete{},maxComplete{},count{};
    for (const auto &t:queue) {
        expectedDataBytes += pbr::hasData(t) ? 64 : 0;
        expectedBE += t.opcode==pbr::Opcode::MemWrPtl;
    }
    while (!queue.empty() || packer.hasPending()) {
        auto result = packer.preview(queue,policy);
        check(result.flit.occupied,"packer stalled on saturated replay");
        for (auto index:result.consumed) {
            const auto c=pbr::creditChannel(queue.at(index));
            sumFirst[c]+=flits;
            maxFirst[c]=std::max(maxFirst[c],flits);
            ++count[c];
        }
        packer.commit(result);
        headers+=result.flit.headers;
        headerSlots+=result.flit.headerSlots;
        dataSlots+=result.flit.dataSlots;
        beSlots+=result.flit.trailerSlots;
        occupied+=result.flit.occupied;
        carry+=result.flit.carriedOut!=0;
        for (const auto &t:decoder.consume(result.flit)) {
            const auto key=identity(t);
            auto found=expected.find(key);
            check(found!=expected.end(),"lost/duplicate RX message");
            equal(found->second,t);
            const auto c=pbr::creditChannel(t);
            check(received[c]<orderExpected[c].size() &&
                  orderExpected[c][received[c]++]==key,"same-class FIFO reordered");
            sumComplete[c]+=flits+1;
            maxComplete[c]=std::max(maxComplete[c],flits+1);
            expected.erase(found); ++completed;
        }
        std::sort(result.consumed.rbegin(),result.consumed.rend());
        for (auto index:result.consumed) queue.erase(queue.begin()+index);
        check(++flits<10000,"no finite progress");
    }
    check(decoder.idle() && expected.empty(),"incomplete stream after drain");
    check(completed==512 && headers==512,"message count not conserved");
    check(dataSlots*16==expectedDataBytes && beSlots==expectedBE,
          "DATA/BE slot count not conserved");
    check(occupied==headerSlots+dataSlots+beSlots,"occupied slots not partitioned");
    std::cout << "{\"profile\":\""<<profile.name<<"\",\"direction\":\""<<profile.direction
        <<"\",\"format\":\""<<(fmt==pbr::Format::PBR ? "PBR":"HBR")
        <<"\",\"order\":\""<<order<<"\",\"half_RwD_partial\":"<<(partial?"true":"false")
        <<",\"policy\":\""<<policyName<<"\",\"messages\":"<<completed
        <<",\"flits\":"<<flits<<",\"wire_bytes\":"<<256*flits
        <<",\"occupied_slots\":"<<occupied<<",\"header_slots\":"<<headerSlots
        <<",\"data_slots\":"<<dataSlots<<",\"BE_slots\":"<<beSlots
        <<",\"empty_slots\":"<<15*flits-occupied<<",\"carry_flits\":"<<carry
        <<",\"validation\":\"all_fields_DATA_BE_per_class_FIFO_and_drain_PASS\",\"classes\":[";
    for (unsigned c=0;c<6;++c) {
        if (c) std::cout<<',';
        std::cout<<"{\"channel\":"<<c<<",\"messages\":"<<count[c]
            <<",\"sum_first_header_flit\":"<<sumFirst[c]
            <<",\"max_first_header_flit\":"<<maxFirst[c]
            <<",\"sum_reassembly_flit\":"<<sumComplete[c]
            <<",\"max_reassembly_flit\":"<<maxComplete[c]<<'}';
    }
    std::cout<<"]}\n";
}

int main()
{
    try {
        const std::vector<Profile> profiles={
            {"read-heavy","M2S",{384,96,0,0,0,32}},
            {"write-heavy","M2S",{96,384,0,0,0,32}},
            {"BI-reply-dense","M2S",{96,96,0,0,0,320}},
            {"balanced-downstream","M2S",{172,170,0,0,0,170}},
            {"data-heavy","S2M",{0,0,384,96,32,0}},
            {"completion-heavy","S2M",{0,0,96,384,32,0}},
            {"BI-snoop-dense","S2M",{0,0,96,96,320,0}},
            {"balanced-upstream","S2M",{0,0,172,170,170,0}},
        };
        for (const auto &p:profiles)
            for (auto fmt:{pbr::Format::Host,pbr::Format::PBR})
                for (const std::string order:{"grouped","alternating","shuffled"})
                    for (bool partial:{false,true}) {
                        if (partial && p.direction=="S2M") continue;
                        for (const auto &policy:std::vector<std::pair<sl::Policy,std::string>>{
                            {sl::Policy::Fifo,"fifo"},{sl::Policy::SlotAware,"slot-aware"},
                            {sl::Policy::Critical,"critical"}})
                            experiment(p,fmt,order,partial,policy.first,policy.second);
                    }
    } catch (const std::exception &error) {
        std::cerr<<error.what()<<'\n'; return 1;
    }
}

/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef __SIMBRICKS_THLink_DC_CONTROL_HH__
#define __SIMBRICKS_THLink_DC_CONTROL_HH__

#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <string>
#include "base/logging.hh"

namespace gem5::simbricks::THLink
{
// Out-of-band simulator control, never a THLink.mem payload. One local socket
// per endpoint binds identity to the topology, not to guest-supplied data.
class DcControl
{
    int fd = -1;
  public:
    using Frame = std::array<uint64_t, 8>; // x86-64 local ABI, see THLink_fm.py
    explicit DcControl(const std::string &path)
    {
        if (path.empty()) return;
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        fatal_if(path.size() >= sizeof(addr.sun_path), "FM socket path too long");
        std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);
        fd = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
        fatal_if(fd < 0 || ::connect(fd, reinterpret_cast<sockaddr *>(&addr),
                 sizeof(addr)) < 0, "FM connection failed: %s", strerror(errno));
    }
    ~DcControl() { if (fd >= 0) ::close(fd); }
    DcControl(const DcControl &) = delete;
    bool enabled() const { return fd >= 0; }
    void send(const Frame &f) const
    {
        const auto n = ::send(fd, f.data(), sizeof(f), MSG_NOSIGNAL | MSG_DONTWAIT);
        panic_if(n != sizeof(f), "FM control send failed: %s", strerror(errno));
    }
    bool receive(Frame &f) const
    {
        const auto n = ::recv(fd, f.data(), sizeof(f), MSG_DONTWAIT | MSG_TRUNC);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return false;
        panic_if(n != sizeof(f), "FM closed or malformed control frame (%d)", n);
        return true;
    }
};
}
#endif

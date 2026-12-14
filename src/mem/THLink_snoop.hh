/* SPDX-License-Identifier: BSD-3-Clause
 * Internal timing completion tracker for THLink-originated Classic snoops.
 * Ordinary cache traffic has no extension and follows the original paths.
 */
#ifndef __MEM_THLink_SNOOP_HH__
#define __MEM_THLink_SNOOP_HH__
#include <functional>
#include <memory>
#include <vector>
#include "mem/request.hh"

namespace gem5
{
struct THLinkSnoopProgress
{
    unsigned deferred = 0;
    bool needsReprobe = false;
    std::function<void()> changed;
};
class THLinkSnoopTracking : public Extension<Request, THLinkSnoopTracking>
{
  public:
    std::shared_ptr<THLinkSnoopProgress> progress;
    explicit THLinkSnoopTracking(std::shared_ptr<THLinkSnoopProgress> p)
        : progress(std::move(p)) {}
    std::unique_ptr<ExtensionBase> clone() const override
    { return std::make_unique<THLinkSnoopTracking>(progress); }
};
// An overlapping invalidation may already own the MSHR ordering point.
// Attach a completion observer to its existing target request without adding
// production fields to MSHR. Cloned requests share the observer list; the
// first completed target drains it exactly once.
class THLinkSnoopWaiters : public Extension<Request, THLinkSnoopWaiters>
{
  public:
    std::shared_ptr<std::vector<std::shared_ptr<THLinkSnoopProgress>>> waiters =
        std::make_shared<std::vector<std::shared_ptr<THLinkSnoopProgress>>>();
    std::unique_ptr<ExtensionBase> clone() const override
    {
        auto copy = std::make_unique<THLinkSnoopWaiters>();
        copy->waiters = waiters;
        return copy;
    }
};

// Captured before processing a target, as processing may delete the packet.
// Observer callbacks schedule a later event, after the enclosing fill has
// finished updating tag state and the MSHR has been retired/rearmed.
class THLinkSnoopTargetCompletion
{
    std::shared_ptr<THLinkSnoopWaiters> completion;
  public:
    explicit THLinkSnoopTargetCompletion(const RequestPtr &request)
        : completion(request->getExtension<THLinkSnoopWaiters>()) {}
    ~THLinkSnoopTargetCompletion()
    {
        if (!completion) return;
        std::vector<std::shared_ptr<THLinkSnoopProgress>> waiters;
        waiters.swap(*completion->waiters);
        for (auto &progress : waiters) {
            assert(progress->deferred);
            --progress->deferred;
            if (progress->changed) progress->changed();
        }
    }
};
}
#endif

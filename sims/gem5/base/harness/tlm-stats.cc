/*
 * Copyright (c) 2014 ARM Limited
 * All rights reserved
 *
 * The license below extends only to copyright in the software and shall
 * not be construed as granting a license to any other intellectual
 * property including but not limited to intellectual property relating
 * to a hardware implementation of the functionality of the software
 * licensed hereunder.  You may use the software subject to the license
 * terms below provided that you ensure that this notice is replicated
 * unmodified and in its entirety in all distributions of the software,
 * modified or unmodified, in source code or in binary form.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are
 * met: redistributions of source code must retain the above copyright
 * notice, this list of conditions and the following disclaimer;
 * redistributions in binary form must reproduce the above copyright
 * notice, this list of conditions and the following disclaimer in the
 * documentation and/or other materials provided with the distribution;
 * neither the name of the copyright holders nor the names of its
 * contributors may be used to endorse or promote products derived from
 * this software without specific prior written permission.
 *
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
 * "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
 * LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
 * A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
 * OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
 * SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
 * LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
 * DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
 * THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
 * (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
 * OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 */

/**
 * @file
 *
 *  C++-only configuration stats handling example
 *
 *  Register with: gem5::statistics::registerHandlers(statsReset, statsDump)
 *
 *  MLPS (E57): replaces util/systemc/gem5_within_systemc/stats.cc of gem5
 *  v25.1.0.1 in the util/tlm build (sims/gem5/base/Dockerfile, step 9a).
 *  Since gem5 v21 the statistics of SimObjects live in the statistics::Group
 *  tree and no longer in the global statsList(); the stock file dumps only
 *  statsList(), so m5out/stats-systemc.txt carried no values at all.
 *  statsBind() builds the tree that m5.stats._bindStatHierarchy builds in a
 *  Python run (every config.ini object below its enclosing object, named by
 *  the last part of its name) and enables its statistics like
 *  m5.stats.enable(); statsDump() and statsReset() treat the tree like
 *  m5.stats.dump() and m5.stats.reset() and the remaining global statistics
 *  as before. Statistics only observe: the simulated ticks do not change.
 */

#include <iostream>
#include <list>
#include <map>
#include <string>

#include "base/logging.hh"
#include "base/output.hh"
#include "base/statistics.hh"
#include "base/stats/group.hh"
#include "base/stats/text.hh"
#include "sim/sim_object.hh"
#include "stats.hh"

namespace CxxConfig
{

namespace
{

/** Root of the statistics tree (object "root"); null until statsBind(). */
gem5::statistics::Group *treeRoot = nullptr;

template <typename F>
void
forEachTreeStat(gem5::statistics::Group *group, F f)
{
    for (gem5::statistics::Info *info : group->getStats())
        f(info);
    for (auto &child : group->getStatGroups())
        forEachTreeStat(child.second, f);
}

void
dumpGroup(gem5::statistics::Output *output, gem5::statistics::Group *group)
{
    for (gem5::statistics::Info *info : group->getStats())
        info->visit(*output);
    for (auto &child : group->getStatGroups()) {
        output->beginGroup(child.first.c_str());
        dumpGroup(output, child.second);
        output->endGroup();
    }
}

} // anonymous namespace

void statsPrepare()
{
    std::list<gem5::statistics::Info *> stats = gem5::statistics::statsList();

    /* gather_stats -> prepare */
    for (auto i = stats.begin(); i != stats.end(); ++i)
        (*i)->prepare();

    if (treeRoot)
        forEachTreeStat(treeRoot,
            [](gem5::statistics::Info *info) { info->prepare(); });
}

void statsDump()
{
    bool desc = true;
    gem5::statistics::Output *output =
        gem5::statistics::initText(filename, desc, true);

    gem5::statistics::processDumpQueue();

    std::list<gem5::statistics::Info *> stats = gem5::statistics::statsList();

    statsEnable();
    if (treeRoot)
        treeRoot->preDumpStats();
    statsPrepare();

    output->begin();
    /* m5.stats._dump_to_visitor: the tree first, then the global list */
    if (treeRoot)
        dumpGroup(output, treeRoot);
    for (auto i = stats.begin(); i != stats.end(); ++i)
        (*i)->visit(*output);
    output->end();
}

void statsReset()
{
    std::cerr << "Stats reset\n";

    if (treeRoot)
        treeRoot->resetStats();

    std::list<gem5::statistics::Info *> stats = gem5::statistics::statsList();
    for (auto i = stats.begin(); i != stats.end(); ++i)
        (*i)->reset();

    gem5::statistics::processResetQueue();
}

void statsEnable()
{
    std::list<gem5::statistics::Info *> stats = gem5::statistics::statsList();

    for (auto i = stats.begin(); i != stats.end(); ++i)
        (*i)->enable();
}

void statsBind(const std::map<std::string, gem5::SimObject *> &objects)
{
    auto root = objects.find("root");
    if (root == objects.end())
        fatal("MLPS (E57): config.ini has no object \"root\"\n");
    if (treeRoot)
        fatal("MLPS (E57): statistics tree bound twice\n");
    treeRoot = root->second;

    for (const auto &entry : objects) {
        const std::string &name = entry.first;
        if (entry.second == root->second)
            continue;
        const std::string::size_type last = name.rfind('.');
        const std::string leaf =
            last == std::string::npos ? name : name.substr(last + 1);
        /* the enclosing object: the longest prefix present in config.ini,
         * else the root (top-level objects carry no "root." prefix) */
        gem5::statistics::Group *parent = treeRoot;
        std::string up = name;
        for (std::string::size_type dot = up.rfind('.');
                dot != std::string::npos; dot = up.rfind('.')) {
            up.erase(dot);
            auto it = objects.find(up);
            if (it != objects.end()) {
                parent = it->second;
                break;
            }
        }
        parent->addStatGroup(leaf.c_str(), entry.second);
    }

    /* m5.stats.enable() */
    forEachTreeStat(treeRoot, [](gem5::statistics::Info *info) {
        if (!info->check() || !info->baseCheck())
            fatal("statistic '%s' (%d) was not properly initialized "
                  "by a regStats() function\n", info->name, info->id);
        info->enable();
    });
    if (!gem5::statistics::enabled())
        gem5::statistics::enable();
}

}

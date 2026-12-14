/*
 * mlps-dramsys-harness - SystemC-TLM-Orakel fuer den MLPS-Prototyp (R6, D65).
 *
 * Bindet DRAMSys als Library ein (echte TLM-AT-Kopplung ueber tSocket) und
 * spricht auf stdio ein zeilenbasiertes Orakel-Protokoll. Der Java-Child
 * (de.fzi.mlps.wrapper.dramsysrs) fragt je Job DRAM-Zugriffsbatches an und
 * erhaelt die SIMULIERTE Zeit - das ist der "volle TLM-Harness"-Pfad
 * (Nutzer-Entscheid 28.07., statt Batch-Kalibrierung).
 *
 * Protokoll (eine Zeile pro Kommando/Antwort; stdout enthaelt zusaetzlich
 * SystemC-/DRAMSys-Banner -> der Client filtert auf die Praefixe
 * MLPS-DRAMSYS / PONG / TIME / ERR):
 *   -> beim Start:        MLPS-DRAMSYS-HARNESS 1 READY <config>
 *   PING                  -> PONG
 *   SIM <n> [<stride>]    -> TIME <ps>     (n Transaktionen, 64-B-Bursts,
 *                            Lese/Schreib-Wechsel, Adressfortschritt <stride>,
 *                            Antwort = simulierte Zeit des Batches in ps)
 *   STATS                 -> STATS <name>=<wert> ...   (E26, Zustandsgroessen)
 *   QUIT / EOF            -> sauberes sc_stop
 *
 * Determinismus: reine virtuelle Zeit, feste Adressfolge (persistenter
 * Zeiger, Wrap bei memorySize) - gleiche Kommandofolge => gleiche Zeiten.
 *
 * Zustandsgroessen (E26): STATS liefert Werte des letzten Batches
 * (batch.*), Summen seit Start (total.*), die Statistik von DRAMSys selbst
 * (stat.<Modul>.<Groesse>, Stats::StatsProvider) und mit DRAMPower die
 * Energie (energy.*). Alles wird nur beobachtet; die TLM-Folge ist dieselbe.
 *   - Latenz je Transaktion = BEGIN_RESP - BEGIN_REQ (ns).
 *   - DRAM-Kommandos (ACT, PRE, RD, WR, REF, ...) zaehlt ein Trace-Callback
 *     an jedem Controller; mit Power-Analyse kommen sie aus DRAMPower (dann
 *     belegt DRAMSys den Callback selbst).
 *   - Zeilentreffer = 1 - ACT / (RD + WR + RDA + WRA): Zugriffe ohne
 *     eigenes Aktivieren der Zeile.
 * Umgebung:
 *   MLPS_DRAMSYS_DB=1     Datenbank-Aufzeichnung laut Konfiguration behalten
 *                         (Vorgabe: aus; die Trace-Datenbank waechst sonst
 *                         unbegrenzt und wird von MLPS nicht gelesen)
 *   MLPS_DRAMSYS_POWER=1  Power-Analyse mit DRAMPower einschalten (nur fuer
 *                         Standards, die DRAMPower kennt: DDR4/5, LPDDR4/5)
 */

#include <DRAMSys/DRAMSys.h>
#include <DRAMSys/configuration/json/DRAMSysConfiguration.h>
#include <DRAMSys/controller/Command.h>
#include <DRAMSys/controller/Controller.h>
#include <DRAMSys/statistics/Group.h>
#include <DRAMSys/statistics/Stat.h>
#include <DRAMSys/statistics/StatsProvider.h>
#ifdef USE_DRAMPOWER
#include <DRAMSys/power/DRAMPowerAdapter.h>
#endif

#include <systemc>
#include <tlm>
#include <tlm_utils/simple_initiator_socket.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <sstream>
#include <string>
#include <unordered_map>
#include <vector>

namespace
{

/* Minimaler TLM-Memory-Manager (Referenzzaehlung fuer AT-Payloads). */
class PayloadPool : public tlm::tlm_mm_interface
{
public:
    tlm::tlm_generic_payload* alloc()
    {
        if (pool.empty())
        {
            return new tlm::tlm_generic_payload(this);
        }
        tlm::tlm_generic_payload* p = pool.back();
        pool.pop_back();
        return p;
    }

    void free(tlm::tlm_generic_payload* p) override
    {
        p->reset();
        pool.push_back(p);
    }

private:
    std::vector<tlm::tlm_generic_payload*> pool;
};

bool envFlag(const char* name)
{
    const char* v = std::getenv(name);
    return v != nullptr && v[0] != '\0' && v[0] != '0' && v[0] != 'f' && v[0] != 'F';
}

std::string num(double v)
{
    if (std::isnan(v))
        return "NaN";
    if (std::isinf(v))
        return v > 0 ? "Infinity" : "-Infinity";
    char buf[40];
    std::snprintf(buf, sizeof buf, "%.17g", v);
    return buf;
}

/* E26: DRAM-Kommandos je Art (Index = DRAMSys::Command::Type). */
using CommandCounts = std::array<std::uint64_t, DRAMSys::Command::END_ENUM>;

} // namespace

class MlpsHarness : public sc_core::sc_module
{
public:
    // SystemC 2.3.x verlangt SC_HAS_PROCESS fuer SC_THREAD im Konstruktor;
    // in SystemC 3.x ist das Makro obsolet (dann leer/abwesend).
#if defined(SC_HAS_PROCESS)
    SC_HAS_PROCESS(MlpsHarness);
#endif

    tlm_utils::simple_initiator_socket<MlpsHarness> socket{"mlps_socket"};

    MlpsHarness(const sc_core::sc_module_name& name, DRAMSys::DRAMSys& dram,
                std::string configName, bool powerAnalysis, bool countCommands) :
        sc_core::sc_module(name),
        memSize(dram.memorySize()),
        configName(std::move(configName)),
        dram(dram),
        powerAnalysis(powerAnalysis),
        countCommands(countCommands)
    {
        socket.register_nb_transport_bw(this, &MlpsHarness::nbTransportBw);
        totalCommands.fill(0);
        batchCommands.fill(0);
        // E26: Kommandos zaehlen. Mit Power-Analyse oder Datenbank belegt
        // DRAMSys den Trace-Callback selbst; mit Power zaehlt DRAMPower.
        if (countCommands)
        {
            for (auto* controller : findAll<DRAMSys::Controller>(&dram))
            {
                controller->registerTraceCallback(
                    [this](tlm::tlm_generic_payload const&, tlm::tlm_phase const& phase,
                           sc_core::sc_time const&)
                    {
                        const auto type = static_cast<std::uint8_t>(DRAMSys::Command(phase));
                        if (type < DRAMSys::Command::END_ENUM)
                        {
                            ++totalCommands[type];
                            ++batchCommands[type];
                        }
                    });
            }
        }
        SC_THREAD(process);
    }

private:
    void process()
    {
        std::cout << "MLPS-DRAMSYS-HARNESS 1 READY " << configName << std::endl;
        std::string line;
        while (std::getline(std::cin, line))
        {
            std::istringstream iss(line);
            std::string cmd;
            iss >> cmd;
            if (cmd.empty())
            {
                continue;
            }
            if (cmd == "PING")
            {
                std::cout << "PONG" << std::endl;
            }
            else if (cmd == "QUIT")
            {
                break;
            }
            else if (cmd == "STATS")
            {
                std::cout << "STATS" << statsLine() << std::endl;
            }
            else if (cmd == "SIM")
            {
                std::uint64_t n = 0;
                std::uint64_t stride = 64;
                iss >> n >> stride;
                if (n == 0)
                {
                    std::cout << "ERR SIM braucht <n> [stride]" << std::endl;
                    continue;
                }
                runBatch(n, stride == 0 ? 64 : stride);
            }
            else
            {
                std::cout << "ERR unbekanntes Kommando: " << cmd << std::endl;
            }
        }
        sc_core::sc_stop();
    }

    void runBatch(std::uint64_t n, std::uint64_t stride)
    {
        const sc_core::sc_time t0 = sc_core::sc_time_stamp();
        responses = 0;
        expected = n;
        beginBatch();
        for (std::uint64_t i = 0; i < n; ++i)
        {
            tlm::tlm_generic_payload* p = pool.alloc();
            p->acquire();
            sent[p] = sc_core::sc_time_stamp();   // E26: Latenzmessung
            p->set_command((i % 2 == 0) ? tlm::TLM_READ_COMMAND : tlm::TLM_WRITE_COMMAND);
            p->set_address(nextAddr);
            nextAddr = (nextAddr + stride) % memSize;
            p->set_data_ptr(buffer);
            p->set_data_length(BURST_BYTES);
            p->set_streaming_width(BURST_BYTES);
            p->set_byte_enable_ptr(nullptr);
            p->set_byte_enable_length(0);
            p->set_dmi_allowed(false);
            p->set_response_status(tlm::TLM_INCOMPLETE_RESPONSE);

            tlm::tlm_phase phase = tlm::BEGIN_REQ;
            sc_core::sc_time delay = sc_core::SC_ZERO_TIME;
            const tlm::tlm_sync_enum ret = socket->nb_transport_fw(*p, phase, delay);
            if (ret == tlm::TLM_ACCEPTED)
            {
                // Request-Exklusionsregel: naechster BEGIN_REQ erst nach END_REQ.
                sc_core::wait(endReqEvent);
            }
            else if (ret == tlm::TLM_UPDATED)
            {
                if (phase == tlm::BEGIN_RESP)
                {
                    completeResponse(*p);
                }
                // phase == END_REQ: direkt weiter.
            }
            else // TLM_COMPLETED
            {
                completeResponse(*p);
            }
        }
        while (responses < expected)
        {
            sc_core::wait(allDoneEvent);
        }
        const sc_core::sc_time dt = sc_core::sc_time_stamp() - t0;
        const auto ps = static_cast<unsigned long long>(std::llround(dt.to_seconds() * 1e12));
        endBatch(n, dt);
        std::cout << "TIME " << ps << std::endl;
    }

    void completeResponse(tlm::tlm_generic_payload& p)
    {
        noteLatency(p);   // E26: vor release (Payload geht zurueck in den Pool)
        p.release();
        ++responses;
        if (responses >= expected)
        {
            allDoneEvent.notify(sc_core::SC_ZERO_TIME);
        }
    }

    tlm::tlm_sync_enum nbTransportBw(tlm::tlm_generic_payload& p, tlm::tlm_phase& phase,
                                     sc_core::sc_time& /*delay*/)
    {
        if (phase == tlm::END_REQ)
        {
            endReqEvent.notify(sc_core::SC_ZERO_TIME);
            return tlm::TLM_ACCEPTED;
        }
        if (phase == tlm::BEGIN_RESP)
        {
            completeResponse(p);
            phase = tlm::END_RESP;
            return tlm::TLM_UPDATED; // END_RESP im Rueckweg (Base-Protocol-konform)
        }
        return tlm::TLM_ACCEPTED;
    }

    // ---- E26: Zustandsgroessen ------------------------------------------------

    template <typename T> static std::vector<T*> findAll(sc_core::sc_object* root)
    {
        std::vector<T*> out;
        for (auto* child : root->get_child_objects())
        {
            if (auto* t = dynamic_cast<T*>(child))
                out.push_back(t);
            auto sub = findAll<T>(child);
            out.insert(out.end(), sub.begin(), sub.end());
        }
        return out;
    }

    void beginBatch()
    {
        batchCommands.fill(0);
        batchLatencies.clear();
        batchReadLatencySum = 0.0;
        batchWriteLatencySum = 0.0;
        batchReads = 0;
        batchWrites = 0;
#ifdef USE_DRAMPOWER
        if (powerAnalysis)
            powerCounters(batchStartCommands, batchStartEnergy);
#endif
    }

    void noteLatency(tlm::tlm_generic_payload& p)
    {
        auto it = sent.find(&p);
        if (it == sent.end())
            return;
        const double ns = (sc_core::sc_time_stamp() - it->second).to_seconds() * 1e9;
        sent.erase(it);
        batchLatencies.push_back(ns);
        if (p.is_read())
        {
            batchReadLatencySum += ns;
            ++batchReads;
        }
        else
        {
            batchWriteLatencySum += ns;
            ++batchWrites;
        }
        totalLatencySum += ns;
        ++totalTransactions;
        totalLatencyMax = std::max(totalLatencyMax, ns);
    }

    void endBatch(std::uint64_t n, const sc_core::sc_time& dt)
    {
        ++batches;
        lastBatchN = n;
        lastBatchSeconds = dt.to_seconds();
        totalBatchSeconds += lastBatchSeconds;
    }

    static double ratio(double a, double b)
    {
        return b > 0.0 ? a / b : std::numeric_limits<double>::quiet_NaN();
    }

    /* Treffer-Rate aus Kommandozaehlern: Zugriffe ohne eigenes ACT. */
    static void putCommands(std::map<std::string, double>& out, const std::string& prefix,
                            double act, double pre, double rd, double wr, double ref)
    {
        out[prefix + "act"] = act;
        out[prefix + "pre"] = pre;
        out[prefix + "rd"] = rd;
        out[prefix + "wr"] = wr;
        out[prefix + "ref"] = ref;
        const double cas = rd + wr;
        out[prefix + "rowHitRate"] = cas > 0.0 ? 1.0 - act / cas : std::numeric_limits<double>::quiet_NaN();
        out[prefix + "rowMisses"] = act;
    }

    static void sumCommands(const CommandCounts& c, double& act, double& pre, double& rd, double& wr,
                            double& ref)
    {
        using C = DRAMSys::Command;
        act = static_cast<double>(c[C::ACT]);
        pre = static_cast<double>(c[C::PREPB] + c[C::PRESB] + c[C::PREAB]);
        rd = static_cast<double>(c[C::RD] + c[C::RDA]);
        wr = static_cast<double>(c[C::WR] + c[C::WRA] + c[C::MWR] + c[C::MWRA]);
        ref = static_cast<double>(c[C::REFAB] + c[C::REFPB] + c[C::REFP2B] + c[C::REFSB]);
    }

#ifdef USE_DRAMPOWER
    struct PowerCommands
    {
        double act = 0, pre = 0, rd = 0, wr = 0, ref = 0;
    };

    struct PowerEnergy
    {
        double total = 0, core = 0, interface = 0;
    };

    void powerCounters(PowerCommands& cmds, PowerEnergy& energy)
    {
        cmds = PowerCommands{};
        energy = PowerEnergy{};
        const double tck = dram.getMemSpec().tCK.to_seconds();
        const auto now = static_cast<std::uint64_t>(std::llround(sc_core::sc_time_stamp().to_seconds() / tck));
        for (auto* adapter : findAll<DRAMSys::DRAMPowerAdapter>(&dram))
        {
            std::visit(
                [&](auto& var)
                {
                    auto& power = const_cast<std::remove_const_t<std::remove_reference_t<decltype(var)>>&>(var);
                    const auto st = power.getWindowStats(now);
                    for (const auto& b : st.bank)
                    {
                        cmds.act += static_cast<double>(b.counter.act);
                        cmds.pre += static_cast<double>(b.counter.pre + b.counter.preSameBank);
                        cmds.rd += static_cast<double>(b.counter.reads + b.counter.readAuto);
                        cmds.wr += static_cast<double>(b.counter.writes + b.counter.writeAuto);
                        cmds.ref += static_cast<double>(b.counter.refPerBank + b.counter.refPerTwoBanks
                                                        + b.counter.refSameBank);
                    }
                    for (const auto& r : st.rank_total)
                        cmds.ref += static_cast<double>(r.counter.refAllBank);
                    const double core = power.calcCoreEnergy(st).total();
                    const double itf = power.calcInterfaceEnergy(st).total();
                    energy.core += core;
                    energy.interface += itf;
                    energy.total += core + itf;
                },
                adapter->getDRAMPowerVariant());
        }
    }

    PowerCommands batchStartCommands;
    PowerEnergy batchStartEnergy;
#endif

    static void collectStats(sc_core::sc_object* obj, const std::string& path,
                             std::map<std::string, double>& out)
    {
        std::string childPath = path;
        if (auto* provider = dynamic_cast<DRAMSys::Stats::StatsProvider*>(obj))
        {
            provider->updateStats();
            collectGroup(provider->getStatGroup(), path, out);
            childPath = path.empty() ? provider->getStatGroup().name
                                     : path + "." + provider->getStatGroup().name;
        }
        for (auto* child : obj->get_child_objects())
            collectStats(child, childPath, out);
    }

    static void collectGroup(const DRAMSys::Stats::Group& g, const std::string& path,
                             std::map<std::string, double>& out)
    {
        const std::string base = path.empty() ? g.name : path + "." + g.name;
        for (const auto& stat : g.stats)
        {
            if (auto* scalar = dynamic_cast<DRAMSys::Stats::ScalarStat*>(stat.get()))
                out["stat." + base + "." + stat->name] = scalar->value;
            else if (auto* vec = dynamic_cast<DRAMSys::Stats::VectorStat*>(stat.get()))
                for (std::size_t i = 0; i < vec->values.size(); ++i)
                    out["stat." + base + "." + stat->name + "[" + std::to_string(i) + "]"] = vec->values[i];
        }
        for (const auto* sub : g.subGroups)
            collectGroup(*sub, base, out);
    }

    std::string statsLine()
    {
        const double nan = std::numeric_limits<double>::quiet_NaN();
        std::map<std::string, double> out;
        // letzter Batch
        out["batch.transactions"] = static_cast<double>(lastBatchN);
        out["batch.seconds"] = batches > 0 ? lastBatchSeconds : nan;
        out["batch.bandwidth"] = ratio(static_cast<double>(lastBatchN) * BURST_BYTES, lastBatchSeconds);
        std::vector<double> lat = batchLatencies;
        std::sort(lat.begin(), lat.end());
        double sum = 0.0;
        for (double v : lat)
            sum += v;
        out["batch.latencyMean"] = ratio(sum, static_cast<double>(lat.size()));
        out["batch.latencyMin"] = lat.empty() ? nan : lat.front();
        out["batch.latencyMax"] = lat.empty() ? nan : lat.back();
        // Nearest-Rank: Index ceil(0.95 n) - 1, ganzzahlig gerechnet
        out["batch.latencyP95"] = lat.empty() ? nan : lat[(19 * lat.size() + 19) / 20 - 1];
        out["batch.readLatencyMean"] = ratio(batchReadLatencySum, static_cast<double>(batchReads));
        out["batch.writeLatencyMean"] = ratio(batchWriteLatencySum, static_cast<double>(batchWrites));
        // Summen
        out["total.batches"] = static_cast<double>(batches);
        out["total.transactions"] = static_cast<double>(totalTransactions);
        out["total.batchSeconds"] = totalBatchSeconds;
        out["total.simSeconds"] = sc_core::sc_time_stamp().to_seconds();
        out["total.latencyMean"] = ratio(totalLatencySum, static_cast<double>(totalTransactions));
        out["total.latencyMax"] = totalTransactions > 0 ? totalLatencyMax : nan;
        double act, pre, rd, wr, ref;
        if (countCommands)
        {
            sumCommands(batchCommands, act, pre, rd, wr, ref);
            putCommands(out, "batch.", act, pre, rd, wr, ref);
            sumCommands(totalCommands, act, pre, rd, wr, ref);
            putCommands(out, "total.", act, pre, rd, wr, ref);
        }
#ifdef USE_DRAMPOWER
        if (powerAnalysis)
        {
            PowerCommands c;
            PowerEnergy e;
            powerCounters(c, e);
            putCommands(out, "batch.", c.act - batchStartCommands.act, c.pre - batchStartCommands.pre,
                        c.rd - batchStartCommands.rd, c.wr - batchStartCommands.wr,
                        c.ref - batchStartCommands.ref);
            putCommands(out, "total.", c.act, c.pre, c.rd, c.wr, c.ref);
            out["energy.total"] = e.total;
            out["energy.core"] = e.core;
            out["energy.interface"] = e.interface;
            out["energy.batch"] = e.total - batchStartEnergy.total;
            out["power.mean"] = ratio(e.total, sc_core::sc_time_stamp().to_seconds());
            out["power.batch"] = ratio(e.total - batchStartEnergy.total, lastBatchSeconds);
        }
#endif
        collectStats(&dram, "", out);
        std::string line;
        for (const auto& [k, v] : out)
            line += " " + k + "=" + num(v);
        return line;
    }

    static constexpr unsigned BURST_BYTES = 64;

    PayloadPool pool;
    unsigned char buffer[BURST_BYTES] = {};
    std::uint64_t memSize;
    std::string configName;
    std::uint64_t nextAddr = 0;
    std::uint64_t expected = 0;
    std::uint64_t responses = 0;
    sc_core::sc_event endReqEvent;
    sc_core::sc_event allDoneEvent;

    // E26
    DRAMSys::DRAMSys& dram;
    bool powerAnalysis;
    bool countCommands;
    std::unordered_map<const tlm::tlm_generic_payload*, sc_core::sc_time> sent;
    CommandCounts totalCommands{};
    CommandCounts batchCommands{};
    std::vector<double> batchLatencies;
    double batchReadLatencySum = 0.0;
    double batchWriteLatencySum = 0.0;
    std::uint64_t batchReads = 0;
    std::uint64_t batchWrites = 0;
    std::uint64_t batches = 0;
    std::uint64_t lastBatchN = 0;
    double lastBatchSeconds = 0.0;
    double totalBatchSeconds = 0.0;
    double totalLatencySum = 0.0;
    double totalLatencyMax = 0.0;
    std::uint64_t totalTransactions = 0;
};

int sc_main(int argc, char* argv[])
{
    std::string configPath = "/opt/dramsys/configs/ddr3-example.json";
    if (argc >= 2)
    {
        configPath = argv[1];
    }
    try
    {
        DRAMSys::Config::Configuration configuration =
            DRAMSys::Config::from_path(configPath.c_str());
        // E26: Trace-Datenbank nur auf Wunsch (waechst sonst unbegrenzt);
        // Power-Analyse (DRAMPower) nur auf Wunsch.
        if (!envFlag("MLPS_DRAMSYS_DB"))
            configuration.simconfig.DatabaseRecording = false;
        const bool power = envFlag("MLPS_DRAMSYS_POWER");
        if (power)
            configuration.simconfig.PowerAnalysis = true;
        const bool powerActive = configuration.simconfig.PowerAnalysis.value_or(false);
        const bool dbActive = configuration.simconfig.DatabaseRecording.value_or(false);
        DRAMSys::DRAMSys dram("DRAMSys", configuration);
        MlpsHarness harness("MlpsHarness", dram, configPath, powerActive, !powerActive && !dbActive);
        harness.socket.bind(dram.tSocket);
        sc_core::sc_start();
        return 0;
    }
    catch (const std::exception& e)
    {
        std::cout << "ERR Init fehlgeschlagen: " << e.what() << std::endl;
        return 1;
    }
}

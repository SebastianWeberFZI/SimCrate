# mlps-conf-caches.py - config.ini template of the CxxConfig run WITH caches (LR4, E55).
#
# Same system as mlps-conf.py (TimingSimpleCPU at 1 GHz, SE workload, memory behind
# the util/tlm transactor), plus a private L1 instruction and data cache and a
# shared L2 between the CPU and the memory bus - so that the gem5 statistics carry
# cache behaviour (l2MissRate, misses per kilo-instruction) for LR4. The sizes and
# latencies are those of gem5's learning example (configs/learning_gem5/part1/
# caches.py, L1D 64 KiB there, 32 KiB here: a typical embedded core).
#
# mlps-conf.py stays unchanged, so template.ini and every gem5 run without caches
# stay byte-identical (E23); a run selects this template with the option
# MLPS_GEM5_TEMPLATE=template-caches.ini. As with mlps-conf.py, only m5.instantiate
# (writes m5out/config.ini); gem5.opt ends afterwards because it does not know the
# port handler "tlm_slave" (it exists only in the SystemC binary) - expected.
import m5
from m5.objects import (
    AddrRange,
    Cache,
    ExternalSlave,
    L2XBar,
    Process,
    Root,
    SEWorkload,
    SimpleMemory,
    SrcClockDomain,
    System,
    SystemXBar,
    TimingSimpleCPU,
    VoltageDomain,
)

BINARY = "/opt/gem5/util-tlm/worker"  # the driver replaces cmd=/executable= per batch


class L1ICache(Cache):
    size = "16KiB"
    assoc = 2
    tag_latency = 2
    data_latency = 2
    response_latency = 2
    mshrs = 4
    tgts_per_mshr = 20


class L1DCache(Cache):
    size = "32KiB"
    assoc = 2
    tag_latency = 2
    data_latency = 2
    response_latency = 2
    mshrs = 4
    tgts_per_mshr = 20


class L2Cache(Cache):
    size = "256KiB"
    assoc = 8
    tag_latency = 20
    data_latency = 20
    response_latency = 20
    mshrs = 20
    tgts_per_mshr = 12


system = System()
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=VoltageDomain())
system.mem_mode = "timing"
system.mem_ranges = [AddrRange("512MiB")]

system.cpu = TimingSimpleCPU()
system.membus = SystemXBar()

system.cpu.icache = L1ICache()
system.cpu.dcache = L1DCache()
system.cpu.icache.cpu_side = system.cpu.icache_port
system.cpu.dcache.cpu_side = system.cpu.dcache_port
system.l2bus = L2XBar()
system.cpu.icache.mem_side = system.l2bus.cpu_side_ports
system.cpu.dcache.mem_side = system.l2bus.cpu_side_ports
system.l2cache = L2Cache()
system.l2cache.cpu_side = system.l2bus.mem_side_ports
system.l2cache.mem_side = system.membus.cpu_side_ports

system.cpu.createInterruptController()
system.system_port = system.membus.cpu_side_ports

# Page pool donor, unconnected (see mlps-conf.py, findings 12/13).
system.pool_mem = SimpleMemory(range=system.mem_ranges[0], in_addr_map=True)

system.tlm = ExternalSlave()
system.tlm.addr_ranges = system.mem_ranges
system.tlm.port_type = "tlm_slave"
system.tlm.port_data = "transactor"
system.tlm.port = system.membus.mem_side_ports

system.workload = SEWorkload.init_compatible(BINARY)
process = Process()
process.cmd = [BINARY, "1000", "64"]  # placeholder; the driver sets units/stride per batch
system.cpu.workload = process
system.cpu.createThreads()

root = Root(full_system=False, system=system)
m5.instantiate()
print("MLPS: config.ini with caches written (m5out/), no simulation in this run.")

# mlps-conf.py - erzeugt die config.ini-Vorlage fuer den CxxConfig-Lauf des
# util/tlm-slave_port-Beispiels (R7, D68).
#
# Warum eigenes Skript statt util/tlm/conf/tlm_elastic_slave.py: das
# stock-Conf ist Trace-Replay (TraceCPU + Elastic-Traces, die wir nicht
# haben - Panik "Could not open ...inst.gz", Befund 5. Anlauf). Wir wollen
# den SE-Modus mit dem demand-skalierten MLPS-Worker; die Speicherseite
# bleibt wie im stock-Conf ein ExternalSlave-Port ("tlm_slave"/"transactor"),
# den die SystemC-Seite des Beispiels bedient - voller util/tlm-Datenpfad.
#
# Es wird NUR instanziiert (m5.instantiate schreibt m5out/config.ini),
# nicht simuliert - die Simulation macht spaeter das SystemC-Binary via
# CxxConfigManager; der MLPS-Treiber ersetzt je Batch die cmd=-Zeile.
#
# ERWARTETER Abbruch: gem5.opt kennt den Port-Handler "tlm_slave" nicht
# (der ist nur im SystemC-Binary registriert) und stirbt in der Objekt-
# konstruktion NACH dem config.ini-Dump - der Dockerfile-Layer toleriert
# den Exit und prueft stattdessen die Datei (Befund 7. Anlauf, 29.07.).
import m5
from m5.objects import (
    AddrRange,
    ExternalSlave,
    Process,
    Root,
    SEWorkload,
    SrcClockDomain,
    System,
    SystemXBar,
    TimingSimpleCPU,
    VoltageDomain,
)

BINARY = "/opt/gem5/util-tlm/worker"  # liegt im Build-Stage UND im Laufzeit-Image an diesem Pfad

system = System()
system.clk_domain = SrcClockDomain(clock="1GHz", voltage_domain=VoltageDomain())
system.mem_mode = "timing"
system.mem_ranges = [AddrRange("512MiB")]

system.cpu = TimingSimpleCPU()
system.membus = SystemXBar()
system.cpu.icache_port = system.membus.cpu_side_ports
system.cpu.dcache_port = system.membus.cpu_side_ports
system.cpu.createInterruptController()
system.system_port = system.membus.cpu_side_ports

# Pool-Spender (Befund 12./13. Anlauf): gem5 baut die physischen
# Seiten-Pools aus den AbstractMemory-Kindern des Systems; ohne eines
# segfault't Process::initState -> MemPool::allocate beim ELF-Laden.
# in_addr_map muss dabei TRUE sein (False-Memories werden auch aus den
# Pools gefiltert - 13. Anlauf crashte identisch). Das Memory bleibt
# trotzdem UNVERBUNDEN: die XBar routet nur zu angeschlossenen Respondern,
# aller Verkehr (inkl. ELF-Laden ueber den system_port) laeuft durch den
# TLM-Transaktor; dieses Objekt spendet nur die Seiten-Buchfuehrung.
from m5.objects import SimpleMemory  # noqa: E402 (bewusst nah am Grund)

system.pool_mem = SimpleMemory(range=system.mem_ranges[0], in_addr_map=True)

# Speicher liegt JENSEITS der TLM-Bruecke: SystemC-Seite bedient den Port.
system.tlm = ExternalSlave()
system.tlm.addr_ranges = system.mem_ranges
system.tlm.port_type = "tlm_slave"
system.tlm.port_data = "transactor"
system.tlm.port = system.membus.mem_side_ports

system.workload = SEWorkload.init_compatible(BINARY)
process = Process()
process.cmd = [BINARY, "1000", "64"]  # Platzhalter; Treiber setzt units/stride je Batch
system.cpu.workload = process
system.cpu.createThreads()

root = Root(full_system=False, system=system)
m5.instantiate()
print("MLPS: config.ini geschrieben (m5out/), keine Simulation in diesem Lauf.")

package de.fzi.mlps.wrapper.dramsysrs;

/**
 * Timing model based on DRAMSys (R6, D65): for each job a demand-scaled DRAM
 * access batch is simulated cycle-accurately in the SystemC TLM harness
 * (container); the simulated time (authoritative fidelity measure) yields the
 * service time via a fixed calibration factor. Because DRAMSys models the
 * actual memory behavior (row hits/misses per access pattern) and not a flat
 * analytic rate, the service time DELIBERATELY deviates from demand/rate —
 * exactly the accuracy vs. run time difference (AP6). Same pattern as
 * RenodeTimingModel (there: instructions/ips).
 *
 * Mapping: rawDemand (PCM demand) -&gt; accesses (n = ceil(rawDemand *
 * accessesPerDemand)), stride per job class (access pattern = fidelity lever:
 * sequential vs. row change), the harness returns "TIME &lt;ps&gt;",
 * service time = ps * 1e-12 * timeScale.
 *
 * Determinism: the harness keeps a persistent address pointer and pure
 * virtual time — the same command sequence yields the same times; the same
 * run is thus reproducible (container bit-identical, R5 gate pattern).
 */
public final class DramsysTimingModel implements TimingModel {

	/** E39: bytes per additional access/unit of the memory demand (DRAM burst, cache line). */
	static final double BURST_BYTES = 64.0;

	/**
	 * E26: fixed observables (NaN in analytic mode). In addition come all
	 * values the harness reports: {@code stat.<module>.<name>} (DRAMSys
	 * statistics) and, with power analysis, {@code energy.*}/{@code power.*}.
	 */
	static final java.util.List<Obs.Spec> SPECS = java.util.List.of(
			new Obs.Spec("accessesLast", "1", "last", "DRAM accesses of the last job"),
			new Obs.Spec("memBytesLast", "B", "last", "memory demand of the last job (E39; NaN without one)"),
			new Obs.Spec("strideLast", "B", "last", "address stride of the last job (job class)"),
			new Obs.Spec("batch.transactions", "1", "last", "transactions of the last batch"),
			new Obs.Spec("batch.seconds", "s", "last", "simulated DRAM time of the last batch"),
			new Obs.Spec("batch.bandwidth", "B/s", "last", "bandwidth of the last batch"),
			new Obs.Spec("batch.latencyMean", "ns", "last", "mean latency per transaction (BEGIN_REQ to BEGIN_RESP)"),
			new Obs.Spec("batch.latencyMin", "ns", "last", "smallest latency in the last batch"),
			new Obs.Spec("batch.latencyMax", "ns", "last", "largest latency in the last batch"),
			new Obs.Spec("batch.latencyP95", "ns", "last", "95 % quantile of the latency in the last batch"),
			new Obs.Spec("batch.readLatencyMean", "ns", "last", "mean read latency in the last batch"),
			new Obs.Spec("batch.writeLatencyMean", "ns", "last", "mean write latency in the last batch"),
			new Obs.Spec("batch.act", "1", "last", "ACT commands in the last batch"),
			new Obs.Spec("batch.pre", "1", "last", "PRE commands in the last batch"),
			new Obs.Spec("batch.rd", "1", "last", "RD/RDA commands in the last batch"),
			new Obs.Spec("batch.wr", "1", "last", "WR/WRA commands in the last batch"),
			new Obs.Spec("batch.ref", "1", "last", "refresh commands in the last batch"),
			new Obs.Spec("batch.rowHitRate", "1", "last", "row hits in the last batch (1 - ACT/(RD+WR))"),
			new Obs.Spec("batch.rowMisses", "1", "last", "row activations in the last batch"),
			new Obs.Spec("total.batches", "1", "counter", "batches since the start of the harness"),
			new Obs.Spec("total.transactions", "1", "counter", "transactions since the start"),
			new Obs.Spec("total.batchSeconds", "s", "counter", "simulated DRAM time of all batches"),
			new Obs.Spec("total.simSeconds", "s", "counter", "SystemC time since the start"),
			new Obs.Spec("total.latencyMean", "ns", "gauge", "mean latency since the start"),
			new Obs.Spec("total.latencyMax", "ns", "gauge", "largest latency since the start"),
			new Obs.Spec("total.act", "1", "counter", "ACT commands since the start"),
			new Obs.Spec("total.pre", "1", "counter", "PRE commands since the start"),
			new Obs.Spec("total.rd", "1", "counter", "RD/RDA commands since the start"),
			new Obs.Spec("total.wr", "1", "counter", "WR/WRA commands since the start"),
			new Obs.Spec("total.ref", "1", "counter", "refresh commands since the start"),
			new Obs.Spec("total.rowHitRate", "1", "gauge", "row hits since the start"),
			new Obs.Spec("total.rowMisses", "1", "counter", "row activations since the start"),
			new Obs.Spec("energy.total", "J", "counter", "DRAM energy since the start (DRAMPower; only with MLPS_DRAMSYS_POWER=1)"),
			new Obs.Spec("energy.core", "J", "counter", "core energy since the start (DRAMPower)"),
			new Obs.Spec("energy.interface", "J", "counter", "interface energy since the start (DRAMPower)"),
			new Obs.Spec("energy.batch", "J", "last", "energy of the last batch (DRAMPower)"),
			new Obs.Spec("power.mean", "W", "gauge", "mean power since the start (DRAMPower)"),
			new Obs.Spec("power.batch", "W", "last", "mean power in the last batch (DRAMPower)"));

	// E26: observation
	private double accessesLast = Double.NaN;
	/** E39: memory demand of the last job in bytes. */
	private double memBytesLast = Double.NaN;
	private double strideLast = Double.NaN;
	private java.util.Map<String, Double> harnessStats = new java.util.LinkedHashMap<>();

	private final DramsysHarness harness;
	private final double accessesPerDemand;
	private final long defaultStride;
	private final double timeScale;
	/** Demand classes: sorted by maxDemand; empty = always defaultStride. */
	private final java.util.List<JobClass> jobClasses;

	/** Demand range [min,max) -&gt; stride (access pattern of the job class). */
	private static final class JobClass {
		final double min;
		final double max;
		final long stride;

		JobClass(final double min, final double max, final long stride) {
			this.min = min;
			this.max = max;
			this.stride = stride;
		}
	}

	public DramsysTimingModel(final DramsysHarness harness, final double accessesPerDemand,
			final long defaultStride, final double timeScale) {
		this.harness = harness;
		this.accessesPerDemand = accessesPerDemand;
		this.defaultStride = defaultStride;
		this.timeScale = timeScale;
		this.jobClasses = parseJobClasses();
	}

	/**
	 * Reads the demand class mapping from the system properties
	 * {@code mlps.dramsys.jobclass.<stride>=<min>:<max>} OR the env
	 * {@code MLPS_DRAMSYS_JOBCLASS_<stride>=<min>:<max>} (C1 pattern of the
	 * renoders job classes; the child process inherits the Eclipse process
	 * environment, so it can be controlled per run without rebuilding the FMU).
	 * Without settings the list stays empty -&gt; all jobs use the defaultStride.
	 */
	private static java.util.List<JobClass> parseJobClasses() {
		final java.util.List<JobClass> classes = new java.util.ArrayList<>();
		final String prefix = "mlps.dramsys.jobclass.";
		for (final String key : System.getProperties().stringPropertyNames()) {
			if (key.startsWith(prefix)) {
				addJobClass(classes, key.substring(prefix.length()), System.getProperty(key), key);
			}
		}
		final String envPrefix = "MLPS_DRAMSYS_JOBCLASS_";
		for (final java.util.Map.Entry<String, String> e : System.getenv().entrySet()) {
			if (e.getKey().startsWith(envPrefix)) {
				addJobClass(classes, e.getKey().substring(envPrefix.length()), e.getValue(), e.getKey());
			}
		}
		classes.sort(java.util.Comparator.comparingDouble(c -> c.max));
		return classes;
	}

	private static void addJobClass(final java.util.List<JobClass> classes, final String strideText,
			final String rangeText, final String source) {
		try {
			final long stride = Long.parseLong(strideText.trim());
			final String[] range = rangeText.split(":");
			classes.add(new JobClass(Double.parseDouble(range[0].trim()),
					Double.parseDouble(range[1].trim()), stride));
		} catch (final RuntimeException e) {
			throw new IllegalStateException("Invalid jobclass setting '" + source + "'", e);
		}
	}

	/** Stride for a demand; outside all classes the last class or the default applies. */
	private long strideFor(final double rawDemand) {
		for (final JobClass c : this.jobClasses) {
			if (rawDemand >= c.min && rawDemand < c.max) {
				return c.stride;
			}
		}
		return this.jobClasses.isEmpty() ? this.defaultStride
				: this.jobClasses.get(this.jobClasses.size() - 1).stride;
	}

	@Override
	public double serviceSeconds(final double rawDemand) {
		return serviceSeconds(rawDemand, Double.NaN);
	}

	/**
	 * E39: the memory demand of the job adds one DRAM access per burst of 64 bytes to the
	 * accesses derived from the raw demand - memory traffic in the same model scale
	 * (timeScale) as the demand-derived traffic.
	 */
	@Override
	public double serviceSeconds(final double rawDemand, final double memBytes) {
		final long extra = memBytes > 0 ? (long) Math.ceil(memBytes / BURST_BYTES) : 0L;
		final long accesses = Math.max(1L, (long) Math.ceil(rawDemand * this.accessesPerDemand)) + extra;
		final long stride = strideFor(rawDemand);
		this.memBytesLast = memBytes;
		try {
			final long ps = this.harness.simulate(accesses, stride);
			// E26: observation after the batch (own line, does not change the times)
			this.accessesLast = accesses;
			this.strideLast = stride;
			this.harnessStats = harnessStats();
			return ps * 1e-12 * this.timeScale;
		} catch (final Exception e) {
			throw new IllegalStateException("DRAMSys batch failed (n=" + accesses
					+ ", stride=" + stride + ")", e);
		}
	}

	/** E26: STATS failed - no more harness observables, the run continues. */
	private boolean statsFailed;

	/** Observables of the harness; an error while fetching does not influence the simulation. */
	private java.util.Map<String, Double> harnessStats() {
		if (this.statsFailed) {
			return java.util.Map.of();
		}
		try {
			return this.harness.stats();
		} catch (final Exception e) {
			this.statsFailed = true;
			System.err.println("[DramsysRs] MLPS observables: DRAMSys STATS failed, no more harness observables: "
					+ e.getMessage());
			return java.util.Map.of();
		}
	}

	@Override
	public void observables(final java.util.Map<String, Double> out) {
		out.put("accessesLast", this.accessesLast);
		out.put("memBytesLast", this.memBytesLast);
		out.put("strideLast", this.strideLast);
		out.putAll(this.harnessStats);
	}

	@Override
	public String describe() {
		return "dramsys(accessesPerDemand=" + this.accessesPerDemand + ", stride=" + this.defaultStride
				+ ", timeScale=" + this.timeScale + ", jobClasses=" + this.jobClasses.size() + ")";
	}

	@Override
	public String diagnostics() {
		return "DRAMSys timing model (apd=" + this.accessesPerDemand + ", stride=" + this.defaultStride
				+ ", timeScale=" + this.timeScale + ")\nlast harness I/O:\n" + this.harness.recentIo();
	}

	@Override
	public void close() {
		this.harness.close();
	}
}

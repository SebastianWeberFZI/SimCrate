package de.fzi.mlps.wrapper.gem5rs;

/**
 * Timing model based on gem5 (R7, D68): for each job a demand-scaled worker
 * kernel (units, stride) runs in gem5 SE mode inside the stock util/tlm
 * SystemC top - the memory traffic goes through the TLM transactor (full R6
 * path); the simulated time (gem5 ticks = ps, authoritative fidelity measure)
 * yields the service time via a fixed calibration factor. Because gem5 models
 * pipeline, cache and memory behavior near cycle-accurately and not as a flat
 * analytic rate, the service time DELIBERATELY deviates from demand/rate —
 * exactly the accuracy vs. run time difference (AP6). Same pattern as
 * RenodeTimingModel (there: instructions/ips) and the gem5 analog of
 * DramsysTimingModel.
 *
 * Mapping: rawDemand (PCM demand) -&gt; work units (n = ceil(rawDemand *
 * unitsPerDemand)), stride per job class (access pattern = fidelity lever:
 * cache-friendly vs. cache-hostile), the driver returns "TIME &lt;ps&gt;",
 * service time = ps * 1e-12 * timeScale.
 *
 * Determinism: identical worker binary + identical config yield identical
 * ticks (SE mode, data-independent kernel); each batch runs on a fresh gem5
 * process — batches are thus also reproducible independently of each other
 * (R5 gate pattern).
 */
public final class Gem5TimingModel implements TimingModel {

	/** E39: bytes per additional access/unit of the memory demand (DRAM burst, cache line). */
	static final double BURST_BYTES = 64.0;

	/**
	 * E26: fixed observables (NaN in analytic mode). In addition comes every
	 * scalar value of the gem5 statistics as {@code stat.<name>} (e.g.
	 * {@code stat.system.cpu.numCycles}); which ones exist depends on the gem5
	 * configuration.
	 */
	static final java.util.List<Obs.Spec> SPECS = java.util.List.of(
			new Obs.Spec("unitsLast", "1", "last", "work units of the last job"),
			new Obs.Spec("memBytesLast", "B", "last", "memory demand of the last job (E39; NaN without one)"),
			new Obs.Spec("strideLast", "B", "last", "address stride of the last job (job class)"),
			new Obs.Spec("batch.ticks", "ps", "last", "simulated gem5 time of the last batch"),
			new Obs.Spec("batch.insts", "1", "last", "instructions of the last batch (simInsts)"),
			new Obs.Spec("batch.ops", "1", "last", "micro-operations of the last batch (simOps)"),
			new Obs.Spec("batch.cycles", "1", "last", "CPU cycles of the last batch"),
			new Obs.Spec("batch.ipc", "1", "last", "instructions per cycle in the last batch"),
			new Obs.Spec("batch.cpi", "1", "last", "cycles per instruction in the last batch"),
			new Obs.Spec("batch.statCount", "1", "last", "number of gem5 statistics values read"),
			new Obs.Spec("total.batches", "1", "counter", "batches since the start of the driver"),
			new Obs.Spec("total.ticks", "ps", "counter", "simulated gem5 time of all batches"),
			new Obs.Spec("total.insts", "1", "counter", "instructions of all batches"),
			new Obs.Spec("total.ops", "1", "counter", "micro-operations of all batches"),
			new Obs.Spec("total.cycles", "1", "counter", "CPU cycles of all batches"),
			new Obs.Spec("total.ipc", "1", "gauge", "instructions per cycle since the start"),
			new Obs.Spec("total.seconds", "s", "counter", "simulated gem5 time of all batches"),
			// E55 (LR4): cache behaviour, NaN without the template with caches
			new Obs.Spec("worksetLast", "B", "last", "working set of the last job (E55; NaN without one)"),
			new Obs.Spec("batch.l1dMissRate", "1", "last", "L1 data cache misses per access in the last batch"),
			new Obs.Spec("batch.l2Misses", "1", "last", "L2 misses in the last batch"),
			new Obs.Spec("batch.l2MissRate", "1", "last", "L2 misses per L2 access in the last batch"),
			new Obs.Spec("batch.l2Mpki", "1", "last", "L2 misses per 1000 instructions in the last batch"),
			new Obs.Spec("total.l2Misses", "1", "counter", "L2 misses of all batches"),
			new Obs.Spec("total.l2Accesses", "1", "counter", "L2 accesses of all batches"),
			new Obs.Spec("total.l2MissRate", "1", "gauge", "L2 misses per L2 access since the start"),
			new Obs.Spec("total.l2Mpki", "1", "gauge", "L2 misses per 1000 instructions since the start"));

	// E26: observation
	private double unitsLast = Double.NaN;
	/** E39: memory demand of the last job in bytes. */
	private double memBytesLast = Double.NaN;
	private double strideLast = Double.NaN;
	/** E55: working set of the last job in bytes (NaN without one). */
	private double worksetLast = Double.NaN;
	private java.util.Map<String, Double> harnessStats = new java.util.LinkedHashMap<>();

	private final Gem5Harness harness;
	private final double unitsPerDemand;
	private final long defaultStride;
	private final double timeScale;
	/** Demand classes: sorted by maxDemand; empty = always defaultStride. */
	private final java.util.List<JobClass> jobClasses;
	/**
	 * E55 (LR4): working set of a job - {@code memory} = the job's memory demand (E39; it then adds
	 * no units), a number = that many bytes for every job, empty = none (worker of before, no third
	 * number).
	 */
	private final String worksetMode;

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

	public Gem5TimingModel(final Gem5Harness harness, final double unitsPerDemand,
			final long defaultStride, final double timeScale) {
		this.harness = harness;
		this.unitsPerDemand = unitsPerDemand;
		this.defaultStride = defaultStride;
		this.timeScale = timeScale;
		this.jobClasses = parseJobClasses();
		this.worksetMode = worksetMode(System.getenv("MLPS_GEM5_WORKSET"));
	}

	/** E55: the run option MLPS_GEM5_WORKSET checked once: memory, a byte count &gt; 0, or empty. */
	static String worksetMode(final String option) {
		if (option == null || option.isBlank()) {
			return "";
		}
		final String v = option.trim();
		if (v.equals("memory")) {
			return v;
		}
		try {
			if (Long.parseLong(v) > 0) {
				return v;
			}
		} catch (final NumberFormatException e) {
			// below
		}
		throw new IllegalStateException("MLPS_GEM5_WORKSET: expected 'memory' or a number of bytes > 0, got '"
				+ option + "'");
	}

	/** E55: working set of a job in bytes, 0 = none. */
	long worksetFor(final double memBytes) {
		if (this.worksetMode.isEmpty()) {
			return 0L;
		}
		if (this.worksetMode.equals("memory")) {
			return memBytes > 0 ? (long) Math.ceil(memBytes) : 0L;
		}
		return Long.parseLong(this.worksetMode);
	}

	/**
	 * Reads the demand class mapping from the system properties
	 * {@code mlps.gem5.jobclass.<stride>=<min>:<max>} OR the env
	 * {@code MLPS_GEM5_JOBCLASS_<stride>=<min>:<max>} (C1 pattern of the
	 * renoders job classes; the child process inherits the Eclipse process
	 * environment, so it can be controlled per run without rebuilding the FMU).
	 * Without settings the list stays empty -&gt; all jobs use the defaultStride.
	 */
	private static java.util.List<JobClass> parseJobClasses() {
		final java.util.List<JobClass> classes = new java.util.ArrayList<>();
		final String prefix = "mlps.gem5.jobclass.";
		for (final String key : System.getProperties().stringPropertyNames()) {
			if (key.startsWith(prefix)) {
				addJobClass(classes, key.substring(prefix.length()), System.getProperty(key), key);
			}
		}
		final String envPrefix = "MLPS_GEM5_JOBCLASS_";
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
	 * E39: the memory demand of the job adds one work unit (one read-modify-write) per
	 * cache line of 64 bytes to the units derived from the raw demand. E55: with
	 * {@code MLPS_GEM5_WORKSET=memory} it is the working set of the units instead.
	 */
	@Override
	public double serviceSeconds(final double rawDemand, final double memBytes) {
		// E55: with MLPS_GEM5_WORKSET=memory the memory demand is the job's working set - where its
		// accesses go, not more of them (no extra units); otherwise E39 as before
		final long extra = memBytes > 0 && !this.worksetMode.equals("memory")
				? (long) Math.ceil(memBytes / BURST_BYTES) : 0L;
		final long units = Math.max(1L, (long) Math.ceil(rawDemand * this.unitsPerDemand)) + extra;
		final long stride = strideFor(rawDemand);
		final long workset = worksetFor(memBytes);
		this.memBytesLast = memBytes;
		try {
			final long ps = this.harness.simulate(units, stride, workset);
			// E26: observation after the batch (own line, does not change the times)
			this.unitsLast = units;
			this.strideLast = stride;
			this.worksetLast = workset > 0 ? workset : Double.NaN;
			this.harnessStats = harnessStats();
			return ps * 1e-12 * this.timeScale;
		} catch (final Exception e) {
			throw new IllegalStateException("gem5 batch failed (n=" + units
					+ ", stride=" + stride + ")", e);
		}
	}

	/**
	 * Connect a QPoints checkpoint (D69): passes the checkpoint directory
	 * (container view, via the {@code MLPS_GEM5_CKPT_HOST} mount of the
	 * launcher) on to the driver. It validates the artifacts (m5.cpt, pmem) and
	 * runs the FS restore boot probe - errors are hard errors (no silent
	 * continuation with an unsuitable state).
	 */
	public void restoreCheckpoint(final String checkpointDir) {
		try {
			this.harness.restore(checkpointDir);
		} catch (final Exception e) {
			throw new IllegalStateException("QPoints checkpoint restore failed: " + checkpointDir, e);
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
			System.err.println("[Gem5Rs] MLPS observables: gem5 STATS failed, no more harness observables: "
					+ e.getMessage());
			return java.util.Map.of();
		}
	}

	@Override
	public void observables(final java.util.Map<String, Double> out) {
		out.put("unitsLast", this.unitsLast);
		out.put("memBytesLast", this.memBytesLast);
		out.put("strideLast", this.strideLast);
		out.put("worksetLast", this.worksetLast);
		out.putAll(this.harnessStats);
	}

	@Override
	public String describe() {
		return "gem5(unitsPerDemand=" + this.unitsPerDemand + ", stride=" + this.defaultStride
				+ ", timeScale=" + this.timeScale + ", jobClasses=" + this.jobClasses.size()
				+ (this.worksetMode.isEmpty() ? "" : ", workset=" + this.worksetMode) + ")";
	}

	@Override
	public String diagnostics() {
		return "gem5 timing model (apd=" + this.unitsPerDemand + ", stride=" + this.defaultStride
				+ ", timeScale=" + this.timeScale + ")\nlast harness I/O:\n" + this.harness.recentIo();
	}

	@Override
	public void close() {
		this.harness.close();
	}
}

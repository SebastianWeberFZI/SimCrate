package de.fzi.mlps.wrapper.renoders;

/**
 * Timing model based on Renode (D40): for each job a demand-scaled compute
 * kernel is executed instruction-accurately in Renode; the measured
 * instruction count (authoritative fidelity measure) yields the service time
 * via a fixed instruction rate. Because Renode models the actual instruction
 * mix of the kernel and not a flat analytic rate, the service time
 * DELIBERATELY deviates from demand/rate — exactly the accuracy vs. run time
 * difference (AP6).
 *
 * Mapping: rawDemand (PCM demand) -> work units (units =
 * rawDemand * unitsPerDemand), the guest computes that many units, Renode
 * measures the instructions, service time = instr / instructionsPerSecond.
 *
 * Determinism: the same demand yields the same instruction count (Renode is
 * deterministic, the kernel data-independent) — so the Renode path is
 * reproducible too, just with different values than the queueing RS.
 */
public final class RenodeTimingModel implements TimingModel {

	/** E26: observables of the Renode timing model (NaN in analytic mode). */
	static final java.util.List<Obs.Spec> SPECS = java.util.List.of(
			new Obs.Spec("instructionsLast", "1", "last", "executed instructions of the most recently measured job"),
			new Obs.Spec("instructionsTotal", "1", "counter", "executed instructions of all measured jobs"),
			new Obs.Spec("unitsLast", "1", "last", "work units of the most recently measured job"),
			new Obs.Spec("unitsTotal", "1", "counter", "work units of all measured jobs"),
			new Obs.Spec("instructionsPerUnit", "1", "last", "instructions per work unit (last job, instruction mix)"),
			new Obs.Spec("kernelLast", "1", "last", "kernel id of the last job (job class, -1 = none)"),
			new Obs.Spec("virtualSecondsLast", "s", "last", "virtual Renode time of the last job"),
			new Obs.Spec("virtualSecondsTotal", "s", "counter", "virtual Renode time of all jobs"),
			new Obs.Spec("mipsVirtualLast", "1/s", "last", "million instructions per virtual second (last job)"),
			new Obs.Spec("runForLast", "1", "last", "RunFor commands of the last job"),
			new Obs.Spec("runForTotal", "1", "counter", "RunFor commands of all jobs"),
			new Obs.Spec("overshootUnitsLast", "1", "last", "units beyond the target (last job)"),
			new Obs.Spec("unitsPerVirtualSecond", "1/s", "gauge", "learned guest rate (units per virtual second)"),
			new Obs.Spec("measuredJobs", "1", "counter", "jobs measured in Renode"),
			new Obs.Spec("restarts", "1", "counter", "self-healing restarts of Renode (D58)"),
			new Obs.Spec("recycles", "1", "counter", "scheduled Renode recyclings (D59)"),
			new Obs.Spec("markerGlitches", "1", "counter",
					"reads of the progress word repeated because they hit the guest's random state (E48)"));

	// E26: observation
	private double instructionsLast = Double.NaN;
	private double instructionsTotal;
	private double unitsLast = Double.NaN;
	private double unitsTotal;
	private double kernelLast = Double.NaN;
	private double virtualSecondsLast = Double.NaN;
	private double virtualSecondsTotal;
	private double runForLast = Double.NaN;
	private double runForTotal;
	private double overshootLast = Double.NaN;
	private double measuredJobs;
	private double recycles;

	/**
	 * Guest progress word (progress page). Default = SRAM base of many
	 * Cortex-M boards; adjustable via {@code -Dmlps.renode.marker} at the
	 * first Renode run without rebuilding Java.
	 */
	private final long markerAddress = Long.decode(System.getProperty("mlps.renode.marker", "0x20000000"));
	/**
	 * Mailbox word (C1/D50): the wrapper writes the kernel id here per job,
	 * the multi-kernel guest dispatches on it. Default = marker + 4
	 * (0x20000004), adjustable via {@code -Dmlps.renode.mailbox}.
	 */
	private final long mailboxAddress =
			Long.decode(System.getProperty("mlps.renode.mailbox",
					"0x" + Long.toHexString(this.markerAddress + 4)));

	private final RenodeMonitor monitor;
	private final String platform;
	private final String elf;
	private final double unitsPerDemand;
	private final double instructionsPerSecond;
	private final double maxSeconds;
	private final double blockSeconds;
	/** Demand classes (C1): sorted by maxDemand; empty = no mailbox write (D40 compatible). */
	private final java.util.List<JobClass> jobClasses;

	/** Demand range [min,max) -> kernel id (index in the multi-kernel guest). */
	private static final class JobClass {
		final double min;
		final double max;
		final long kernelId;

		JobClass(final double min, final double max, final long kernelId) {
			this.min = min;
			this.max = max;
			this.kernelId = kernelId;
		}
	}

	public RenodeTimingModel(final RenodeMonitor monitor, final String platform, final String elf,
			final double unitsPerDemand, final double instructionsPerSecond) {
		this.monitor = monitor;
		this.platform = platform;
		this.elf = elf;
		this.unitsPerDemand = unitsPerDemand;
		this.instructionsPerSecond = instructionsPerSecond;
		this.maxSeconds = 30.0;
		this.blockSeconds = 0.01;
		this.jobClasses = parseJobClasses();
		this.monitor.setUpMachine(platform, elf, this.markerAddress);
	}

	/**
	 * Reads the demand class mapping from the system properties
	 * {@code mlps.renode.jobclass.<kernelId>=<min>:<max>} (C1 design). Without
	 * such properties the list stays empty -> no mailbox write, the guest runs
	 * on kernel 0 (frame) = exactly the D40 behavior (backward compatible).
	 */
	private static java.util.List<JobClass> parseJobClasses() {
		final java.util.List<JobClass> classes = new java.util.ArrayList<>();
		// system property mlps.renode.jobclass.<id>=<min>:<max> ...
		final String prefix = "mlps.renode.jobclass.";
		for (final String key : System.getProperties().stringPropertyNames()) {
			if (key.startsWith(prefix)) {
				addJobClass(classes, key.substring(prefix.length()), System.getProperty(key), key);
			}
		}
		// ... OR the env MLPS_RENODE_JOBCLASS_<id>=<min>:<max> (the Renode
		// child process inherits the Eclipse process environment -> controllable
		// per run like MLPS_COARSE_AGGREGATE, without rebuilding the FMU).
		final String envPrefix = "MLPS_RENODE_JOBCLASS_";
		for (final java.util.Map.Entry<String, String> e : System.getenv().entrySet()) {
			if (e.getKey().startsWith(envPrefix)) {
				addJobClass(classes, e.getKey().substring(envPrefix.length()), e.getValue(), e.getKey());
			}
		}
		classes.sort(java.util.Comparator.comparingDouble(c -> c.max));
		return classes;
	}

	private static void addJobClass(final java.util.List<JobClass> classes, final String idText,
			final String rangeText, final String source) {
		try {
			final long id = Long.parseLong(idText.trim());
			final String[] range = rangeText.split(":");
			classes.add(new JobClass(Double.parseDouble(range[0].trim()),
					Double.parseDouble(range[1].trim()), id));
		} catch (final RuntimeException e) {
			throw new IllegalStateException("Invalid jobclass setting '" + source + "'", e);
		}
	}

	/** Kernel id for a demand; -1 = no class assigned (no write). */
	private long kernelFor(final double rawDemand) {
		for (final JobClass c : this.jobClasses) {
			if (rawDemand >= c.min && rawDemand < c.max) {
				return c.kernelId;
			}
		}
		return this.jobClasses.isEmpty() ? -1 : this.jobClasses.get(this.jobClasses.size() - 1).kernelId;
	}

	/**
	 * Self-healing restarts used so far (D58); limit via
	 * -Dmlps.renode.maxRestarts. Default 50 (D59, before 10): the run of 22.07.
	 * showed ~1 hang per ~150 jobs (presumably an internal Renode leak up to
	 * "Out of memory") — 10 was not even enough for ONE renode-only run.
	 * A healing costs only ~30 s detection + ~5 s restart; a hard, small limit
	 * breaks runs needlessly.
	 */
	private int restartsUsed = 0;
	private final int maxRestarts = Integer.getInteger("mlps.renode.maxRestarts", 50);

	/**
	 * Proactive recycling (D59): instances hang AFTER a while (22.07.:
	 * "Out of memory." right before the hang -> internal leak). Instead of
	 * suffering the hang (30 s timeout + job repetition), the instance is
	 * replaced as scheduled every N jobs at a JOB BOUNDARY (~5 s, neutral for
	 * the measurement, because each job is a marker delta on a freshly
	 * calibrated instance). 0 = off. Default 100 (well below the observed hang
	 * distance).
	 */
	private final int recycleJobs = Integer.getInteger("mlps.renode.recycleJobs", 100);
	private int jobsSinceStart = 0;

	@Override
	public double serviceSeconds(final double rawDemand) {
		if (this.recycleJobs > 0 && this.jobsSinceStart >= this.recycleJobs) {
			System.err.println("[RenodeRs] Scheduled Renode recycling after "
					+ this.jobsSinceStart + " jobs (leak prevention, D59).");
			try {
				this.monitor.restart();
				this.monitor.setUpMachine(this.platform, this.elf, this.markerAddress);
				this.jobsSinceStart = 0;
				this.recycles += 1.0;   // E26
			} catch (final Exception e) {
				// recycling is prevention — if it fails, the normal hang
				// self-healing below takes over.
				System.err.println("[RenodeRs] Recycling failed (" + e.getMessage()
						+ ") - continuing with the self-healing path.");
			}
		}
		// Self-healing (D58): Renode rarely but permanently hangs in the middle
		// of `emulation RunFor` (case study finding 15.07., 3x fmi3Status=3).
		// Since each job is measured as a DELTA from the current marker, the
		// repetition after a restart is clean: fresh instance, platform/ELF/
		// calibration anew, the job runs completely again — only the partial
		// progress of the hanging job is lost (invisible in the measurement,
		// because the instruction delta is only measured in the repeated run).
		// The PS engine (RenodeRsMain) is on the Java side and unaffected by
		// the restart.
		while (true) {
			try {
				final double seconds = serviceOnce(rawDemand);
				this.jobsSinceStart++;
				return seconds;
			} catch (final RenodeMonitor.Hung hung) {
				this.restartsUsed++;
				final String msg = "[RenodeRs] Renode hang detected (" + hung.getMessage()
						+ ") - restart " + this.restartsUsed + "/" + this.maxRestarts
						+ ", job (demand " + rawDemand + ") is repeated.";
				System.err.println(msg);
				if (this.restartsUsed > this.maxRestarts) {
					// D59: remove the hanging instance ANYWAY — otherwise it would
					// outlive the run, hold the monitor port and memory and drag
					// SUBSEQUENT runs down with it (AddressAlreadyInUse, 22.07.).
					this.monitor.close();
					throw new IllegalStateException(
							"Renode restart limit exhausted (" + this.maxRestarts + ")", hung);
				}
				try {
					this.monitor.restart();
					this.monitor.setUpMachine(this.platform, this.elf, this.markerAddress);
					this.jobsSinceStart = 0;
				} catch (final RenodeMonitor.Hung again) {
					// the restart hangs too: the next loop round keeps counting up.
					System.err.println("[RenodeRs] Restart itself hangs: " + again.getMessage());
				} catch (final Exception e) {
					this.monitor.close();
					throw new IllegalStateException("Renode restart failed", e);
				}
			}
		}
	}

	private double serviceOnce(final double rawDemand) {
		// C1 (D50): choose the type-specific kernel BEFORE the guest computes the
		// units of this job. The guest reads the mailbox per work unit.
		final long kernel = kernelFor(rawDemand);
		if (kernel >= 0) {
			this.monitor.writeWord(this.mailboxAddress, kernel);
		}
		// continuous guest (D40): delta from the current progress,
		// NO reset (reset pauses the CPU -> RunFor would run empty).
		final long targetUnits = (long) Math.ceil(rawDemand * this.unitsPerDemand);
		// E48: the guest has not run since the last read, so the progress word must still have
		// the value read last; anything else is the random state of the guest at that address.
		final long startMarker = this.monitor.readMarker(this.markerAddress, this.monitor.knownMarker(),
				RenodeMonitor.GLITCH_RETRIES + 1L);
		final long instructions = this.monitor.runUntilMarker(this.markerAddress, startMarker + targetUnits,
				this.maxSeconds, this.blockSeconds);
		// E46: a job that has not reached its target after maxSeconds of virtual time is no
		// measurement. Before, the instructions of the whole budget became its service time
		// (LR1 on the server: three jobs per 20000 s with about 480 s instead of about 0.2 s,
		// each slowing down every other job under processor sharing). Treated like a hang:
		// fresh instance, the job is measured again (D58); the restarts are counted.
		if (Long.compareUnsigned(this.monitor.lastMarker, startMarker + targetUnits) < 0) {
			throw new RenodeMonitor.Hung("job target not reached within " + this.maxSeconds
					+ " virtual s (marker at start " + startMarker + ", target " + (startMarker + targetUnits)
					+ ", reached " + this.monitor.lastMarker + ", " + this.monitor.lastRunFor + " RunFor)");
		}
		// E26: observation (bookkeeping only, after a successful measurement)
		this.instructionsLast = instructions;
		this.instructionsTotal += instructions;
		this.unitsLast = targetUnits;
		this.unitsTotal += targetUnits;
		this.kernelLast = kernel;
		this.virtualSecondsLast = this.monitor.lastVirtualSeconds;
		this.virtualSecondsTotal += this.monitor.lastVirtualSeconds;
		this.runForLast = this.monitor.lastRunFor;
		this.runForTotal += this.monitor.lastRunFor;
		this.overshootLast = this.monitor.lastMarker - (startMarker + targetUnits);
		this.measuredJobs += 1.0;
		return instructions / this.instructionsPerSecond;
	}

	@Override
	public void observables(final java.util.Map<String, Double> out) {
		out.put("instructionsLast", this.instructionsLast);
		out.put("instructionsTotal", this.instructionsTotal);
		out.put("unitsLast", this.unitsLast);
		out.put("unitsTotal", this.unitsTotal);
		out.put("instructionsPerUnit", this.unitsLast > 0 ? this.instructionsLast / this.unitsLast : Double.NaN);
		out.put("kernelLast", this.kernelLast);
		out.put("virtualSecondsLast", this.virtualSecondsLast);
		out.put("virtualSecondsTotal", this.virtualSecondsTotal);
		out.put("mipsVirtualLast", this.virtualSecondsLast > 0
				? this.instructionsLast / this.virtualSecondsLast / 1e6 : Double.NaN);
		out.put("runForLast", this.runForLast);
		out.put("runForTotal", this.runForTotal);
		out.put("overshootUnitsLast", this.overshootLast);
		out.put("unitsPerVirtualSecond", this.monitor.unitsPerVirtualSecond());
		out.put("measuredJobs", this.measuredJobs);
		out.put("restarts", (double) this.restartsUsed);
		out.put("recycles", this.recycles);
		out.put("markerGlitches", (double) this.monitor.markerGlitches);   // the monitor survives restarts
	}

	@Override
	public String describe() {
		return "renode(platform=" + this.platform + ", elf=" + this.elf
				+ ", unitsPerDemand=" + this.unitsPerDemand + ", ips=" + this.instructionsPerSecond + ")";
	}

	@Override
	public String diagnostics() {
		return "Renode timing model (upd=" + this.unitsPerDemand + ", ips=" + this.instructionsPerSecond
				+ ", marker=0x" + Long.toHexString(this.markerAddress) + ")\n"
				+ "last monitor I/O:\n" + this.monitor.recentIo();
	}

	@Override
	public void close() {
		this.monitor.close();
	}
}

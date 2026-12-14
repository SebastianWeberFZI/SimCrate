package de.fzi.mlps.wrapper.dramsysrs;

/**
 * Timing model of the DRAMSys timing FMU (R6, D65): maps the raw demand of a
 * job to its service time (in seconds). The processor sharing engine stays
 * unchanged; ONLY this mapping distinguishes the fidelity levels (same
 * pattern as de.fzi.mlps.wrapper.renoders.TimingModel).
 *
 * <ul>
 * <li>{@link Analytic} — demand / rate (identical to the queueing RS; serves
 * the DRAMSys-free unit smoke test and as a reference).</li>
 * <li>{@link DramsysTimingModel} — translates the demand into a DRAM access
 * batch, has the SystemC TLM harness in the container simulate it and
 * derives the service time from the simulated time (real higher memory
 * fidelity, DELIBERATELY not bit-identical).</li>
 * </ul>
 */
public interface TimingModel {

	/** Service time in seconds for the given raw demand. */
	double serviceSeconds(double rawDemand);

	/**
	 * E39: service time for a raw demand plus a memory demand in bytes (NaN = none).
	 * Default: the memory demand plays no role (analytic model).
	 */
	default double serviceSeconds(final double rawDemand, final double memBytes) {
		return serviceSeconds(rawDemand);
	}

	/** Human-readable name for the run log. */
	String describe();

	/**
	 * E26: put the observables of the timing model into {@code out} (names
	 * from the SPECS catalog of the implementation). Free of side effects;
	 * default: none (analytic model).
	 */
	default void observables(final java.util.Map<String, Double> out) {
	}

	/** Release of any resources (container process). */
	default void close() {
	}

	/**
	 * Diagnosis text for crash analysis (D48 pattern): last harness I/O or
	 * internal state. Empty by default; DramsysTimingModel returns the last
	 * protocol lines.
	 */
	default String diagnostics() {
		return "";
	}

	/**
	 * Reference model: demand / rate — reproduces the queueing RS exactly.
	 * The rate is read LIVE (as in the C FMU), so that a value set later via
	 * vr7 takes effect (the adapter sets vr7 after ExitInitializationMode).
	 */
	final class Analytic implements TimingModel {
		private final java.util.function.DoubleSupplier rate;

		public Analytic(final java.util.function.DoubleSupplier rate) {
			this.rate = rate;
		}

		@Override
		public double serviceSeconds(final double rawDemand) {
			return rawDemand / this.rate.getAsDouble();
		}

		@Override
		public String describe() {
			return "analytic(live rate)";
		}
	}
}

package de.fzi.mlps.wrapper.renoders;

/**
 * Timing model of the Renode timing FMU (D40): maps the raw demand of a job
 * to its service time (in seconds). The processor sharing engine stays
 * unchanged; ONLY this mapping distinguishes the fidelity levels.
 *
 * <ul>
 * <li>{@link Analytic} — demand / rate (identical to the queueing RS; serves
 * the Renode-free unit smoke test and as a reference).</li>
 * <li>{@link de.fzi.mlps.wrapper.renoders.RenodeTimingModel} — measures the
 * instruction-accurate execution of a demand-scaled compute kernel in
 * Renode and derives the service time from it (real higher fidelity,
 * DELIBERATELY not bit-identical).</li>
 * </ul>
 */
public interface TimingModel {

	/** Service time in seconds for the given raw demand. */
	double serviceSeconds(double rawDemand);

	/** Human-readable name for the run log. */
	String describe();

	/**
	 * E26: put the observables of the timing model into {@code out} (names
	 * from the SPECS catalog of the implementation). Free of side effects;
	 * default: none (analytic model).
	 */
	default void observables(final java.util.Map<String, Double> out) {
	}

	/** Release of any resources (Renode process). */
	default void close() {
	}

	/**
	 * Diagnosis text for crash analysis (D48): last monitor I/O or internal
	 * state. Empty by default; RenodeTimingModel returns the last Renode
	 * commands/answers.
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

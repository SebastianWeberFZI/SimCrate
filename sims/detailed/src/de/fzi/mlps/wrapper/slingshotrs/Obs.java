package de.fzi.mlps.wrapper.slingshotrs;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Observables (E26): observation of the processor sharing engine and the
 * lines {@code OBS}/{@code OBSSPEC} of the MLPS line protocol.
 *
 * The queue observables are named as in the C FMU MlpsQueueingRs (vr 11-29)
 * and computed the same way; the engine prefixes them with the level name
 * (e.g. {@code renode.busyTime}). The observation belongs to the instance: a
 * state transfer (SETSTATE) does not reset it, and jobs taken over do not
 * count as its own residence time. None of this feeds back into the
 * simulation.
 */
final class Obs {

	/** Description of an observable; kind = gauge | counter | last. */
	record Spec(String name, String unit, String kind, String description) {
	}

	/** Queue observables - same names and meaning as in the C FMU. */
	static final List<Spec> QUEUE = List.of(
			new Spec("submitted", "1", "counter", "jobs enqueued since the start of the instance"),
			new Spec("completed", "1", "counter", "jobs completed since the start of the instance"),
			new Spec("busyTime", "s", "counter", "time with at least one job"),
			new Spec("queueArea", "s", "counter", "integral of the number of jobs over time"),
			new Spec("elapsed", "s", "gauge", "time since the start of observation"),
			new Spec("utilizationMean", "1", "gauge", "utilization since the start of observation (busyTime/elapsed)"),
			new Spec("queueLengthMean", "1", "gauge", "mean number of jobs since the start of observation"),
			new Spec("throughputMean", "1/s", "gauge", "completions per second since the start of observation"),
			new Spec("remainingWork", "s", "gauge", "sum of the remaining service times"),
			new Spec("serviceTimeLast", "s", "last", "service time of the most recently enqueued job"),
			new Spec("serviceTimeMean", "s", "gauge", "mean service time of the enqueued jobs"),
			new Spec("serviceTimeMax", "s", "gauge", "largest service time"),
			new Spec("demandLast", "1", "last", "raw demand of the most recently enqueued job"),
			new Spec("demandTotal", "1", "counter", "sum of the raw demands"),
			new Spec("responseTimeLast", "s", "last", "residence time of the most recently completed job (excluding jobs taken over)"),
			new Spec("responseTimeMean", "s", "gauge", "mean residence time of the instance's own jobs"),
			new Spec("responseTimeMax", "s", "gauge", "largest residence time of the instance's own jobs"),
			new Spec("processingRate", "1/s", "gauge", "effective service rate"));

	double start;
	double submitted;
	double completed;
	double busyTime;
	double queueArea;
	double serviceLast;
	double serviceTotal;
	double serviceMax;
	double demandLast;
	double demandTotal;
	double responseLast;
	double responseTotal;
	double responseMax;
	double responseCount;

	void enqueue(final double raw, final double service) {
		this.submitted += 1.0;
		this.demandLast = raw;
		this.demandTotal += raw;
		this.serviceLast = service;
		this.serviceTotal += service;
		if (service > this.serviceMax) {
			this.serviceMax = service;
		}
	}

	/** Time dt elapsed with {@code jobs} jobs (before a completion). */
	void advance(final double dt, final int jobs) {
		this.busyTime += dt;
		this.queueArea += dt * (double) jobs;
	}

	/** Completion at clock time {@code clock}; {@code arrival} NaN = job taken over. */
	void complete(final double clock, final double arrival) {
		this.completed += 1.0;
		if (!Double.isNaN(arrival)) {
			final double r = clock - arrival;
			this.responseLast = r;
			this.responseTotal += r;
			this.responseCount += 1.0;
			if (r > this.responseMax) {
				this.responseMax = r;
			}
		}
	}

	/** After a state transfer: without own activity the observation starts now. */
	void restartIfIdle(final double clock) {
		if (this.submitted == 0.0 && this.completed == 0.0) {
			this.start = clock;
		}
	}

	private static double ratio(final double a, final double b) {
		return b > 0.0 ? a / b : Double.NaN;
	}

	/** Queue values in the order of {@link #QUEUE}. */
	void put(final Map<String, Double> out, final double clock, final double remainingWork, final double rate) {
		final double elapsed = clock - this.start;
		out.put("submitted", this.submitted);
		out.put("completed", this.completed);
		out.put("busyTime", this.busyTime);
		out.put("queueArea", this.queueArea);
		out.put("elapsed", elapsed);
		out.put("utilizationMean", ratio(this.busyTime, elapsed));
		out.put("queueLengthMean", ratio(this.queueArea, elapsed));
		out.put("throughputMean", ratio(this.completed, elapsed));
		out.put("remainingWork", remainingWork);
		out.put("serviceTimeLast", this.submitted > 0.0 ? this.serviceLast : Double.NaN);
		out.put("serviceTimeMean", ratio(this.serviceTotal, this.submitted));
		out.put("serviceTimeMax", this.submitted > 0.0 ? this.serviceMax : Double.NaN);
		out.put("demandLast", this.submitted > 0.0 ? this.demandLast : Double.NaN);
		out.put("demandTotal", this.demandTotal);
		out.put("responseTimeLast", this.responseCount > 0.0 ? this.responseLast : Double.NaN);
		out.put("responseTimeMean", ratio(this.responseTotal, this.responseCount));
		out.put("responseTimeMax", this.responseCount > 0.0 ? this.responseMax : Double.NaN);
		out.put("processingRate", rate);
	}

	// ---- line protocol ---------------------------------------------------------

	static Map<String, Double> map() {
		return new LinkedHashMap<>();
	}

	static List<Spec> concat(final List<Spec> a, final List<Spec> b) {
		final List<Spec> out = new ArrayList<>(a);
		out.addAll(b);
		return out;
	}

	/** {@code OBS {"name":value,...}}; NaN/Infinity as tokens (the sim host reads them). */
	static String obsLine(final Map<String, Double> values) {
		final StringBuilder sb = new StringBuilder("OBS {");
		boolean first = true;
		for (final Map.Entry<String, Double> e : values.entrySet()) {
			if (!first) {
				sb.append(',');
			}
			first = false;
			sb.append(str(e.getKey())).append(':').append(num(e.getValue()));
		}
		return sb.append('}').toString();
	}

	/** {@code OBSSPEC [{"name":..,"unit":..,"kind":..,"description":..},...]}. */
	static String specLine(final List<Spec> specs) {
		final StringBuilder sb = new StringBuilder("OBSSPEC [");
		for (int i = 0; i < specs.size(); i++) {
			final Spec s = specs.get(i);
			if (i > 0) {
				sb.append(',');
			}
			sb.append("{\"name\":").append(str(s.name())).append(",\"unit\":").append(str(s.unit()))
					.append(",\"kind\":").append(str(s.kind())).append(",\"description\":")
					.append(str(s.description())).append('}');
		}
		return sb.append(']').toString();
	}

	static String num(final Double v) {
		if (v == null || v.isNaN()) {
			return "NaN";
		}
		if (v.isInfinite()) {
			return v > 0 ? "Infinity" : "-Infinity";
		}
		return Double.toString(v);
	}

	static String str(final String s) {
		final StringBuilder sb = new StringBuilder("\"");
		for (final char c : s.toCharArray()) {
			switch (c) {
			case '"' -> sb.append("\\\"");
			case '\\' -> sb.append("\\\\");
			default -> {
				if (c < 0x20) {
					sb.append(String.format("\\u%04x", (int) c));
				} else {
					sb.append(c);
				}
			}
			}
		}
		return sb.append('"').toString();
	}
}

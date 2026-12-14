package de.fzi.mlps.compat.semanticspd;

import org.palladiosimulator.analyzer.slingshot.core.extension.AbstractSlingshotExtension;
import org.palladiosimulator.analyzer.slingshot.standalone.ClasspathExtensionRegistry;
import org.palladiosimulator.semanticspd.Configuration;

/**
 * Kompatibilitaets-Extension (ENTSCHEIDUNGEN.md D18): Die Guice-Bindung
 * fuer {@link Configuration} (semanticspd) wurde bisher nebenbei vom
 * SPD-Adjustment-Modul bereitgestellt. Da dieses wegen des in der
 * Nightly fehlenden QVTo-Transformations-Bundles geschlossen bleibt
 * (D17), die Monitor-Extensions von resourcesimulation und
 * systemsimulation die Configuration aber im Konstruktor injizieren,
 * stellt dieses Modul die Bindung bereit — mit demselben Verhalten wie
 * das Original (null + Warnung, wenn kein Semantic-Modell konfiguriert
 * ist).
 *
 * Guard: Ist das SPD-Adjustment-Bundle doch installiert, bindet dieses
 * Modul NICHTS, um eine Doppelbindung zu vermeiden.
 *
 * Standalone (E12): Der Seed-Fix aus D20 ({@code SeededStoExBehavior}) entfaellt
 * hier; der Slingshot-Fork setzt den Zufallsgenerator selbst
 * ({@code GeneralSimulationConfigurationBehavior}, {@code TransitionDeterminer}).
 */
public final class SemanticspdCompatModule extends AbstractSlingshotExtension {

	private static final String SPD_ADJUSTMENT_BUNDLE =
			"org.palladiosimulator.analyzer.slingshot.behavior.spd.adjustment";

	@Override
	protected void configure() {
		if (ClasspathExtensionRegistry.bundles().containsKey(SPD_ADJUSTMENT_BUNDLE)) {
			// SPD-Adjustment ist aktiv und liefert die Configuration-Bindung selbst.
			return;
		}
		provideModel(Configuration.class, NullSemanticConfigurationProvider.class);
	}

	@Override
	public String getName() {
		return SemanticspdCompatModule.class.getSimpleName();
	}
}

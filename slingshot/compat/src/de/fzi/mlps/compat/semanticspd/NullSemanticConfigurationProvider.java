package de.fzi.mlps.compat.semanticspd;

import java.util.List;

import jakarta.inject.Inject;

import org.apache.log4j.Logger;
import org.eclipse.emf.ecore.EObject;
import org.palladiosimulator.analyzer.slingshot.core.extension.ModelProvider;
import org.palladiosimulator.analyzer.slingshot.core.extension.PCMResourceSetPartitionProvider;
import org.palladiosimulator.semanticspd.Configuration;
import org.palladiosimulator.semanticspd.SemanticspdPackage;

/**
 * Funktionsgleiche Nachbildung von
 * {@code org.palladiosimulator.analyzer.slingshot.behavior.spd.adjustment.ui.SemanticModelProvider}
 * (Palladio-Analyzer-Slingshot, EPL): liefert die semanticspd-Configuration
 * aus der PCM-Partition oder null mit Warnung, wenn keine konfiguriert ist.
 */
public class NullSemanticConfigurationProvider implements ModelProvider<Configuration> {

	private static final Logger LOGGER = Logger.getLogger(NullSemanticConfigurationProvider.class);

	private final PCMResourceSetPartitionProvider resourceSet;

	@Inject
	public NullSemanticConfigurationProvider(final PCMResourceSetPartitionProvider resourceSet) {
		this.resourceSet = resourceSet;
	}

	@Override
	public Configuration get() {
		final List<EObject> configurations = this.resourceSet.get()
				.getElement(SemanticspdPackage.eINSTANCE.getConfiguration());
		if (configurations.isEmpty()) {
			LOGGER.warn("Semantic model not present (MLPS-Compat): liefere null.");
			return null;
		}
		return (Configuration) configurations.get(0);
	}
}

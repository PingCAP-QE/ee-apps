"""Collection contract identity, independent of canary provenance."""


def contract_semantics(contracts: dict) -> dict:
    """Project source→metric→entry contracts for hashing and compatibility checks."""
    return {
        source: {
            metric: {
                key: value
                for key, value in entry.items()
                if key not in {"horizon_verified_at", "evidence_reference"}
            }
            for metric, entry in metrics.items()
        }
        for source, metrics in contracts.items()
    }

"""Registry package."""

from operator_desk.registries.loader import (
    generate_offer_markdown,
    generate_rules_markdown,
    load_registries,
    sync_truth_docs,
)
from operator_desk.registries.models import (
    AgentRecord,
    ContextRecipe,
    OwnerRecord,
    PolicyTier,
    ProductRecord,
    RegistryBundle,
)

__all__ = [
    "AgentRecord",
    "ContextRecipe",
    "OwnerRecord",
    "PolicyTier",
    "ProductRecord",
    "RegistryBundle",
    "generate_offer_markdown",
    "generate_rules_markdown",
    "load_registries",
    "sync_truth_docs",
]

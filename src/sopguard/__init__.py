"""SOPGuard: a runtime supervisor for business AI agents."""

from sopguard.policy.compiler import compile_policy, load_policy
from sopguard.policy.schema import Policy
from sopguard.runtime.decision import Action, Decision, Violation
from sopguard.runtime.supervisor import Session, Supervisor

__version__ = "0.2.0"

__all__ = [
    "Action",
    "Decision",
    "Guard",
    "Policy",
    "SOPGuardClient",
    "Session",
    "Supervisor",
    "Violation",
    "__version__",
    "compile_policy",
    "load_policy",
]


def __getattr__(name: str) -> object:  # lazy: keeps `import sopguard` light and avoids import cycles
    if name == "Guard":
        from sopguard.sdk import Guard

        return Guard
    if name == "SOPGuardClient":
        from sopguard.client import SOPGuardClient

        return SOPGuardClient
    raise AttributeError(name)

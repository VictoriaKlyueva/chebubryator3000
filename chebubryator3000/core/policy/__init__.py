"""Политика: классы риска, правила разрешений, потолки, движок «правила → судья → политика → песочница» (ADR-0007, ADR-0011).

Тяжёлые части (``engine``, ``rules``, ``judge``, ``rules_check``) импортируются явно: ``from chebubryator3000.core.policy.engine import …``.
"""

from chebubryator3000.core.policy.commands import Verdict, classify, classify_pwsh, match_command
from chebubryator3000.core.policy.matcher import describe, rule_matches
from chebubryator3000.core.policy.model import (
    ALLOW,
    ASK,
    DENY,
    MODES,
    MODE_AUTO,
    MODE_DEFAULT,
    MODE_PLAN,
    PermissionRule,
    PolicyDecision,
    PolicyRequest,
)

__all__ = [
    "ALLOW",
    "ASK",
    "DENY",
    "MODES",
    "MODE_AUTO",
    "MODE_DEFAULT",
    "MODE_PLAN",
    "PermissionRule",
    "PolicyDecision",
    "PolicyRequest",
    "Verdict",
    "classify",
    "classify_pwsh",
    "describe",
    "match_command",
    "rule_matches",
]

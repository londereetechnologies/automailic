"""Authority vocabulary for scoped configuration (Domain 10, T0.3 / T-D.1).

The frozen Lane 0 contract for *who may write which scope*. Standing roles live in
``User.roles``; a gated config write carries a ``required_permission`` checked against
those roles by the existing tool-approval gate (see ``tool_framework``). This module
defines the role/permission strings and the scope→authority mapping so the gate and
``SetupService`` (T-D.1) agree.

- USER scope is the user's own — writable by that user, no admin permission needed.
- MAILBOX scope is gated on ``mailbox_admin:<id>`` (permission ``config.mailbox.<id>``).
- GLOBAL scope is gated on ``org_admin`` (permission ``config.global``).
- ``org_admin`` is a config superuser: it may write every scope.

T-D.1 also introduces the ``allow_user_tools`` tenant policy (stored in
``Tenant.settings["allow_user_tools"]``). The only supported value is the default
``"declarative_only"`` — users may register declarative (template/constant) tools via
``generate_simple_tool`` at USER scope, never arbitrary MCP/OS-exec tools. The constant
``ALLOW_USER_TOOLS_DECLARATIVE_ONLY`` is the canonical value; other values are reserved
for future expansions (e.g. ``"none"`` to disable user tools entirely).
"""

from __future__ import annotations

from automailic.domain import RuleScope, RuleScopeKind

# Tenant policy: which flavour of user-added tools is permitted.
# ``declarative_only`` (the default) — users may add template/constant tools via
# ``generate_simple_tool`` at USER scope only. Side-effecting declarative tools still
# default to requires_approval=True (the safe-by-default stance). MCP servers and
# OS-exec tools are never permitted at USER scope regardless of this policy.
ALLOW_USER_TOOLS_DECLARATIVE_ONLY = "declarative_only"
ALLOW_USER_TOOLS_NONE = "none"
# The Tenant.settings key that holds the policy value.
ALLOW_USER_TOOLS_SETTING_KEY = "allow_user_tools"

# --- Standing roles (values of User.roles) ---
ROLE_ORG_ADMIN = "org_admin"

# --- Platform operator (hosted cells; docs/hosted-zero-operator-access.md §5.3, §10) ---
# The maintainer running hosted cells. Deliberately *not* a tenant role: it is never stored in
# ``User.roles``, never resolves to a tenant, and is confined to the platform surface below
# (health, billing counters, cell metadata). It holds no config scope and no permission, and its
# presence in a role list voids every other role, so it can't be combined into a superuser.
ROLE_PLATFORM_OPERATOR = "platform_operator"

# Paths a platform-operator credential may reach. Everything else (every tenant-data route)
# answers 403 to a request that presents one, whatever else it carries.
PLATFORM_OPERATOR_PATHS = ("/api/platform/", "/api/attestation", "/health", "/ready")


def is_platform_operator_path(path: str) -> bool:
    """Whether ``path`` is on the platform surface a platform operator may use."""
    for allowed in PLATFORM_OPERATOR_PATHS:
        if allowed.endswith("/"):
            if path.startswith(allowed):
                return True
        elif path == allowed:
            return True
    return False


def mailbox_admin_role(mailbox_id: str) -> str:
    """Role a user holds to administer a particular shared mailbox."""
    return f"mailbox_admin:{mailbox_id}"


# --- Per-call permissions (a gated tool's required_permission) ---
PERMISSION_CONFIG_GLOBAL = "config.global"


def config_mailbox_permission(mailbox_id: str) -> str:
    return f"config.mailbox.{mailbox_id}"


def required_permission_for_scope(scope: RuleScope) -> str | None:
    """The permission a config write to ``scope`` must carry, or None for USER scope."""
    if scope.kind == RuleScopeKind.GLOBAL:
        return PERMISSION_CONFIG_GLOBAL
    if scope.kind == RuleScopeKind.MAILBOX:
        assert scope.ref is not None  # enforced by RuleScope validation
        return config_mailbox_permission(scope.ref)
    return None  # USER scope is self-owned


def can_write_scope(roles: list[str], scope: RuleScope, *, actor_user_id: str | None) -> bool:
    """Whether an actor with ``roles`` (and identity ``actor_user_id``) may write ``scope``."""
    if ROLE_PLATFORM_OPERATOR in roles:
        return False  # never a tenant actor, whatever else the list claims
    if ROLE_ORG_ADMIN in roles:
        return True  # config superuser
    if scope.kind == RuleScopeKind.USER:
        return scope.ref == actor_user_id  # own personal scope
    if scope.kind == RuleScopeKind.MAILBOX:
        assert scope.ref is not None
        return mailbox_admin_role(scope.ref) in roles
    return False  # GLOBAL requires org_admin


def permission_granted(roles: list[str], required: str | None) -> bool:
    """Whether an actor with ``roles`` satisfies a ``required_permission``.

    The single rule for *every* permission gate (the approval gate AND scope writes):
    a permission is satisfied when it is None, when the actor holds it directly, or when
    the actor is ``org_admin`` — the config **superuser**, which subsumes every standing
    permission (including admin-mode entry). Keeping this in one place is what stops the
    role vocabulary from drifting (e.g. an owner who can enter admin mode but mysteriously
    cannot write GLOBAL scope, or vice versa)."""
    if ROLE_PLATFORM_OPERATOR in roles:
        return False  # holds no tenant permission, not even the "no permission needed" kind
    if required is None:
        return True
    if ROLE_ORG_ADMIN in roles:
        return True
    return required in roles


def stub_owner_roles() -> list[str]:
    """Stub user-permission policy — the single seam to replace with real role management.

    The primary/owner operator (the user a connection/setup provisions) is the org config
    **superuser** (``org_admin``), so single-user deployments keep full power and can write
    every scope. Every *other* user is provisioned with **no standing roles**: they may
    write only their own USER (personal) scope; editing a shared MAILBOX or the tenant-wide
    GLOBAL layer becomes an approval-gated request routed to an ``org_admin`` (or matching
    ``mailbox_admin``). Real role assignment/management is future work."""
    return [ROLE_ORG_ADMIN]


def effective_allow_user_tools_policy(tenant_settings: dict) -> str:
    """Return the ``allow_user_tools`` policy from tenant settings (defaulting to declarative_only).

    The policy gates whether users may register tools at USER scope.  The only
    supported value today is ``"declarative_only"`` — this helper is the single
    place that reads the setting so callers do not hard-code the key.
    """
    value = tenant_settings.get(ALLOW_USER_TOOLS_SETTING_KEY, ALLOW_USER_TOOLS_DECLARATIVE_ONLY)
    return value if isinstance(value, str) else ALLOW_USER_TOOLS_DECLARATIVE_ONLY

"""AdminScopeMixin for SetupService."""

from __future__ import annotations

import logging

from automailic.authz import can_write_scope, effective_allow_user_tools_policy, required_permission_for_scope
from automailic.domain import RuleScope, RuleScopeKind, utc_now
from automailic.events import EventSource, EventType, create_event
from automailic.conversation_locks import conversation_write_lock
from typing import Any

logger = logging.getLogger(__name__)


def conversation_audit_mode_active(conversation_metadata: dict) -> bool:
    """Return True when the conversation is in named audit mode (T14.G2).

    Audit mode is config-proposal-first: config writes at a scope the actor
    owns apply directly; writes above the actor's authority become approval-gated
    requests (pending change-sets routed to a ``can_write_scope`` holder).
    """
    audit = conversation_metadata.get("audit_mode")
    return isinstance(audit, dict) and bool(audit.get("active"))


class AdminScopeMixin:
    async def enter_admin_mode(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        actor: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Enter admin/config mode for a mail thread (US-QAF-11).

        The agent calls this through the ``admin.enter`` tool, which is approval-gated
        (``side_effects``): the call blocks on the standard tool-approval gate and only
        reaches here once an operator approves it. Approval *is* the consent, so there's
        no separate request/grant handshake — executing here activates the mode.
        """
        admin_mode = {
            "requested": True,
            "active": True,
            "requested_by": actor,
            "reason": reason,
            "granted_by": "operator",
            "granted_at": utc_now().isoformat(),
        }
        await self._set_admin_mode(tenant_id, conversation_id, admin_mode)
        await self._append_admin_note(
            tenant_id, conversation_id, actor, f"Entered admin mode: {reason or 'configuration changes'}"
        )
        return {"conversation_id": conversation_id, "admin_mode": admin_mode}

    async def exit_admin_mode(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        actor: str,
    ) -> dict[str, Any]:
        """Return to normal mail-thread mode (US-QAF-11)."""
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        current = conversation.metadata.get("admin_mode") or {}
        admin_mode = {
            **current,
            "active": False,
            "requested": False,
            "exited_by": actor,
            "exited_at": utc_now().isoformat(),
        }
        await self._set_admin_mode(tenant_id, conversation_id, admin_mode)
        await self._append_admin_note(tenant_id, conversation_id, actor, "Exited admin mode")
        return {"conversation_id": conversation_id, "admin_mode": admin_mode}

    # -----------------------------------------------------------------------
    # T14.G2 — Audit mode (config-proposal-first)
    # -----------------------------------------------------------------------

    async def enter_audit_mode(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        actor: str,
        actor_user_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Enter audit mode for a mail thread (T14.G2 — config-proposal-first).

        Audit mode is a named, bounded config-override mode:

        - Config writes at a scope the actor **owns** (USER or an admin-held MAILBOX/GLOBAL)
          apply directly — same as today.
        - Config writes **above** the actor's authority become pending change-set drafts
          submitted to a ``can_write_scope`` holder for approval, rather than raising
          ``ToolValidationError``.  The existing change-set + approval gate carries the
          request; no new permission kind is introduced.
        - Declarative-only tool additions are always USER-scoped (``allow_user_tools``
          policy) and apply directly — unaffected by audit mode.

        The mode is activated via the ``audit.enter`` tool, which is approval-gated
        (``side_effects``): operator approval IS the consent.
        """
        audit_mode: dict[str, Any] = {
            "requested": True,
            "active": True,
            "requested_by": actor,
            "actor_user_id": actor_user_id,
            "reason": reason,
            "granted_by": "operator",
            "granted_at": utc_now().isoformat(),
        }
        await self._set_audit_mode(tenant_id, conversation_id, audit_mode)
        await self._append_admin_note(
            tenant_id, conversation_id, actor, f"Entered audit mode: {reason or 'config review'}"
        )
        return {"conversation_id": conversation_id, "audit_mode": audit_mode}

    async def exit_audit_mode(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        actor: str,
    ) -> dict[str, Any]:
        """Exit audit mode and return to normal mail-thread mode (T14.G2)."""
        conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
        current = conversation.metadata.get("audit_mode") or {}
        audit_mode = {
            **current,
            "active": False,
            "requested": False,
            "exited_by": actor,
            "exited_at": utc_now().isoformat(),
        }
        await self._set_audit_mode(tenant_id, conversation_id, audit_mode)
        await self._append_admin_note(tenant_id, conversation_id, actor, "Exited audit mode")
        return {"conversation_id": conversation_id, "audit_mode": audit_mode}

    async def _set_audit_mode(self, tenant_id: str, conversation_id: str, audit_mode: dict[str, Any]) -> None:
        async with conversation_write_lock(tenant_id, conversation_id):
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            metadata = {**conversation.metadata, "audit_mode": audit_mode}
            await self._persistence.upsert_conversation(conversation.model_copy(update={"metadata": metadata}))

    async def _set_admin_mode(self, tenant_id: str, conversation_id: str, admin_mode: dict[str, Any]) -> None:
        async with conversation_write_lock(tenant_id, conversation_id):
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            metadata = {**conversation.metadata, "admin_mode": admin_mode}
            await self._persistence.upsert_conversation(conversation.model_copy(update={"metadata": metadata}))

    async def _append_admin_note(self, tenant_id: str, conversation_id: str, actor: str, message: str) -> None:
        await self._conversation_manager.append_event(
            tenant_id,
            conversation_id,
            create_event(
                conversation_id,
                EventType.SYSTEM_NOTE,
                EventSource(kind="tool", identity=actor),
                {"category": "admin_mode", "message": message},
            ),
            dispatch_wake=False,
        )

    # -----------------------------------------------------------------------
    # T-D.2 — Config-chat scope context + agent projection (§6.5)
    # -----------------------------------------------------------------------

    async def get_config_scope_context(
        self,
        tenant_id: str,
        *,
        scope: RuleScope | None = None,
        actor_user_id: str | None = None,
        mailbox_id: str | None = None,
    ) -> dict[str, Any]:
        """Build the scoped projection the config agent sees (T-D.2 / §6.5).

        This is the single source-of-truth for "what can I configure here?":

        - ``writable_scope`` — the scope the actor is currently editing.
        - ``writable_rules`` — rules in that scope (editable by the actor).
        - ``inherited_rules`` — rules from wider scopes (read-only context).
        - ``capability_ceiling`` — what effect planes are available.
        - ``gate_status`` — whether the actor may apply changes right now.
        - ``banner`` — the human-readable banner text for the UI.
        - ``allow_user_tools`` — the active tool policy (GLOBAL only).

        The four §6.5 scenarios map to:

        1. User customizes personal rules  →  scope = USER:<self>, ungated.
        2. Mailbox-admin customizes shared mailbox  →  scope = MAILBOX:<id>, gated.
        3. Admin customizes global rules  →  scope = GLOBAL, gated.
        4. Admin customizes their OWN inbox  →  scope = USER:<self>, ungated (scope
           follows intent, not max privilege).

        ``scope`` defaults to USER:<actor_user_id> when actor_user_id is set and no
        explicit scope is given (scenario 1/4). Pass scope=GLOBAL or scope=MAILBOX:<id>
        to address scenarios 2/3.
        """
        actor_roles = await self._actor_roles(tenant_id, actor_user_id)

        # Resolve the effective config_scope (defaults to personal if user known).
        if scope is None:
            if actor_user_id:
                effective_scope = RuleScope.user(actor_user_id)
            else:
                effective_scope = RuleScope.global_()
        else:
            effective_scope = scope

        # Determine if this scope requires the admin.enter gate to apply.
        required_permission = required_permission_for_scope(effective_scope)
        can_apply = can_write_scope(actor_roles, effective_scope, actor_user_id=actor_user_id)

        # Capability ceiling.
        if effective_scope.kind == RuleScopeKind.USER:
            ceiling = {
                "planes": ["inbox"],
                "description": (
                    "Personal rules can sort, flag, label, and route your own inbox copy; "
                    "they cannot shape the shared agentic run or send the org reply."
                ),
            }
        else:
            ceiling = {
                "planes": ["inbox", "orchestration"],
                "description": (
                    "GLOBAL and MAILBOX rules may carry both inbox-plane (sort/label/route) "
                    "and orchestration-plane (LLM shaping, tools, skills, response policy) effects."
                ),
            }

        # Rules in this scope (writable).
        writable_rules = await self._rules_engine.list_rules_in_scope(
            tenant_id,
            mailbox_id=effective_scope.ref if effective_scope.kind == RuleScopeKind.MAILBOX else None,
            user_id=effective_scope.ref if effective_scope.kind == RuleScopeKind.USER else None,
            enabled_only=False,
        )
        # Filter to exactly this scope (not all scopes that "apply to" the viewer).
        # A USER scope lives in the user's mailbox program, so compare against the
        # program the scope resolves to (a user without a mailbox owns no steps).
        try:
            resolved_scope = await self._rules_engine.resolve_scope(tenant_id, effective_scope)
        except ValueError:
            resolved_scope = None
        writable_rules = [r for r in writable_rules if r.scope == resolved_scope]

        # Rules from wider scopes (read-only inherited context).
        inherited_rules: list[dict[str, Any]] = []
        if effective_scope.kind == RuleScopeKind.USER:
            # USER sees GLOBAL + MAILBOX as read-only context.
            all_in_scope = await self._rules_engine.list_rules_in_scope(
                tenant_id,
                mailbox_id=mailbox_id,
                user_id=actor_user_id,
                enabled_only=False,
            )
            inherited_rules = [
                {**self._rule_summary(r), "_read_only": True}
                for r in all_in_scope
                if r.scope != resolved_scope
            ]
        elif effective_scope.kind == RuleScopeKind.MAILBOX:
            # MAILBOX admin sees GLOBAL as read-only context.
            global_rules = await self._rules_engine.list_rules_in_scope(
                tenant_id, enabled_only=False
            )
            inherited_rules = [
                {**self._rule_summary(r), "_read_only": True}
                for r in global_rules
                if r.scope.kind == RuleScopeKind.GLOBAL
            ]
        # GLOBAL has no inherited scope above it.

        # Banner text (the four §6.5 scenarios).
        banner = self._config_scope_banner(effective_scope, actor_user_id=actor_user_id)

        # Tenant-level policy (only relevant context for USER actors).
        tenant_settings = await self._get_tenant_settings(tenant_id)
        allow_user_tools = effective_allow_user_tools_policy(tenant_settings)

        return {
            "config_scope": {
                "kind": effective_scope.kind,
                "ref": effective_scope.ref,
            },
            "banner": banner,
            "capability_ceiling": ceiling,
            "gate_status": {
                "required_permission": required_permission,
                "can_apply": can_apply,
                "description": (
                    "Changes can be applied directly."
                    if can_apply
                    else (
                        f"Applying changes requires the '{required_permission}' permission. "
                        "Enter admin mode with that permission first."
                    )
                ),
            },
            "writable_rules": [self._rule_summary(r) for r in writable_rules],
            "inherited_rules": inherited_rules,
            "allow_user_tools": allow_user_tools,
        }

    async def switch_config_scope(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        new_scope: RuleScope,
        actor_user_id: str | None = None,
        actor: str = "config-agent",
    ) -> dict[str, Any]:
        """Explicitly switch the config_scope for the current config conversation.

        Stores the active scope in conversation metadata so the agent can pick it up
        across turns. Returns the new scope context projection.
        """
        async with conversation_write_lock(tenant_id, conversation_id):
            conversation = await self._persistence.get_conversation(tenant_id, conversation_id)
            metadata = {
                **conversation.metadata,
                "config_scope": new_scope.model_dump(mode="json"),
            }
            await self._persistence.upsert_conversation(
                conversation.model_copy(update={"metadata": metadata})
            )
        await self._append_admin_note(
            tenant_id,
            conversation_id,
            actor,
            f"Switched config scope to {new_scope.kind}:{new_scope.ref or 'global'}",
        )
        return await self.get_config_scope_context(
            tenant_id, scope=new_scope, actor_user_id=actor_user_id
        )

    async def get_what_applies_here(
        self,
        tenant_id: str,
        *,
        mailbox_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Return the merged effective rules for a (mailbox, user) context, with per-rule source.

        Answers the "what applies here?" question: lists all rules in scope, grouped by
        their scope kind (GLOBAL / MAILBOX / USER), so the user can see which scope is
        contributing which automation.
        """
        rules = await self._rules_engine.list_rules_in_scope(
            tenant_id, mailbox_id=mailbox_id, user_id=user_id, enabled_only=False
        )
        by_scope: dict[str, list[dict[str, Any]]] = {
            "global": [],
            "mailbox": [],
            "user": [],
        }
        for rule in rules:
            key = rule.scope.kind.value  # "global" / "mailbox" / "user"
            summary = self._rule_summary(rule)
            summary["_scope_ref"] = rule.scope.ref
            by_scope[key].append(summary)

        return {
            "mailbox_id": mailbox_id,
            "user_id": user_id,
            "rules_by_scope": by_scope,
            "total_rules": len(rules),
        }

    @staticmethod
    def _config_scope_banner(scope: RuleScope, *, actor_user_id: str | None) -> str:
        """Human-readable banner for the four §6.5 config-chat scenarios."""
        if scope.kind == RuleScopeKind.USER:
            return "Editing your personal rules."
        if scope.kind == RuleScopeKind.MAILBOX:
            ref = scope.ref or "this mailbox"
            return f"Editing {ref} — changes affect everyone viewing this mailbox."
        return "Editing organization-wide automation."


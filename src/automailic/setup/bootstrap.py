"""BrandingBootstrapMixin for SetupService."""

from __future__ import annotations

import logging

from automailic.branding import BRANDING_CONFIG_KEY, merge_branding, sanitize_branding_update
from automailic.html_email import DEFAULT_REMOTE_IMAGE_MODE, MAIL_REMOTE_IMAGES_CONFIG_KEY, REMOTE_IMAGE_MODES
from automailic.persistence.base import PersistenceNotFoundError
from automailic.runtime_bootstrap import AGENT_RUNTIME_CONFIG_KEY, AgentRuntimeBootstrapConfig, AgentRuntimeBootstrapSummary, AgentRuntimeProvider, AgentRuntimeStatus, DEFAULT_AGENT_MODEL, DEFAULT_AGENT_RUNTIME_SECRET_REF, DEFAULT_EMBEDDING_BASE_URL, DEFAULT_EMBEDDING_MODEL, DEFAULT_EMBEDDING_SECRET_REF, DEFAULT_OPENAI_COMPATIBLE_BASE_URL, EMBEDDING_CONFIG_KEY, EmbeddingBootstrapConfig, EmbeddingBootstrapSummary, EmbeddingProvider, EmbeddingRuntimeStatus, embedding_secret_required
from automailic.signatures import Signature, get_signature, set_signature
from typing import Any
from automailic.setup.models import SecureFieldSpec

logger = logging.getLogger(__name__)

class BrandingBootstrapMixin:
    async def get_branding(self, tenant_id: str) -> dict[str, str]:
        stored = await self._persistence.get_config(tenant_id, BRANDING_CONFIG_KEY)
        return merge_branding(stored)

    async def set_branding(self, tenant_id: str, update: dict[str, Any]) -> dict[str, str]:
        stored = await self._persistence.get_config(tenant_id, BRANDING_CONFIG_KEY)
        merged = merge_branding(stored)
        merged.update(sanitize_branding_update(update))
        await self._persistence.set_config(tenant_id, BRANDING_CONFIG_KEY, merged)
        return merged

    async def get_mailbox_signature(self, tenant_id: str, mailbox_id: str) -> dict[str, Any] | None:
        """Return the configured outbound signature for *mailbox_id* (T05.A1)."""
        signature = await get_signature(self._persistence, tenant_id, mailbox_id)
        return signature.model_dump(mode="json") if signature is not None else None

    async def set_mailbox_signature(
        self, tenant_id: str, mailbox_id: str, signature: dict[str, Any]
    ) -> dict[str, Any]:
        """Persist the outbound signature for *mailbox_id* (T05.A1)."""
        stored = await set_signature(
            self._persistence, tenant_id, mailbox_id, Signature.model_validate(signature)
        )
        return stored.model_dump(mode="json")

    async def get_remote_image_mode(
        self, tenant_id: str, *, mailbox_id: str | None = None
    ) -> str:
        """Resolve the remote-image display policy ("block" | "proxy"). A mailbox-scoped
        value (when *mailbox_id* is given) overrides the tenant default; absent either, the
        default is ``DEFAULT_REMOTE_IMAGE_MODE`` ("proxy") so emails show their images."""
        value = None
        if mailbox_id:
            value = await self._persistence.get_config(
                tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY, scope_type="mailbox", scope_id=mailbox_id
            )
        if value is None:
            value = await self._persistence.get_config(tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY)
        if isinstance(value, dict):
            value = value.get("mode")
        return value if value in REMOTE_IMAGE_MODES else DEFAULT_REMOTE_IMAGE_MODE

    async def set_remote_image_mode(
        self, tenant_id: str, mode: str, *, mailbox_id: str | None = None
    ) -> dict[str, Any]:
        """Set the remote-image display policy at tenant scope (default) or, when
        *mailbox_id* is given, for that one mailbox. *mode* must be in ``REMOTE_IMAGE_MODES``."""
        if mode not in REMOTE_IMAGE_MODES:
            raise ValueError(f"mode must be one of {sorted(REMOTE_IMAGE_MODES)}")
        payload = {"mode": mode}
        if mailbox_id:
            await self._persistence.set_config(
                tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY, payload,
                scope_type="mailbox", scope_id=mailbox_id,
            )
        else:
            await self._persistence.set_config(tenant_id, MAIL_REMOTE_IMAGES_CONFIG_KEY, payload)
        return {"mode": mode, "scope": "mailbox" if mailbox_id else "tenant", "mailbox_id": mailbox_id}

    async def ensure_agent_runtime_bootstrap(
        self,
        tenant_id: str,
        *,
        actor: str,
        source_kind: str = "system",
        enabled: bool = True,
        provider: AgentRuntimeProvider = AgentRuntimeProvider.OPENAI_COMPATIBLE,
        model: str | None = None,
        base_url: str | None = None,
    ) -> AgentRuntimeBootstrapSummary:
        raw = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw is not None:
            return await self.get_agent_runtime_bootstrap_summary(tenant_id)
        return await self.configure_agent_runtime_bootstrap(
            tenant_id,
            enabled=enabled,
            provider=provider,
            model=model,
            base_url=base_url,
            actor=actor,
            source_kind=source_kind,
        )

    async def configure_agent_runtime_bootstrap(
        self,
        tenant_id: str,
        *,
        enabled: bool,
        provider: AgentRuntimeProvider,
        model: str | None,
        base_url: str | None,
        actor: str,
        source_kind: str = "user",
    ) -> AgentRuntimeBootstrapSummary:
        existing_secret_ref = DEFAULT_AGENT_RUNTIME_SECRET_REF
        raw_existing = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_existing is not None:
            try:
                existing_secret_ref = AgentRuntimeBootstrapConfig.model_validate(raw_existing).secret_ref
            except Exception:
                existing_secret_ref = DEFAULT_AGENT_RUNTIME_SECRET_REF

        definition = AgentRuntimeBootstrapConfig(
            enabled=enabled,
            provider=provider,
            model=model or DEFAULT_AGENT_MODEL,
            base_url=base_url or DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
            secret_ref=existing_secret_ref,
        )
        await self._persistence.set_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY, definition.model_dump(mode="json"))

        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        pending_requests = await self._list_pending_secure_input_requests_for_target(
            tenant_id,
            definition.secret_ref,
        )
        if enabled and not (isinstance(raw_secret, str) and raw_secret.strip()) and not pending_requests:
            await self._create_secure_input_request(
                tenant_id,
                SecureFieldSpec(name="api_key", description="Agent runtime API key"),
                target_config_key=definition.secret_ref,
                bundle_key=None,
                conversation_id=None,
                metadata={"scope": "agent_runtime", "provider": definition.provider},
                actor=actor,
                source_kind=source_kind,
            )

        return await self.get_agent_runtime_bootstrap_summary(tenant_id)

    async def get_agent_runtime_bootstrap_summary(self, tenant_id: str) -> AgentRuntimeBootstrapSummary:
        raw_definition = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_definition is None:
            return AgentRuntimeBootstrapSummary(
                blocked_reason="Agent runtime provider configuration has not been created yet.",
            )

        try:
            definition = AgentRuntimeBootstrapConfig.model_validate(raw_definition)
        except Exception:
            return AgentRuntimeBootstrapSummary(
                blocked_reason="Agent runtime provider configuration is invalid.",
            )

        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        secret_configured = isinstance(raw_secret, str) and bool(raw_secret.strip())
        pending_secure_inputs: list[dict[str, Any]] = []
        if definition.enabled and not secret_configured:
            pending_secure_inputs = [
                self._request_summary(item)
                for item in await self._list_pending_secure_input_requests_for_target(tenant_id, definition.secret_ref)
            ]

        if not definition.enabled:
            status = AgentRuntimeStatus.DISABLED
            blocked_reason = "Agent runtime bootstrap is disabled."
        elif secret_configured:
            status = AgentRuntimeStatus.READY
            blocked_reason = None
        else:
            status = AgentRuntimeStatus.AWAITING_SECRET
            blocked_reason = "Agent runtime API key is still required."

        return AgentRuntimeBootstrapSummary(
            enabled=definition.enabled,
            ready=status == AgentRuntimeStatus.READY,
            status=status,
            provider=definition.provider,
            model=definition.model,
            base_url=definition.base_url,
            secret_ref=definition.secret_ref,
            secret_configured=secret_configured,
            blocked_reason=blocked_reason,
            pending_secure_inputs=pending_secure_inputs,
        )

    async def provide_agent_runtime_secret(
        self,
        tenant_id: str,
        value: str,
        *,
        actor: str = "api",
        source_kind: str = "user",
    ) -> AgentRuntimeBootstrapSummary:
        raw_definition = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_definition is None:
            await self.ensure_agent_runtime_bootstrap(tenant_id, actor=actor, source_kind=source_kind)
            raw_definition = await self._persistence.get_config(tenant_id, AGENT_RUNTIME_CONFIG_KEY)
        if raw_definition is None:
            raise PersistenceNotFoundError("AgentRuntimeBootstrapConfig")
        definition = AgentRuntimeBootstrapConfig.model_validate(raw_definition)

        pending_requests = await self._list_pending_secure_input_requests_for_target(tenant_id, definition.secret_ref)
        if pending_requests:
            for request in pending_requests:
                await self.provide_secure_input(tenant_id, request.id, value, actor=actor, source_kind=source_kind)
        else:
            await self._persistence.set_config(tenant_id, definition.secret_ref, value)

        return await self.get_agent_runtime_bootstrap_summary(tenant_id)

    # --- Embedding runtime bootstrap (RAG / Domain 09) ---------------------------
    #
    # Configured like a MAILBOX, not like the LLM runtime. The LLM is API/CLI-only
    # because of a bootstrap paradox (no agent exists yet to call a config tool); the
    # embedder has no such paradox — an agent is already running and configures it
    # conversationally via `embedding.configure` + `embedding.healthcheck`, exactly as it
    # connects a mailbox via `drivers.configure_mailbox` + `drivers.healthcheck_mailbox`.
    #
    # The API key never travels inline — it rides the secure-input flow into
    # ``secret_ref``. Configure stores settings + requests the key; **healthcheck** runs
    # the probe (a one-input test embed) that confirms reachability and locks the model's
    # output dimension. The probe is its own step because the secure form delivers the key
    # through the generic secure-input path, NOT through configure — so verification can
    # only be an explicit follow-up, mirroring drivers.healthcheck_mailbox.

    async def get_embedding_bootstrap_summary(self, tenant_id: str) -> EmbeddingBootstrapSummary:
        raw_definition = await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
        if raw_definition is None:
            return EmbeddingBootstrapSummary(
                blocked_reason="Embedding provider configuration has not been created yet.",
            )
        try:
            definition = EmbeddingBootstrapConfig.model_validate(raw_definition)
        except Exception:
            return EmbeddingBootstrapSummary(
                blocked_reason="Embedding provider configuration is invalid.",
            )

        secret_required = embedding_secret_required(definition.base_url)
        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        secret_configured = isinstance(raw_secret, str) and bool(raw_secret.strip())
        pending_secure_inputs: list[dict[str, Any]] = []
        if definition.enabled and secret_required and not secret_configured:
            pending_secure_inputs = [
                self._request_summary(item)
                for item in await self._list_pending_secure_input_requests_for_target(
                    tenant_id, definition.secret_ref
                )
            ]

        if not definition.enabled:
            status = EmbeddingRuntimeStatus.DISABLED
            blocked_reason = "Embedding runtime is disabled."
        elif secret_required and not secret_configured:
            status = EmbeddingRuntimeStatus.AWAITING_SECRET
            blocked_reason = "Embedding API key is still required."
        elif definition.dimensions is None:
            status = EmbeddingRuntimeStatus.NEEDS_PROBE
            blocked_reason = "Verify the embedding endpoint to lock the vector dimension."
        else:
            status = EmbeddingRuntimeStatus.READY
            blocked_reason = None

        return EmbeddingBootstrapSummary(
            enabled=definition.enabled,
            ready=status == EmbeddingRuntimeStatus.READY,
            status=status,
            provider=definition.provider,
            model=definition.model,
            base_url=definition.base_url,
            dimensions=definition.dimensions,
            secret_ref=definition.secret_ref,
            secret_required=secret_required,
            secret_configured=secret_configured,
            blocked_reason=blocked_reason,
            pending_secure_inputs=pending_secure_inputs,
        )

    async def ensure_embedding_bootstrap(
        self,
        tenant_id: str,
        *,
        actor: str,
        source_kind: str = "user",
    ) -> EmbeddingBootstrapSummary:
        if await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY) is not None:
            return await self.get_embedding_bootstrap_summary(tenant_id)
        return await self.configure_embedding_bootstrap(
            tenant_id,
            enabled=True,
            provider=EmbeddingProvider.OPENAI_COMPATIBLE,
            model=None,
            base_url=None,
            actor=actor,
            source_kind=source_kind,
        )

    async def configure_embedding_bootstrap(
        self,
        tenant_id: str,
        *,
        enabled: bool,
        provider: EmbeddingProvider,
        model: str | None,
        base_url: str | None,
        dimensions: int | None = None,
        input_type: str | None = None,
        timeout_s: float | None = None,
        actor: str,
        source_kind: str = "user",
    ) -> EmbeddingBootstrapSummary:
        # Embedding-dependent tools are hidden until an embedder resolves; drop the
        # readiness cache so they appear as soon as this takes effect.
        from automailic.bootstrap import invalidate_tool_readiness

        invalidate_tool_readiness(tenant_id)
        existing_secret_ref = DEFAULT_EMBEDDING_SECRET_REF
        existing: EmbeddingBootstrapConfig | None = None
        raw_existing = await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
        if raw_existing is not None:
            try:
                existing = EmbeddingBootstrapConfig.model_validate(raw_existing)
                existing_secret_ref = existing.secret_ref
            except Exception:
                existing = None

        resolved_model = model or DEFAULT_EMBEDDING_MODEL
        resolved_base_url = base_url or DEFAULT_EMBEDDING_BASE_URL
        # A model/base_url change invalidates a previously-probed dimension: it must be
        # re-verified before indexing (a mixed-dimension index is broken). Carry the old
        # value only when the model + endpoint are unchanged and no override is given.
        carried_dim: int | None = None
        if (
            dimensions is None
            and existing is not None
            and existing.model == resolved_model
            and existing.base_url == resolved_base_url
        ):
            carried_dim = existing.dimensions

        definition = EmbeddingBootstrapConfig(
            enabled=enabled,
            provider=provider,
            model=resolved_model,
            base_url=resolved_base_url,
            dimensions=dimensions if dimensions is not None else carried_dim,
            input_type=input_type or (existing.input_type if existing else "none"),
            timeout_s=timeout_s if timeout_s is not None else (existing.timeout_s if existing else 30.0),
            secret_ref=existing_secret_ref,
        )
        await self._persistence.set_config(
            tenant_id, EMBEDDING_CONFIG_KEY, definition.model_dump(mode="json")
        )

        secret_required = embedding_secret_required(definition.base_url)
        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        has_secret = isinstance(raw_secret, str) and bool(raw_secret.strip())
        pending_requests = await self._list_pending_secure_input_requests_for_target(
            tenant_id, definition.secret_ref
        )
        if enabled and secret_required and not has_secret and not pending_requests:
            await self._create_secure_input_request(
                tenant_id,
                SecureFieldSpec(name="api_key", description="Embedding API key"),
                target_config_key=definition.secret_ref,
                bundle_key=None,
                conversation_id=None,
                metadata={"scope": "embedding_runtime", "provider": definition.provider},
                actor=actor,
                source_kind=source_kind,
            )

        # No probe here: when a key is needed it arrives later via the secure form, and
        # the agent verifies with embedding.healthcheck (mirrors drivers.healthcheck_mailbox).
        return await self.get_embedding_bootstrap_summary(tenant_id)

    async def healthcheck_embedding(self, tenant_id: str) -> EmbeddingBootstrapSummary:
        """Verify the embedding endpoint with a one-input test embed and lock the model's
        output dimension. The mailbox-style ``embedding.healthcheck`` step — call it after
        configuring (and after the secure form delivers the key). Best-effort: a down
        endpoint leaves dimensions unset (status ``needs_probe``) rather than raising."""
        raw_definition = await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
        if raw_definition is None:
            return await self.get_embedding_bootstrap_summary(tenant_id)
        definition = EmbeddingBootstrapConfig.model_validate(raw_definition)
        if not definition.enabled:
            return await self.get_embedding_bootstrap_summary(tenant_id)
        raw_secret = await self._persistence.get_config(tenant_id, definition.secret_ref)
        secret = raw_secret if isinstance(raw_secret, str) and raw_secret.strip() else None
        if secret is None and embedding_secret_required(definition.base_url):
            # Can't verify without the key yet — surface awaiting_secret rather than probing.
            return await self.get_embedding_bootstrap_summary(tenant_id)
        await self._probe_embedding(tenant_id, definition, secret)
        return await self.get_embedding_bootstrap_summary(tenant_id)

    async def provide_embedding_secret(
        self,
        tenant_id: str,
        value: str,
        *,
        actor: str = "api",
        source_kind: str = "user",
    ) -> EmbeddingBootstrapSummary:
        # Embedding-dependent tools are hidden until an embedder resolves; drop the
        # readiness cache so they appear as soon as this takes effect.
        from automailic.bootstrap import invalidate_tool_readiness

        invalidate_tool_readiness(tenant_id)
        raw_definition = await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
        if raw_definition is None:
            await self.ensure_embedding_bootstrap(tenant_id, actor=actor, source_kind=source_kind)
            raw_definition = await self._persistence.get_config(tenant_id, EMBEDDING_CONFIG_KEY)
        if raw_definition is None:
            raise PersistenceNotFoundError("EmbeddingBootstrapConfig")
        definition = EmbeddingBootstrapConfig.model_validate(raw_definition)

        pending_requests = await self._list_pending_secure_input_requests_for_target(
            tenant_id, definition.secret_ref
        )
        if pending_requests:
            for request in pending_requests:
                await self.provide_secure_input(
                    tenant_id, request.id, value, actor=actor, source_kind=source_kind
                )
        else:
            await self._persistence.set_config(tenant_id, definition.secret_ref, value)

        # API/CLI convenience: this single-shot path verifies immediately. The agent flow
        # instead fills the secure form (generic path) and then calls embedding.healthcheck.
        return await self.healthcheck_embedding(tenant_id)

    async def _probe_embedding(
        self,
        tenant_id: str,
        definition: EmbeddingBootstrapConfig,
        api_key: str | None,
    ) -> None:
        """Run a one-input test embed to confirm reachability and lock the dimension.

        Best-effort: a failure leaves ``dimensions`` unset (summary surfaces
        ``needs_probe`` + a blocked reason) rather than raising — configuration must
        never hard-fail on a down endpoint.
        """
        from automailic.rag.embedder import (
            EmbeddingConfig,
            EmbedderUnavailableError,
            build_embedder,
        )

        embedder = build_embedder(
            EmbeddingConfig(
                base_url=definition.base_url,
                model=definition.model,
                api_key=api_key,
                provider=str(definition.provider),
                timeout_s=definition.timeout_s,
                input_type=definition.input_type,
            )
        )
        try:
            dimension = await embedder.probe()
        except EmbedderUnavailableError:
            return
        updated = definition.model_copy(update={"dimensions": dimension})
        await self._persistence.set_config(
            tenant_id, EMBEDDING_CONFIG_KEY, updated.model_dump(mode="json")
        )


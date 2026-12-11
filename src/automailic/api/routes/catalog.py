"""HTTP routes for the mail catalog (automailic/mail_catalog.py): refresh a mailbox's
whole-folder header catalog and read its summary."""

from __future__ import annotations

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, Field

from automailic.api.visibility import ConversationVisibility


class CatalogRefreshRequest(BaseModel):
    # Folders to rescan, by provider name; empty means the inbox.
    folders: list[str] = Field(default_factory=list, max_length=20)


def register(app, deps):
    visibility = ConversationVisibility(deps)

    def _service():
        service = getattr(deps.runtime, "mail_catalog_service", None)
        if service is None:
            raise HTTPException(status_code=503, detail="mail catalog unavailable")
        return service

    @app.get("/api/mail/{mailbox_id}/catalog")
    async def mail_catalog_summary(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        return await _service().summary(resolved_tenant_id, mailbox_id)

    @app.post("/api/mail/{mailbox_id}/catalog/refresh")
    async def mail_catalog_refresh(
        mailbox_id: str,
        payload: CatalogRefreshRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await visibility.require_mailbox_visible(request, resolved_tenant_id, mailbox_id)
        # Reads the mailbox through its driver: the same access a mail listing needs.
        await deps.async_persistence.get_mailbox(resolved_tenant_id, mailbox_id)
        return await _service().refresh(resolved_tenant_id, mailbox_id, payload.folders or None)

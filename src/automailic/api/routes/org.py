"""HTTP routes for the org surface (split out of api/app.py)."""

from __future__ import annotations

import logging

from automailic.api.models import AcceptInvitationRequest, InviteUserRequest, MapUserToSharedMailboxRequest, RegisterSharedMailboxRequest, SetDefaultResponderRequest
from automailic.identity import InsufficientPermissionsError, InvitationAlreadyUsedError, InvitationExpiredError, InvitationNotFoundError
from automailic.api.visibility import ConversationVisibility
from fastapi import HTTPException, Header, Request

logger = logging.getLogger(__name__)


def register(app, deps):
    @app.post("/api/org/invitations")
    async def invite_user(
        payload: InviteUserRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
        actor_user_id: str = Header(default="api", alias="X-Actor-User-Id"),
    ) -> dict[str, object]:
        """Invite a new user into the tenant (requires org_admin role)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            inv = svc.invite_user(
                resolved_tenant_id,
                payload.email,
                inviter_user_id=deps._actor_user_id_from_request(request, actor_user_id),
                actor_roles=await deps._actor_roles_from_request(request, resolved_tenant_id),
                roles=payload.roles,
                ttl_hours=payload.ttl_hours,
                metadata=dict(payload.metadata),
            )
        except InsufficientPermissionsError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"invitation": inv.model_dump(mode="json")}

    @app.get("/api/org/invitations")
    async def list_invitations(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """List all invitations for the tenant."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        await ConversationVisibility(deps).require_org_admin(request, resolved_tenant_id)
        invitations = deps._get_invitation_service().list_invitations(resolved_tenant_id)
        # The token is the acceptance secret: only the invite response carries it, once.
        return {"invitations": [i.model_dump(mode="json", exclude={"token"}) for i in invitations]}

    @app.get("/api/org/invitations/{invitation_id}")
    async def get_invitation(
        invitation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Fetch a single invitation by ID."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        try:
            await ConversationVisibility(deps).require_org_admin(request, resolved_tenant_id)
            inv = deps._get_invitation_service().get_invitation(resolved_tenant_id, invitation_id)
        except InvitationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"invitation": inv.model_dump(mode="json", exclude={"token"})}

    @app.delete("/api/org/invitations/{invitation_id}")
    async def revoke_invitation_route(
        invitation_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Revoke a pending invitation (requires org_admin role)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            inv = svc.revoke_invitation(
                resolved_tenant_id,
                invitation_id,
                actor_roles=await deps._actor_roles_from_request(request, resolved_tenant_id),
            )
        except InsufficientPermissionsError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except InvitationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except InvitationAlreadyUsedError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"invitation": inv.model_dump(mode="json")}

    @app.post("/api/org/invitations/{invitation_id}/accept")
    async def accept_invitation_route(
        invitation_id: str,
        payload: AcceptInvitationRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Accept an invitation by token, provisioning the user + personal mailbox."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            inv, user, mailbox = svc.accept_invitation(
                resolved_tenant_id,
                payload.token,
                user_id=payload.user_id,
                display_name=payload.display_name,
            )
        except InvitationNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except InvitationAlreadyUsedError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except InvitationExpiredError as exc:
            raise HTTPException(status_code=410, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {
            "invitation": inv.model_dump(mode="json", exclude={"token"}),
            "user": user.model_dump(mode="json"),
            "mailbox": mailbox.model_dump(mode="json"),
        }

    @app.post("/api/org/shared-mailboxes")
    async def register_shared_mailbox(
        payload: RegisterSharedMailboxRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Register a shared mailbox or distribution list (requires org_admin role)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            shared = svc.register_shared_mailbox(
                resolved_tenant_id,
                mailbox_id=payload.mailbox_id,
                address=payload.address,
                display_name=payload.display_name,
                viewer_user_ids=payload.viewer_user_ids,
                default_responder_user_id=payload.default_responder_user_id,
                default_author_name=payload.default_author_name,
                is_distribution_list=payload.is_distribution_list,
                actor_roles=await deps._actor_roles_from_request(request, resolved_tenant_id),
                metadata=dict(payload.metadata),
            )
        except InsufficientPermissionsError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"shared_mailbox": shared.model_dump(mode="json")}

    @app.get("/api/org/shared-mailboxes")
    async def list_shared_mailboxes(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """List all registered shared mailboxes for the tenant."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        shared_list = deps._get_invitation_service().list_shared_mailboxes(resolved_tenant_id)
        return {"shared_mailboxes": [s.model_dump(mode="json") for s in shared_list]}

    @app.get("/api/org/shared-mailboxes/{mailbox_id}")
    async def get_shared_mailbox(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Fetch a single shared mailbox record."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        try:
            shared = deps._get_invitation_service().get_shared_mailbox(resolved_tenant_id, mailbox_id)
        except Exception:
            raise HTTPException(status_code=404, detail=mailbox_id)
        return {"shared_mailbox": shared.model_dump(mode="json")}

    @app.post("/api/org/shared-mailboxes/{mailbox_id}/viewers")
    async def map_user_to_shared_mailbox(
        mailbox_id: str,
        payload: MapUserToSharedMailboxRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Add a user as a viewer of a shared mailbox (requires org_admin role)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            shared = svc.map_user_to_shared_mailbox(
                resolved_tenant_id,
                mailbox_id,
                payload.user_id,
                actor_roles=await deps._actor_roles_from_request(request, resolved_tenant_id),
            )
        except InsufficientPermissionsError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"shared_mailbox": shared.model_dump(mode="json")}

    @app.put("/api/org/shared-mailboxes/{mailbox_id}/default-responder")
    async def set_default_responder(
        mailbox_id: str,
        payload: SetDefaultResponderRequest,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        """Configure the default responder/author for autonomous replies (requires org_admin role)."""
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        svc = deps._get_invitation_service()
        try:
            shared = svc.set_default_responder(
                resolved_tenant_id,
                mailbox_id,
                responder_user_id=payload.responder_user_id,
                author_name=payload.author_name,
                actor_roles=await deps._actor_roles_from_request(request, resolved_tenant_id),
            )
        except InsufficientPermissionsError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"shared_mailbox": shared.model_dump(mode="json")}

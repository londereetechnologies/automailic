"""API route modules. Each exposes register(app, ctx)."""

from __future__ import annotations

from automailic.api.routes.system import register as register_system
from automailic.api.routes.auth import register as register_auth
from automailic.api.routes.plugin import register as register_plugin
from automailic.api.routes.conversations import register as register_conversations
from automailic.api.routes.alerts import register as register_alerts
from automailic.api.routes.watches import register as register_watches
from automailic.api.routes.config import register as register_config
from automailic.api.routes.drafts import register as register_drafts
from automailic.api.routes.search import register as register_search
from automailic.api.routes.mail import register as register_mail
from automailic.api.routes.org import register as register_org

__all__ = [
    "register_system",
    "register_auth",
    "register_plugin",
    "register_conversations",
    "register_alerts",
    "register_watches",
    "register_config",
    "register_drafts",
    "register_search",
    "register_mail",
    "register_org",
]

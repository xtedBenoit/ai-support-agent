"""
Pluggable CRM / Ticketing Adapter Architecture for Support Agent.
"""

from demo_app.crm_adapters.base import (
    CRMAdapter,
    CRMExternalRef,
    CRMTicketPayload,
    CRMWebhookEvent,
)
from demo_app.crm_adapters.generic_webhook_adapter import GenericWebhookCRMAdapter
from demo_app.crm_adapters.local_adapter import LocalSQLiteCRMAdapter
from demo_app.crm_adapters.registry import CRMRegistry, crm_registry
from demo_app.crm_adapters.zendesk_adapter import ZendeskCRMAdapter

__all__ = [
    "CRMAdapter",
    "CRMExternalRef",
    "CRMTicketPayload",
    "CRMWebhookEvent",
    "CRMRegistry",
    "ZendeskCRMAdapter",
    "GenericWebhookCRMAdapter",
    "LocalSQLiteCRMAdapter",
    "crm_registry",
]

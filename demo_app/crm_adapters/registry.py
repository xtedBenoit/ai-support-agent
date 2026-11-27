"""
registry.py
===========
Plug-and-Play Registry managing all registered CRM / Ticketing adapters.
Supports dynamic registration (`crm_registry.register(MyCustomAdapter())`)
and safe runtime switching (`crm_registry.set_active("zendesk")`).
"""

import os
from typing import Any, Dict, List

from demo_app.crm_adapters.base import CRMAdapter
from demo_app.crm_adapters.generic_webhook_adapter import GenericWebhookCRMAdapter
from demo_app.crm_adapters.local_adapter import LocalSQLiteCRMAdapter
from demo_app.crm_adapters.zendesk_adapter import ZendeskCRMAdapter


class CRMRegistry:
    """Thread-safe registry for pluggable CRM adapters."""

    def __init__(self, default_provider: str = "zendesk") -> None:
        self._adapters: Dict[str, CRMAdapter] = {}
        self._active_provider: str = default_provider

    def register(self, adapter: CRMAdapter) -> None:
        """Register or replace a CRMAdapter instance by its `provider_name`."""
        if not isinstance(adapter, CRMAdapter):
            raise TypeError("Adapter must inherit from CRMAdapter")
        self._adapters[adapter.provider_name] = adapter

    def unregister(self, provider_name: str) -> None:
        """Remove an adapter (reverts to fallback if currently active)."""
        self._adapters.pop(provider_name, None)
        if self._active_provider == provider_name and self._adapters:
            self._active_provider = next(iter(self._adapters))

    def get(self, provider_name: str) -> CRMAdapter:
        if provider_name not in self._adapters:
            raise KeyError(f"Unknown CRM adapter '{provider_name}'. Registered: {list(self._adapters)}")
        return self._adapters[provider_name]

    def get_active(self) -> CRMAdapter:
        if self._active_provider in self._adapters:
            return self._adapters[self._active_provider]
        if "local" in self._adapters:
            return self._adapters["local"]
        raise RuntimeError("No CRM adapters registered.")

    def set_active(self, provider_name: str) -> CRMAdapter:
        adapter = self.get(provider_name)
        self._active_provider = adapter.provider_name
        return adapter

    def list_adapters(self) -> List[Dict[str, Any]]:
        active_name = self.get_active().provider_name
        return [
            {**adapter.health_info(), "active": name == active_name}
            for name, adapter in self._adapters.items()
        ]


def build_default_registry() -> CRMRegistry:
    """Create registry pre-loaded with Zendesk (default), Generic Webhook CRM, and Local SQLite."""
    default_provider = os.getenv("CRM_PROVIDER", "zendesk").strip().lower() or "zendesk"
    reg = CRMRegistry(default_provider=default_provider)
    reg.register(ZendeskCRMAdapter())
    reg.register(GenericWebhookCRMAdapter())
    reg.register(LocalSQLiteCRMAdapter())
    if default_provider not in reg._adapters:
        reg.set_active("zendesk")
    return reg


crm_registry = build_default_registry()

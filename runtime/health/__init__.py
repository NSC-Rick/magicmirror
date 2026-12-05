"""System Health & Diagnostics Engine (SHDE) — runtime-owned
collection, health assessment, fault lifecycle and persistence.
Studio visualizes; the runtime keeps working when Studio is closed."""

from .engine import (DiagError, DiagnosticProvider, HealthEngine,
                     create_health_engine)

__all__ = ["DiagError", "DiagnosticProvider", "HealthEngine",
           "create_health_engine"]

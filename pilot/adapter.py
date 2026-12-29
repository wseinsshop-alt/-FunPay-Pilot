"""Integration boundary; no hidden network access to the marketplace."""
from dataclasses import dataclass

@dataclass(frozen=True)
class AccountStatus:
    connected: bool = False
    reason: str = 'Подтверждённый разрешённый интерфейс FunPay не настроен.'

class IntegrationUnavailable(RuntimeError): pass

class FunPayAdapter:
    def status(self): return AccountStatus()
    def connect(self, *args, **kwargs): raise IntegrationUnavailable(self.status().reason)
    def execute(self, *args, **kwargs): raise IntegrationUnavailable(self.status().reason)

# Future authorized integrations implement a separately reviewed adapter;
# credentials must not be collected until that adapter is supported.

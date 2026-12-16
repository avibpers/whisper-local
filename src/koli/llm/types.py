# llm/types.py
# What a model call returns, and the errors the layer tells apart. Callers only
# ever see Result: complete() turns every error into Result.error, so a
# provider that is down can never break dictation.

from dataclasses import dataclass
from typing import Optional


@dataclass
class Result:
    text: str = ''
    error: str = ''
    provider: str = ''
    model: str = ''
    tokens_in: int = 0
    tokens_out: int = 0
    cost: Optional[float] = None    # dollars, from usage/prices.yaml; None when the model has no price
    searched: bool = False          # the model searched the web (True when it was allowed and can't tell)

    @property
    def ok(self) -> bool:
        return bool(self.text) and not self.error


# The caller's on_text raises this to end an answer part way: the connection
# closes, so the model stops writing (and costing), and no other model is tried.
class AnswerStopped(Exception):
    pass


# Something the user has to set up: no model chosen, no key, not connected.
# Not worth retrying or falling back silently; the message says what to do.
class ConfigError(Exception):
    pass


# The saved login can't be refreshed any more; only Connect again fixes it.
class ReconnectNeeded(Exception):
    pass


# The provider answered with an error, or the answer was unusable.
class ProviderError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status

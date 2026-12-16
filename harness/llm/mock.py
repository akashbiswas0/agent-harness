from typing import Callable, Optional, Union

from harness.llm.base import CompletionResult

"""Deterministic LLM stub for offline runner tests.

Returns scripted raw responses in order; once exhausted it returns `default`
(a hold). Records every (system, user) call for assertions.
"""

ResponseSource = Union[list[str], Callable[[str, str], str]]


class MockLLMClient:
    def __init__(
        self,
        responses: Optional[ResponseSource] = None,
        *,
        default: str = '{"action": "hold", "reasoning": "no edge"}',
        usage: Optional[dict] = None,
    ):
        self._responses = responses
        self._default = default
        self._usage = usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        self.calls: list[tuple[str, str]] = []
        self.web_search_calls: list[bool] = []  # web_search flag per call, for assertions
        self.search_limits: list[int | None] = []  # web_search_max_uses per call
        self._idx = 0

    def complete(
        self,
        system: str,
        user: str,
        *,
        model_identifier: str,
        temperature: float = 0.2,
        max_tokens: int = 1500,
        web_search: bool = False,
        web_search_max_results: int | None = None,
        web_search_max_total_results: int | None = None,
        web_search_max_uses: int | None = None,
        cache_prefix: str = "",
    ) -> CompletionResult:
        if cache_prefix:
            user = f"{cache_prefix}\n\n{user}"  # what the model receives, as one text
        self.calls.append((system, user))
        self.web_search_calls.append(web_search)
        self.search_limits.append(web_search_max_uses)
        if callable(self._responses):
            text = self._responses(system, user)
        elif isinstance(self._responses, list) and self._idx < len(self._responses):
            text = self._responses[self._idx]
            self._idx += 1
        else:
            text = self._default
        return CompletionResult(text=text, usage=dict(self._usage), model=model_identifier)

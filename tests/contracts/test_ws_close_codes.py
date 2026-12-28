"""The signal socket's close codes mean the same thing to the API and the workbench.

The API closes the signal WebSocket with a code per reason (issue #87), and
the workbench decides from that code whether to sign out, stop, or reconnect.
The two sides declare the codes separately, in routes/signals.py and in
frontend/src/contexts/ws.ts, so this test fails the moment they drift apart.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from services.api.anveshak.api.routes import signals

pytestmark = pytest.mark.contract

_REPO = next(p for p in Path(__file__).resolve().parents if (p / "frontend" / "src").is_dir())
_WS_TS = _REPO / "frontend" / "src" / "contexts" / "ws.ts"

_NAMES = (
    "WS_CLOSE_TOKEN_INVALID",
    "WS_CLOSE_TOKEN_EXPIRED",
    "WS_CLOSE_NO_ORG",
    "WS_CLOSE_TOKEN_REVOKED",
)


def _frontend_codes() -> dict[str, int]:
    source = _WS_TS.read_text()
    return {
        name: int(value)
        for name, value in re.findall(r"export const (WS_CLOSE_\w+) = (\d+)", source)
    }


@pytest.mark.parametrize("name", _NAMES)
def test_close_code_matches_between_api_and_workbench(name: str) -> None:
    assert _frontend_codes().get(name) == getattr(signals, name)


def test_every_api_close_code_is_known_to_the_workbench() -> None:
    api_codes = {n: v for n, v in vars(signals).items() if n.startswith("WS_CLOSE_")}
    assert api_codes == _frontend_codes()


def test_every_token_refusal_reason_has_a_close_code() -> None:
    from typing import get_args

    from services.api.anveshak.api.auth.jwt import TokenRefusalReason

    assert set(signals._CLOSE_CODE_FOR_REFUSAL) == set(get_args(TokenRefusalReason))

import asyncio
from collections.abc import Awaitable, Callable

from ci_coordinator.app.ci_economics import (
    CiEconomicsReadForbidden,
    CiEconomicsReadUnavailable,
)
from ci_coordinator.ci_economics.ports import CiEconomicsStoreUnavailable
from ci_coordinator.config_control import RepositoryScope
from ci_coordinator.config_control.contracts import ScopeAuthorizer
from ci_coordinator.operator_controls.auth import RepositoryAccessUnavailable


async def run_authorized[T](
    authorizer: ScopeAuthorizer,
    *,
    actor: str,
    scope: RepositoryScope,
    deadline_seconds: float,
    operation: Callable[[], Awaitable[T]],
) -> T | CiEconomicsReadForbidden | CiEconomicsReadUnavailable:
    """Authorize the scope and run one operation inside one deadline.

    Only a declared dependency failure, unknown authority or this deadline is unavailability.
    Every other error is a defect and must reach the caller unchanged.
    """
    if type(scope) is not RepositoryScope:
        raise TypeError("CI economics operation requires an exact repository scope")
    deadline = asyncio.timeout(deadline_seconds)
    try:
        async with deadline:
            allowed = await authorizer.allows_scope(actor=actor, scope=scope)
            if allowed is False:
                return CiEconomicsReadForbidden()
            if allowed is not True:
                return CiEconomicsReadUnavailable()
            return await operation()
    except (RepositoryAccessUnavailable, CiEconomicsStoreUnavailable):
        return CiEconomicsReadUnavailable()
    except TimeoutError:
        if not deadline.expired():
            raise
        return CiEconomicsReadUnavailable()

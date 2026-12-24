from typing import Literal

from ci_coordinator.app.ci_economics import CiEconomicsReadForbidden, CiEconomicsReadUnavailable


def declared_access_failure(
    result: object,
) -> tuple[Literal[403], Literal["forbidden"]] | tuple[Literal[503], Literal["unavailable"]]:
    """Classify a declared refusal; any other value is a defect, never unavailability."""
    if isinstance(result, CiEconomicsReadForbidden):
        return 403, "forbidden"
    if isinstance(result, CiEconomicsReadUnavailable):
        return 503, "unavailable"
    raise RuntimeError("CI economics use case returned an undeclared outcome")

"""Types for data that comes from, or goes to, JSON."""

from typing import Any

# A JSON object whose fields are not under our control, such as a ZwiftPower
# event. Turn it into a Pydantic model before using it in calculations.
type JsonObject = dict[str, Any]

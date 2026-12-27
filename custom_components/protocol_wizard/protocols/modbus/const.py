#------------------------------------------
#-- protocol modbus const.py protocol wizard
#------------------------------------------
"""Modbus-specific constants."""

CONF_REGISTERS = "registers"

TYPE_SIZES = {
    "uint16": 1,
    "int16": 1,
    "uint32": 2,
    "int32": 2,
    "float32": 2,
    "uint64": 4,
    "int64": 4,
}

REGISTER_TYPES = ("holding", "input", "coil", "discrete")

# Set on an entity whose register_type is "auto" once the type has been found,
# so the detection survives restarts and the entity keeps a stable identity.
CONF_DETECTED_REGISTER_TYPE = "detected_register_type"

# Modbus limits a single read to 125 registers
MAX_REGISTER_COUNT = 125


def register_count(entity: dict) -> int:
    """Number of registers (or bits) to read for an entity.

    Fixed-size types use TYPE_SIZES. Strings have no fixed size, so they use the
    entity's "size" field (number of 16-bit registers, 2 characters each).
    """
    data_type = str(entity.get("data_type", "uint16")).lower()
    if data_type == "string":
        try:
            size = int(entity.get("size") or 1)
        except (TypeError, ValueError):
            size = 1
        return max(1, min(MAX_REGISTER_COUNT, size))
    return TYPE_SIZES.get(data_type, 1)


def effective_register_type(entity: dict) -> str:
    """Register type to use for an entity, resolving a stored auto-detection."""
    register_type = str(entity.get("register_type") or "holding").lower()
    if register_type == "auto":
        return entity.get(CONF_DETECTED_REGISTER_TYPE) or "auto"
    return register_type


def swap_bytes(registers: list[int]) -> list[int]:
    """Swap the two bytes of every 16-bit register (little byte order)."""
    return [((int(r) & 0xFF) << 8) | ((int(r) >> 8) & 0xFF) for r in registers]


def reg_key(name: str) -> str:
    """Generate consistent key from register name."""
    return name.lower().strip().replace(" ", "_")

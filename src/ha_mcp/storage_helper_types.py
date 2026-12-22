"""Frozen storage helper types for installations without the component.

Only the no-component route imports this module. With either component entry,
the server reads the running Core's collections through helper_schemas.
"""

from typing import Literal, get_args

StorageHelperType = Literal[
    "input_button",
    "input_boolean",
    "input_select",
    "input_number",
    "input_text",
    "input_datetime",
    "counter",
    "timer",
    "schedule",
    "zone",
    "person",
    "tag",
]
SIMPLE_HELPER_TYPES: frozenset[str] = frozenset(get_args(StorageHelperType))

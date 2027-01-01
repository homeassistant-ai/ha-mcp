"""Which of Core's own LLM tools the installed Core has.

``search__get_related`` came with 2027.1, like the other tools these tests
call. Remove both marks once 2027.1 is released.
"""

import pytest
from homeassistant.components.search import llm as search_llm

SINCE_2027_1 = hasattr(search_llm, "GetRelatedTool")
since_2027_1 = pytest.mark.skipif(
    not SINCE_2027_1, reason="this Core has no search__get_related"
)
before_2027_1 = pytest.mark.skipif(
    SINCE_2027_1, reason="this Core has search__get_related"
)

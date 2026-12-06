# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Error-report delivery: lifecycle, rendering, throttling, and shipping.

Classification, predicates, and redaction live in
``tcbot.utils.errors`` below this layer; this package owns only the
report delivery in ``report`` and forwards no symbols.
"""

from __future__ import annotations

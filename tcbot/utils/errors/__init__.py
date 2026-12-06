# © Copyright 2024 - 2026 Transsion Core
# © Copyright 2024 - 2026 Dizzy
# © Copyright 2026 Ave Labs

"""Error taxonomy: Kurigram predicates, classification, and redaction.

Import each helper from its defining submodule (``exceptions``,
``classify``, or ``redaction``); this package forwards no symbols. The
taxonomy lives below every layer that consumes it (database, workers,
dispatch, and pipelines) so no lower layer imports upward.
"""

from __future__ import annotations

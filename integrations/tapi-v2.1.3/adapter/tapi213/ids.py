"""Identifiers the adapter derives for objects the twin does not have.

Connection end points, connections, the reverse lightpath of a bidirectional
service and the topology service are name-based UUIDs (RFC 9562 §5.5) of the
twin's own identifiers, so the same lightpath has the same connection
whenever it is read, by any adapter instance.
"""

from __future__ import annotations

import uuid

#: The namespace of every UUID the adapter derives.
NAMESPACE = uuid.UUID("6f1f3a52-9d43-5c55-8a7d-2b1c1f0e2133")


def derived_uuid(*parts: str) -> str:
    return str(uuid.uuid5(NAMESPACE, "/".join(parts)))

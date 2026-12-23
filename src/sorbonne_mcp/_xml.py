"""Parse untrusted XML (news feeds, the ECB rates) without ever expanding a declared entity."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from xml.parsers import expat


def _refuse(*_args: object) -> None:
    raise ET.ParseError("entity declaration")


def parse_xml(body: bytes) -> ET.Element:
    """Parse ``body``, refusing any document that declares an entity.

    A first expat pass refuses entity declarations whatever the document's encoding (a byte
    search for ``<!ENTITY`` misses UTF-16) and ignores the same text inside CDATA or comments.
    The C ElementTree parser does not expose its expat handlers, hence the separate pass.
    """
    scan = expat.ParserCreate()
    scan.EntityDeclHandler = _refuse
    try:
        scan.Parse(body, True)
    except expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from None
    return ET.fromstring(body)

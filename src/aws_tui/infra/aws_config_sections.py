"""Section names in the shared AWS config file, read the way botocore reads them.

botocore (``configloader.build_profile_map``) gives a section that starts with
``profile`` or ``sso-session`` to ``_parse_section``. That function splits the
header with :func:`shlex.split` and keeps the section only when the header
splits into exactly two parts. So ``[profile "dev team"]`` names ``dev team``,
a tab separates the parts as a space does, and ``[profile a b]`` names nothing.
``[default]`` is the default profile. Credentials-file sections are names as
written and do not go through this module.
"""

from __future__ import annotations

import shlex


def config_section_name(section: str, kind: str) -> str | None:
    """Return the name in a ``[<kind> <name>]`` header, or ``None`` if botocore skips it."""
    if not section.startswith(kind):
        return None
    try:
        parts = shlex.split(section)
    except ValueError:
        return None
    return parts[1] if len(parts) == 2 else None


def config_profile_name(section: str) -> str | None:
    """Return the profile a config-file section defines, or ``None`` if it is not a profile."""
    if section == "default":
        return section
    return config_section_name(section, "profile")


__all__ = ["config_profile_name", "config_section_name"]

"""Containment comparisons for paths already resolved by the filesystem."""
from pathlib import PureWindowsPath


def _comparable(path):
    if isinstance(path, PureWindowsPath):
        text=str(path)
        if text[:8].upper()=='\\\\?\\UNC\\':
            return PureWindowsPath('\\\\'+text[8:])
        if (text.startswith('\\\\?\\') and len(text)>6
                and text[4] in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ' and text[5:7]==':\\'):
            return PureWindowsPath(text[4:])
    return path


def resolved_path_within(path, root):
    """Compare resolved locations without altering the actual I/O path.

    Windows may return the extended-length prefix for just one side when a
    missing child is created concurrently. Normalize that representation only;
    callers must still resolve junctions/symlinks first. Root itself, unresolved
    traversal, sibling directories and different drives remain outside.
    """
    path,root=_comparable(path),_comparable(root)
    return bool(path.is_absolute() and root.is_absolute() and '..' not in path.parts
                and '..' not in root.parts and root in path.parents)

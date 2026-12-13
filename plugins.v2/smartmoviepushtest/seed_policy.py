"""Minimum tracker seeder policy for newly selected torrents."""


def enough_seeders(torrent, minimum: int) -> bool:
    """Unknown/invalid seeder counts do not satisfy a positive minimum."""
    if minimum <= 0:
        return True
    try:
        count = int(getattr(torrent, "seeders", None))
    except (TypeError, ValueError, OverflowError):
        return False
    return count >= minimum

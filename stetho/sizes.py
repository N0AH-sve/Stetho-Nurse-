"""Sizes as short texts, in binary units."""

from stetho.i18n import Translator

_DECIMALS_BELOW = 10  # one decimal below this value
_UNITS = (("tib", 1024**4), ("gib", 1024**3), ("mib", 1024**2), ("kib", 1024))


def size_text(size: int, translator: Translator) -> str:
    """The largest unit, with one decimal below 10, rounded down. A negative size counts as 0."""
    size = max(size, 0)
    for unit, factor in _UNITS:
        if size >= factor:
            tenths = size * 10 // factor
            whole, tenth = divmod(tenths, 10)
            if whole >= _DECIMALS_BELOW:
                value = str(whole)
            else:
                value = f"{whole}{translator.text('size.decimal_mark')}{tenth}"
            return translator.text(f"size.{unit}", value=value)
    return translator.text("size.bytes", value=str(size))

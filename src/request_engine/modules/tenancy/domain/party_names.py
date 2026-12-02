"""Does a name somebody said fit a Party's recorded display name? (pure, accent-blind)."""

import unicodedata


def fold_name(value: str) -> tuple[str, ...]:
    decomposed = unicodedata.normalize("NFD", value)
    plain = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return tuple(word for word in plain.casefold().split() if word)


def name_fits(said: str, recorded: str) -> bool:
    """The said words all inside the record («valentina pérez» ↔ «Valentina Pérez Gómez»),
    or the record inside the said name with the same first word («Ana» ↔ «Ana Pérez»)."""

    wanted, have = fold_name(said), fold_name(recorded)
    if not wanted or not have:
        return False
    if all(word in have for word in wanted):
        return True
    return have[0] == wanted[0] and all(word in wanted for word in have)

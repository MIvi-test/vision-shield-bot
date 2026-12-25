"""One bijection per ID domain, scoped to a single scenario."""


class Bindings:
    def __init__(self) -> None:
        self.forward = {}
        self.reverse = {}

    def bind(self, domain: str, recorded: int | str, actual: int | str) -> bool:
        if type(recorded) is not type(actual):
            return False
        if isinstance(recorded, int):
            if (
                not isinstance(actual, int)
                or actual == 0
                or (actual < 0) != (recorded < 0)
            ):
                return False
            if domain == "chat" and recorded > 0:
                domain = "user"  # The dialog chat ID is the recipient's user ID.
        elif not str(actual).strip():
            return False
        if self.forward.get((domain, recorded), actual) != actual:
            return False
        if self.reverse.get((domain, actual), recorded) != recorded:
            return False
        self.forward[domain, recorded] = actual
        self.reverse[domain, actual] = recorded
        return True

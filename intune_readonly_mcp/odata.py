import re
from typing import Any

TOKEN = re.compile(
    r"\s*(?:(?P<text>'(?:[^']|'')*')|(?P<guid>[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
    r"|(?P<date>\d{4}-\d\d-\d\dT[\d:.]+Z)|(?P<name>[@$A-Za-z_][\w.@$/-]*)|(?P<mark>[():,]))"
)
COMPARE = {
    "eq": lambda left, right: left == right,
    "ge": lambda left, right: left is not None and left >= right,
}
TEXT_FUNCTIONS = {
    "contains": lambda value, part: part in value,
    "startswith": str.startswith,
    "endswith": str.endswith,
}


def matches(filter: str, record: dict) -> bool:
    return _Filter(filter).evaluate({"": record})


def field(record: Any, path: str) -> Any:
    for part in path.split("/"):
        record = record.get(part) if isinstance(record, dict) else None
    return record


class _Filter:
    def __init__(self, filter: str):
        self._tokens = []
        position = 0
        filter = filter.strip()
        while position < len(filter):
            token = TOKEN.match(filter, position)
            if not token:
                raise ValueError(f"Unsupported filter: {filter[position:]}")
            self._tokens.append((token.lastgroup, token[token.lastgroup]))
            position = token.end()
        self._tokens.append(("end", ""))
        self._position = 0

    def evaluate(self, scope: dict[str, Any]) -> bool:
        self._scope = scope
        result = self._either()
        self._expect("")
        return bool(result)

    def _peek(self) -> str:
        return self._tokens[self._position][1]

    def _next(self) -> tuple[str, str]:
        token = self._tokens[self._position]
        self._position += 1
        return token

    def _expect(self, value: str) -> None:
        kind, found = self._next()
        if found != value:
            raise ValueError(f"Unsupported filter near '{found}', expected '{value}'")

    def _either(self) -> Any:
        result = self._both()
        while self._peek() == "or":
            self._next()
            other = self._both()
            result = result or other
        return result

    def _both(self) -> Any:
        result = self._comparison()
        while self._peek() == "and":
            self._next()
            other = self._comparison()
            result = result and other
        return result

    def _comparison(self) -> Any:
        left = self._value()
        if self._peek() in COMPARE:
            compare = COMPARE[self._next()[1]]
            return compare(left, self._value())
        return left

    def _value(self) -> Any:
        kind, value = self._next()
        if value == "(":
            result = self._either()
            self._expect(")")
            return result
        if kind == "text":
            return value[1:-1].replace("''", "'").casefold()
        if kind in ("guid", "date"):
            return value.casefold()
        if kind == "name":
            return self._name(value)
        raise ValueError(f"Unsupported filter near '{value}'")

    def _name(self, name: str) -> Any:
        if name in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[name]
        if self._peek() != "(":
            return self._field(name)
        self._next()
        function = name.rsplit("/", 1)[-1].casefold()
        if function == "any":
            return self._any(name.rsplit("/", 1)[0])
        if function == "not":
            result = not self._either()
        elif function == "tolower":
            result = self._value()
        elif function == "isof":
            result = (self._scope[""].get("@odata.type") or "").casefold() == "#" + self._value()
        elif function in TEXT_FUNCTIONS:
            subject = self._value()
            self._expect(",")
            result = TEXT_FUNCTIONS[function](subject or "", self._value())
        else:
            raise ValueError(f"Unsupported filter function '{name}'")
        self._expect(")")
        return result

    def _any(self, collection: str) -> bool:
        items = field(self._scope[""], collection) or []
        variable = self._next()[1]
        self._expect(":")
        start = self._position
        found = False
        for item in items or [None]:
            self._position = start
            self._scope[variable] = item
            result = self._either()
            found = found or (bool(items) and bool(result))
        del self._scope[variable]
        self._expect(")")
        return found

    def _field(self, name: str) -> Any:
        variable, _, rest = name.partition("/")
        if variable in self._scope:
            value = field(self._scope[variable], rest) if rest else self._scope[variable]
        else:
            value = field(self._scope[""], name)
        return value.casefold() if isinstance(value, str) else value

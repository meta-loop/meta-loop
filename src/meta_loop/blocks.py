"""Prompts in, answer blocks out. Model output is data: fenced on the way in, checked on the way out."""
import json
import re
import secrets

from .bridge import ROOT


class Malformed(Exception):
    """The answer cannot be used. The text says exactly why, for the model that gets a second try."""


def fill(template: str, **values: str) -> str:
    """One pass, so a value that looks like a placeholder stays text. Missing and unknown names are errors."""
    text = (ROOT / "prompts" / f"{template}.md").read_text(encoding="utf-8")
    values["fence"] = f"{'=' * 8} {secrets.token_hex(16)} {'=' * 8}"
    if unknown := set(values) - set(re.findall(r"\{\{(\w+)\}\}", text)):
        raise KeyError(f"{template} has no {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m[1]], text)


def parse(text: str, *names: str) -> dict:
    """Every named block exactly once, each marker alone on its line."""
    out = {}
    for name in names:
        for marker in (name, f"END_{name}"):
            n = len(re.findall(rf"^<<<{marker}>>>[ \t\r]*$", text, re.M))
            if n != 1:
                raise Malformed(f"the line <<<{marker}>>> appears {n} times, expected exactly once")
        found = re.search(rf"^<<<{name}>>>[ \t\r]*\n(.*?)\n?^<<<END_{name}>>>", text, re.M | re.S)
        if not found:
            raise Malformed(f"<<<END_{name}>>> comes before <<<{name}>>>")
        out[name] = found[1].strip("\n")
    return out


def as_json(found: dict, name: str) -> dict:
    body = re.sub(r"\A\s*```(?:json)?\s*\n(.*)\n\s*```\s*\Z", r"\1", found[name], flags=re.S)
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise Malformed(f"{name} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise Malformed(f"{name} must be a JSON object")
    return data

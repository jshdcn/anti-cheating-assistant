"""Small RFC 9309 robots.txt parser using only the standard library."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_AGENT_RULE_PAIRS = 500_000


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    parts = [re.escape(part) for part in body.split("*")]
    regex = ".*".join(parts)
    if anchored:
        regex += "$"
    return re.compile(regex)


class RobotsRules:
    def __init__(self, groups: list[_Group]):
        self.groups = groups

    @classmethod
    def parse(cls, text: str) -> "RobotsRules":
        groups: list[_Group] = []
        current = _Group()
        seen_rule = False
        pairs = 0

        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower()
            value = value.strip()
            if key in ("user-agent", "useragent", "user agent"):
                if seen_rule:
                    groups.append(current)
                    current = _Group()
                    seen_rule = False
                if value:
                    current.agents.append(value.lower())
                    pairs += 2 if "*" in value else 1
                if pairs > MAX_AGENT_RULE_PAIRS:
                    raise ValueError("robots.txt is too complex to evaluate")
            elif key in (
                "allow",
                "disallow",
                "dissallow",
                "dissalow",
                "disalow",
                "diasllow",
                "disallaw",
            ):
                if not current.agents:
                    continue
                seen_rule = True
                allow = key == "allow"
                # An empty Disallow means "allow everything"; an empty Allow
                # has no effect.
                if value:
                    current.rules.append((allow, value))
                    pairs += len(current.agents) * (2 if "$" not in value else 4)
                if pairs > MAX_AGENT_RULE_PAIRS:
                    raise ValueError("robots.txt is too complex to evaluate")
        if current.agents:
            groups.append(current)
        return cls(groups)

    def _matching_groups(self, user_agent: str) -> list[_Group]:
        ua = user_agent.lower()
        matched: list[tuple[int, _Group]] = []
        wildcard: list[_Group] = []
        for group in self.groups:
            best = 0
            has_wildcard = False
            for agent in group.agents:
                if agent == "*":
                    has_wildcard = True
                    continue
                token = agent.strip()
                # Protego and common crawlers match a product token contained
                # in the User-Agent string, case-insensitively.
                if token and token in ua:
                    best = max(best, len(token))
            if has_wildcard:
                wildcard.append(group)
            if best:
                matched.append((best, group))
        if matched:
            longest = max(length for length, _ in matched)
            return [group for length, group in matched if length == longest]
        return wildcard

    def can_fetch(self, url: str, user_agent: str) -> bool:
        parsed = urlsplit(url)
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        groups = self._matching_groups(user_agent)
        if not groups:
            return True
        best_len = -1
        best_allow = True
        for group in groups:
            for allow, pattern in group.rules:
                try:
                    regex = _pattern_regex(pattern)
                except re.error:
                    continue
                if regex.match(target):
                    # RFC 9309: the longest matching rule wins; Allow wins ties.
                    if len(pattern) > best_len or (
                        len(pattern) == best_len and allow
                    ):
                        best_len = len(pattern)
                        best_allow = allow
        return best_allow


def parse_robots_txt(text: str) -> RobotsRules:
    return RobotsRules.parse(text)

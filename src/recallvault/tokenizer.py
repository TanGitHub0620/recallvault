"""Deterministic technical tokens and Chinese bigrams, without a dictionary.

FTS syntax is generated only from quoted tokens. User punctuation is never
interpreted as MATCH syntax, even for reserved words such as OR or NEAR.
"""

from __future__ import annotations

import re

_CJK = r"\u3400-\u4dbf\u4e00-\u9fff"
_PARTS = re.compile(rf"[{_CJK}]+|[A-Za-z0-9_]+(?:[./\\:@+\-][A-Za-z0-9_]+)*")
_CHINESE = re.compile(rf"^[{_CJK}]+$")
STOP_WORDS = set("的 了 在 是 我 有 和 就 不 人 都 一 上 也 很 到 说 要 去 你 会 着 没有 看 好 自己 这 怎么 之前 如何 什么 可以 吗 呢 啊 过 把 被 给 问题 请 请问 一下 帮我 这个 那个 我们 他们 进行 对于 已经 需要".split())
_STOP_PATTERN = re.compile("|".join(sorted(STOP_WORDS, key=lambda word: (-len(word), word))))


def _tokens(text: str, *, index: bool = False) -> tuple[list[str], list[str]]:
    primary: list[str] = []
    extra: list[str] = []
    for match in _PARTS.finditer(text):
        token = match[0]
        if _CHINESE.fullmatch(token):
            # Split at stop words before making bigrams, avoiding bridges such
            # as 我之/前在 in conversational questions.
            for run in _STOP_PATTERN.split(token):
                if len(run) >= 2:
                    primary.extend(run[i:i + 2] for i in range(len(run) - 1))
                elif run:
                    primary.append(run)
                if index or len(text.strip()) <= 2:
                    extra.extend(character for character in run if character not in STOP_WORDS)
        else:
            primary.append(token.casefold())
            extra.extend(part.casefold() for part in re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+", token))
            extra.extend(part.casefold() for part in re.split(r"[./\\:@+\-_]+", token) if part)
    primary = list(dict.fromkeys(primary))
    extra = [item for item in dict.fromkeys(extra) if item not in primary and item not in STOP_WORDS]
    return primary, extra


def tokenize_for_index(text: str) -> str:
    primary, extra = _tokens(text, index=True)
    if not primary and len(text.strip()) == 1 and _CHINESE.fullmatch(text.strip()):
        primary = [text.strip()]
    return " ".join([*primary, *extra])


def build_fts_query(query: str) -> tuple[str, list[str], list[str]]:
    core, extra = _tokens(query)
    # Bound expression size and the cost of deliberately huge input queries.
    core, extra = core[:64], extra[:32]
    if not core and query.strip() in STOP_WORDS and len(query.strip()) == 1:
        core = [query.strip()]
    tokens = list(dict.fromkeys([*core, *extra]))
    expression = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
    return expression, core, extra

"""Which postings come from the same employer, and how to spread a ranked list of postings across employers.
Pure functions, no I/O.

Owner (2026-12-04): applying again and again to the same company makes no sense, even for another role. A group and
its divisions are one employer here: a name whose words open another name is the same employer ("Exemple" and
"Exemple Défense et Espace"), two names that merely share a word are not ("Exemple Nord" and "Exemple Sud").
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from typing import Any, Callable, Iterable, Sequence, TypeVar

from jobhunt.dedupe import normalize_company

T = TypeVar("T")


@lru_cache(maxsize=8192)
def _words(company: str | None) -> tuple[str, ...]:
    return tuple(normalize_company(company).split())


def _related(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if not a or not b:
        return False  # a posting without a company name is nobody's sibling
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return long_[:len(short)] == short


def same_employer(a: str | None, b: str | None) -> bool:
    return _related(_words(a), _words(b))


class EmployerCounts:
    """How many times each employer was counted; `count` adds up an employer with its group and its divisions."""

    def __init__(self, companies: Iterable[str | None] = ()) -> None:
        self._counts: Counter[tuple[str, ...]] = Counter()
        for company in companies:
            self.add(company)

    def add(self, company: str | None) -> None:
        words = _words(company)
        if words:
            self._counts[words] += 1

    def count(self, company: str | None) -> int:
        words = _words(company)
        return sum(n for other, n in self._counts.items() if _related(words, other))


def spread(jobs: Sequence[T], taken: Callable[[T], int], *, cap: int | None = None,
           company: Callable[[Any], str | None] = lambda job: job.company) -> tuple[list[T], list[T]]:
    """(kept, held) for `jobs` given best first. `taken(job)` = what its employer already has (applications sent, postings
    ready to be sent). `held`: the jobs of the employers that already have `cap` or more (none without a cap). `kept` goes
    round by round: a job's round is `taken` plus the number of its employer's jobs ahead of it in `jobs`, so every
    employer gets a first turn before any employer gets a second one; inside a round the given order (best first) stays."""
    kept: list[tuple[int, int, T]] = []
    held: list[T] = []
    ahead = EmployerCounts()
    for position, job in enumerate(jobs):
        already = taken(job)
        if cap is not None and already >= cap:
            held.append(job)
            continue
        name = company(job)
        kept.append((already + ahead.count(name), position, job))
        ahead.add(name)
    kept.sort(key=lambda entry: entry[:2])
    return [job for _, _, job in kept], held

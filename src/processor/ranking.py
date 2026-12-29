"""Ranking shared by stage results and GC standings."""

from collections.abc import Callable

from src.models.result import StageResult
from src.models.standings import GCStanding


def rank_by_time[T: (StageResult, GCStanding)](
    items: list[T], time_of: Callable[[T], int]
) -> list[T]:
    """
    Sort by time, and set each item's position and gap to the leader.

    Equal times share a position, and the next position is skipped (1, 2, 2, 4).
    Returns copies: the same result can be ranked in more than one table, for
    example in Group A and among the women.
    """
    ranked: list[T] = []
    for index, item in enumerate(sorted(items, key=time_of)):
        time = time_of(item)
        tied = bool(ranked) and time == time_of(ranked[-1])
        ranked.append(
            item.model_copy(
                update={
                    "position": ranked[-1].position if tied else index + 1,
                    "gap_to_leader": time - time_of(ranked[0]) if ranked else 0,
                }
            )
        )
    return ranked

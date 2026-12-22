"""The job store's compare-and-set script, for in-memory Redis test doubles.

RedisJobStore.replace_job runs one Lua script that swaps a job record if it
is unchanged and, in the same step, adds the job to the retry index (a sorted
set) or removes it from there. Test doubles call ``compare_and_set`` from
their ``eval`` to get the same semantics without a Redis server.
"""

from typing import Any


def compare_and_set(
    data: dict[str, str],
    zsets: dict[str, dict[str, float]],
    numkeys: int,
    args: tuple[Any, ...],
) -> int:
    keys, argv = args[:numkeys], args[numkeys:]
    key, expected, new = keys[0], argv[0], argv[1]
    if key not in data:
        return -1
    if data[key] != expected:
        return 0
    data[key] = new
    if numkeys > 1:
        index = zsets.setdefault(keys[1], {})
        member, score = argv[2], argv[3]
        if score == "":
            index.pop(member, None)
        else:
            index[member] = float(score)
    return 1


def range_by_score(
    zsets: dict[str, dict[str, float]], key: str, until: float, limit: int
) -> list[str]:
    members = sorted(
        (score, member)
        for member, score in zsets.get(key, {}).items()
        if score <= until
    )
    return [member for _, member in members[:limit]]

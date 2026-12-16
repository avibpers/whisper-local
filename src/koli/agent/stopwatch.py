# agent/stopwatch.py
# Times the stages of one AI action (route, ai, look, act, check) so the log and
# the chat can say where the seconds went. One Stopwatch per request: stages add
# up when they repeat, and `line()` writes the whole request as one sentence.

import time
from contextlib import contextmanager
from typing import Callable, Dict

# The stages, in the order the line lists them.
STAGES = ('route', 'ai', 'look', 'act', 'check')
# A stage shorter than this rounds to 0.0 s: not worth a word in the line.
SHOWN_FROM_S = 0.05


class Stopwatch:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.started = clock()
        self.seconds: Dict[str, float] = {name: 0.0 for name in STAGES}

    # Time spent inside the `with` block counts for the stage, even when it raises.
    @contextmanager
    def stage(self, name: str):
        began = self.clock()
        try:
            yield
        finally:
            self.add(name, self.clock() - began)

    # Seconds measured elsewhere (a step the caller timed itself).
    def add(self, name: str, seconds: float) -> None:
        if name not in self.seconds:
            raise ValueError(f"Unknown stage: {name}")
        self.seconds[name] += seconds

    # "AI action timing: plan · ai 3.4s · act 1.5s · total 5.0s": the speed the
    # request ran at, the stages that took time, and the whole from creation.
    def line(self, speed: str) -> str:
        parts = [speed] + [f"{name} {self.seconds[name]:.1f}s" for name in STAGES
                           if self.seconds[name] >= SHOWN_FROM_S]
        parts.append(f"total {self.clock() - self.started:.1f}s")
        return 'AI action timing: ' + ' · '.join(parts)

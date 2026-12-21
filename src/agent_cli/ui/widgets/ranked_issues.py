from dataclasses import dataclass

from rich.table import Table
from rich.text import Text


@dataclass(frozen=True)
class RankedIssue:
    title: str
    score: float
    status: str


class RankedIssuesWidget:
    def __init__(self) -> None:
        self.items: list[RankedIssue] = []

    def set_items(self, items: list[RankedIssue]) -> None:
        self.items = sorted(items, key=lambda item: item.score, reverse=True)

    def render(self) -> Table:
        table = Table(title="Ranked issues")
        table.add_column("#", justify="right", style="agent.muted")
        table.add_column("Issue", style="agent.info")
        table.add_column("Score", justify="right", style="agent.accent")
        table.add_column("Status", style="agent.muted")
        if not self.items:
            table.add_row("-", Text("No issue data yet.", style="agent.muted"), "-", "-")
            return table
        for rank, item in enumerate(self.items, start=1):
            table.add_row(str(rank), item.title, f"{item.score:.2f}", item.status)
        return table

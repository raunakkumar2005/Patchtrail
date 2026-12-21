from dataclasses import dataclass

from rich.text import Text
from rich.tree import Tree


@dataclass
class PlanItem:
    item_id: int
    description: str
    done: bool = False


class PlanWidget:
    def __init__(self) -> None:
        self.items: list[PlanItem] = []

    def add(self, description: str) -> PlanItem:
        if not description.strip():
            raise ValueError("A plan item cannot be empty.")
        item = PlanItem(len(self.items) + 1, description.strip())
        self.items.append(item)
        return item

    def complete(self, item_id: int) -> PlanItem:
        item = next((entry for entry in self.items if entry.item_id == item_id), None)
        if item is None:
            raise ValueError(f"Plan item {item_id} does not exist.")
        item.done = True
        return item

    def render(self) -> Tree:
        tree = Tree(Text("Plan", style="bold agent.accent"))
        if not self.items:
            tree.add(Text("No plan items. Use /plan add <task>.", style="agent.muted"))
            return tree
        for item in self.items:
            checkbox = "[x]" if item.done else "[ ]"
            style = "agent.success" if item.done else "agent.info"
            tree.add(Text(f"{checkbox} {item.item_id}. {item.description}", style=style))
        return tree

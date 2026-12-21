import os
from pkg import helper


class Runner:
    def execute(self) -> int:
        return helper()


async def main() -> int:
    return Runner().execute()

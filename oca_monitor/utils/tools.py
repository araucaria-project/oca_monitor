import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Any


async def run_in_thread_executor(*args, func: Callable) -> Any:
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor() as pool:
        result = await loop.run_in_executor(
            pool, func, *args
        )
    return result

import asyncio
import sys

import uvicorn

if __name__ == '__main__':
    config = uvicorn.Config(
        'contract_analyzer_enterprise.app:app',
        host='127.0.0.1',
        port=8000,
    )
    if sys.platform == 'win32':
        asyncio.run(
            uvicorn.Server(config).serve(),
            loop_factory=asyncio.SelectorEventLoop,
        )
    else:
        uvicorn.Server(config).run()

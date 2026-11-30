# UManaged Agents Python SDK

Python 3.11+ SDK for Managed Agents. Distribution: `umanaged-agents-py`; import: `umanaged_agents`.

```bash
pip install umanaged-agents-py
# Install this source checkout:
pip install .
```

```python
import os
from umanaged_agents import Client

client = Client(
    base_url=os.environ["MANAGED_AGENTS_API_URL"],
    api_key=os.environ["MANAGED_AGENTS_API_KEY"],
)
models = client.models.list()
```

Use the API root URL without `/v1` or `/console`. The SDK includes typed API models, pagination, SSE events, file uploads and Turn helpers. No API key is included. Supply credentials through the environment or constructor; never commit credentials.

## Development

The package source was generated with OpenAPI Generator 7.27.0 and includes hand-written convenience helpers. Source version: 0.1.0a9. Existing PyPI versions remain unchanged until a separate release.

```bash
python -m venv .venv
.venv/bin/python -m pip install build==1.3.0 twine==6.2.0
.venv/bin/python -m build
.venv/bin/python -m twine check dist/*
```

Install the built wheel in a clean virtual environment and run `python -I -m unittest discover -s /absolute/path/to/tests -p 'test_*.py' -v` outside this checkout. Tests use local fixtures and do not require a paid service key.

## Publishing

See [PUBLISHING.md](PUBLISHING.md). Publishing is manual and is disabled by default in the workflow.

## License status

The upstream package declares Proprietary. This repository does not grant an open-source license; an authorized license decision is required before describing it as open-source.

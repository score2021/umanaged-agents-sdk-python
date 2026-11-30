# Publishing

Repository: `score2021/umanaged-agents-sdk-python`.
Package: `umanaged-agents-py`; import: `umanaged_agents`; source version: `0.1.0a9`.

Set the GitHub repository Actions secret `PYPI_API_TOKEN` with permission for the target PyPI project. Do not put tokens in source, issue descriptions, commands or logs.

Open Actions → Build and publish Python SDK → Run workflow. Set the exact expected version and leave `publish=false` for a build-only run. Only a separately authorized run with `publish=true` uploads to public PyPI. Verify that the version is unused before publishing. Never overwrite an existing release.

The build and publishing jobs are separated. Only the publishing step receives the token. Artifacts include the wheel, source distribution and SHA256 checksums. Publishing does not run automatically on pushes.

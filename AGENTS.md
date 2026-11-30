# SDK repository rules

所有 SDK 发布源码通过固定版本的 OpenAPI Generator、配置及受控模板生成；禁止生成后手工修改，不再逐接口维护重复代码。

This repository is generated from `modelverse2/amanager` (GitLab).
Change `sdk/openapi.json`, `sdk/codegen/v2/` or the generator in that repository,
then run `scripts/sdk/generate-openapi.sh`. Do not edit generated SDK files here.
`SOURCE-MANIFEST.json` records every generated file and the generator inputs.
A checksum is a drift check; CI in the source repository also regenerates twice.

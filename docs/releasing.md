# GitHub 发布流程

## 构建和核对

从准备发布的提交构建 wheel 和源码包。工作目录为仓库根目录。

```sh
python -m pip install -e ".[test]" build twine
python -m pytest -q
python -m build
python -m twine check --strict dist/*
```

- 确认 `pyproject.toml`、[版本记录](../CHANGELOG.md) 与 Release 标题的版本一致。
- 在干净的虚拟环境安装 wheel，运行 `phone-automation --schema`。核对 wheel 包含 `package-query.dex` 和 `bound-input.apk`。
- 在 GitHub Actions 检查 Windows／Python 3.12 和 Ubuntu／Python 3.10 的离线测试与构建结果。
- 对 wheel 与源码包生成 SHA-256 校验文件。Linux 可在 `dist` 中运行 `sha256sum *.whl *.tar.gz > SHA256SUMS.txt`，Windows 可用 `Get-FileHash -Algorithm SHA256`。
- 在 GitHub Release 草稿选择已核对的提交，填入[版本说明](release-notes/v0.2.0.md)，附上 wheel、源码包和校验文件。

## 转为公开发布时

- 由维护者确认项目许可和公开范围。需要开放源码许可时，将选定条款加入 `LICENSE`。
- 公开前检查分支、标签和可见的 Git 历史。初始私有提交中的实机 JSON 含设备序列号，当前版记录已脱敏。对外快照应从已脱敏的版本生成。
- 从外部访问视角校验 README、Release 附件和截图链接，确认克隆和安装命令。
- 正式发布后可使用[发布文案](launch-copy.md)制作平台内容。

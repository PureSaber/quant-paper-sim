# 更换模拟账户环境前后怎样核对

在独立的模拟盘环境中运行 `quant-paper doctor`。它只对比实际导入版本和账本要求，退出码 2 表示不匹配。保持原账户及锁定环境，不要用新版本重写旧账本。

已备份的测试账户可以做以下只读对照。先用原环境运行新版检查工具。选择一个尚不存在的文件保存核验回执，文件含账户摘要，请保存在本机。新环境必须仍符合精确版本约束。

```powershell
if (Test-Path ./before.json) { throw '请选择新回执文件名' }
$receipt = quant-paper verify --config configs/default.yaml
if ($LASTEXITCODE -ne 0) { throw '原环境核验失败' }
$receipt | Set-Content -Encoding utf8 ./before.json
```

在待核验环境使用同一份未改变的账本运行 `quant-paper verify --config configs/default.yaml --baseline before.json`。两次回放都必须完整、没有待提交记录。程序核对原始日志文件摘要，再比较回放产生的净值与现金序列、持仓文件和成交文件摘要。差异会列出对应文件。遇到差异先保留原件并核查输入。

baseline_match 仅验证上述输出，同一日志下的结果一致不能证明环境可以跨版本迁移。

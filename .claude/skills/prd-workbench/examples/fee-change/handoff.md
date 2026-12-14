# 交接：商户结算预览费率变更（离线合成案例）

**收到的是待应用差异，不是新版 PRD。** 文件模式；[PRD.md](PRD.md) 是本练习唯一可编辑正文，仍写 1.5%。没有已发布版本，没有 Web 项目。不要把此目录直接拿作真实项目的批准记录。

1. 阅读[需求与决定](requirements.md)：新交易改为 15%，不追溯重算。定位[意见及模拟决定](review.json)里的 `rate` 和 `acceptance`，核对原句、变更来源、模拟采纳范围。
2. [pending.diff](pending.diff) 只替换两行：规则句中的 `1.5%` → `15%`，100.00 元验收的 `1.50` → `15.00` 元。数值变化是业务变化，不是排版。
3. 人工句「人工锁定：历史流水保持原样，不做追溯重算。」不动；`history` 是上轮已拒的历史回算建议，不再提案。`effective-time` 没有决定，具体上线时刻/时区仍未知，没有悄悄设默认值。
4. 本包只有针对上述段落的合成产品/技术意见和历史商业记录，不是一次完整的四方审查；体验未审。没有评分类输入，也没有用户实验、节省时间、上线结果或其他真实用户效果。

复现：在仓库根目录执行以下命令。只读取示例，不应用补丁。先检查命令退出码，再比较结果。

```sh
ROOT="$PWD"; S="$ROOT/.claude/skills/prd-workbench"; EX="$S/examples/fee-change"
PY="$ROOT/.venv/bin/python"; export ENABLE_MOCK_LLM=true DATABASE_PATH=:memory:
"$PY" -IB "$S/scripts/workbench.py" base "$EX/PRD.md"
"$PY" -IB "$S/scripts/workbench.py" preview "$EX/PRD.md" "$EX/review.json" | cmp - "$EX/pending.diff"
"$PY" -B -m pytest --noconftest -p no:cacheprovider -q "$ROOT/backend/tests/test_prd_skill_files.py"
```

实测底稿 SHA-256 `0ed981e1b03dea78d32637a3fc7716ddf0b0ef256c19e7756b69c6c5f645e00a`，生成的补丁与附带文件逐字节相同（SHA-256 `dfb021e8273caa83adfd3a95509948f8ace0b0516c8a392de98bdc2b0865f335`）。回归测试还在临时副本插入人工新句：旧包必须报底稿冲突且没有 diff，不丢人工稿。撤回采纳则重算补丁，不能使用旧文件。下一位读者应先问运营边界时间，再由人选择是否应用；本例归档在应用之前。

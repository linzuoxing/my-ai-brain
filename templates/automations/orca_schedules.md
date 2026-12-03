# Orca 定时任务模板（仅 Orca 完整版需要）

> 纯记忆库模式（Windows 或未装 Orca 的同学）直接跳过本文件即可。
> 以下命令中的 `{{VAULT_ROOT}}`、`{{ORCA_BIN}}`、`{{ARCHIVE_HOUR}}` 等占位符，在运行 `setup.py` 后会自动替换成你的实际值，复制执行即可。

## 1. 每日睡眠期归档（必选）

默认每天 `{{ARCHIVE_TIME}}` 运行；如果笔记本合盖睡着错过，会在 600 分钟（10 小时）内开盖后自动补跑一次：

```sh
"{{ORCA_BIN}}" automations create \
  --name "清晨记忆归档" \
  --bot 归档 \
  --trigger "FREQ=DAILY;BYHOUR={{ARCHIVE_HOUR}};BYMINUTE={{ARCHIVE_MINUTE}}" \
  --timezone Asia/Shanghai \
  --missed-run-grace-minutes 600 \
  --runs-in new \
  --precheck '{{PYTHON}} "{{VAULT_ROOT}}/工具/build-index.py" --check-idle 90 --skip-if-archived; rc=$?; if [ "$rc" -eq 2 ] || [ "$rc" -eq 4 ]; then exit "$rc"; fi; exit 0' \
  --precheck-timeout 60 \
  --prompt "请严格读取并执行 {{VAULT_ROOT}}/规则/写入.md（清晨记忆归档：从「运行时机与门禁」开始，按规则文件从头到尾顺序执行；规则文件是唯一正本）。"
```

## 2. 每日系统管家早报 / 周日汇总（必选）

默认每天 `{{STEWARD_TIME}}` 巡检；周一到周六如果一切正常会零唤醒静默跳过，有异常或待办才说话，周日固定发一周汇总 + 周日三问：

```sh
"{{ORCA_BIN}}" automations create \
  --name "每日系统管家早报" \
  --bot 管家 \
  --trigger "FREQ=DAILY;BYHOUR={{STEWARD_HOUR}};BYMINUTE={{STEWARD_MINUTE}}" \
  --timezone Asia/Shanghai \
  --missed-run-grace-minutes 180 \
  --runs-in chat \
  --precheck '{{PYTHON}} "{{VAULT_ROOT}}/工具/governance.py" --root "{{VAULT_ROOT}}" check --exit-silent' \
  --precheck-timeout 30 \
  --prompt "请严格读取并执行 {{VAULT_ROOT}}/规则/管家.md（每日系统巡检、批复记账与早报，周日出一周汇总；规则文件是唯一正本）。"
```

## 3. 每月 1 号「找出我的问题」（可选）

如果你开启了这项功能，每月 1 号 `10:00` 由 `日常助手` 翻看上个月的完整记录与对话，直白指出你避而不谈但很重要的盲区：

```sh
"{{ORCA_BIN}}" automations create \
  --name "每月 1 号：找出我的问题" \
  --bot 日常助手 \
  --trigger "0 10 1 * *" \
  --timezone Asia/Shanghai \
  --missed-run-grace-minutes 4320 \
  --runs-in new \
  --prompt "请严格读取并执行 {{VAULT_ROOT}}/规则/对话.md 末尾「每月 1 号「找出我的问题」任务」一节（规则文件是唯一正本）。"
```

## 4. 第 30 天复盘（可选，一次性）

使用满 30 天时由 `管家` 自动汇总使用情况，并把“30 天后再议”选项拿出来和你逐条过一遍：

```sh
"{{ORCA_BIN}}" automations create \
  --name "第 30 天复盘（一次性）" \
  --bot 管家 \
  --once --by "{{DAY30_REVIEW_ISO}}" \
  --missed-run-grace-minutes 4320 \
  --prompt "请严格读取并执行 {{VAULT_ROOT}}/规则/管家.md 中「第 30 天复盘（一次性）」一节（规则文件是唯一正本）。"
```

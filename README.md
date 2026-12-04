# order-track-alert

外贸订单的物流自动追踪与异常预警。业务员不用每天挨个查单号，只看需要处理的异常单。

订单表（CSV，Excel 能直接打开和另存）→ 按运单号查物流 → 按规则判异常 → **同一异常只提醒一次** → 状态回写订单表 → 推送钉钉群 → 生成 HTML 看板。

- **只用 Python 3.9+ 标准库**，不用装依赖。
- **默认离线演示**：`mock` 查询源读 `sample/mock_tracking.json`，不调用任何接口。
- **真实查询**：内置 17TRACK 开放接口 v2.2 适配（自备 `TRACK17_TOKEN`，按官方文档字段编写，换成别的物流聚合接口只需另写一个 `query()`）。
- **钉钉**：自定义机器人 markdown 消息，支持“加签”安全设置。不加 `--send` 只生成消息文件，不往外发。

## 能发现哪些异常

| 规则 | 级别 | 默认阈值 |
|---|---|---|
| 发货后还没填运单号 | 中 | 2 天 |
| 发货后仍查不到轨迹（单号或承运商可能填错） | 中 | 3 天 |
| 轨迹停更 | 中 | 5 天，可按目的国单独设（美英 4 天、巴西 8 天……） |
| 轨迹出现扣关、退回、拒收等关键词 | 高 | 关键词可配 |
| 承运商标记异常、投递失败 | 高 | — |
| 到达自提点没取件（超期会退回） | 中 | 3 天 |
| 超过承诺到达日仍未签收 | 高 | — |
| 查询接口连续失败 | 低 | 连续 3 次才报，偶发抖动不刷屏 |

去重：同一单号、同一规则、同一物流状态只推一次；没解决的隔 `remind_hours`（默认 48 小时）再提醒一次，设 0 就只提醒一次；状态变了（比如从运输中变成派送中）算新情况。接口整批失败会退避重试 3 次，失败的单号保留上次状态，不当成物流异常。已签收的单不再查询，省接口额度。

## 快速开始

```bash
cp sample/orders.csv my_orders.csv
python track_alert.py my_orders.csv --today "2026-12-04 09:00"
# 输出：out/dashboard.html（看板）、out/dingtalk_message.md（要推送的消息），my_orders.csv 已回写状态（原文件备份为 .bak）
```

订单表至少要有 `订单号`、`运单号`、`发货日期` 三列；有 `客户`、`目的国`（两位国家代码）、`承运商`、`承诺到达日期`、`业务员` 会用上。工具会追加 `物流状态`、`最新轨迹`、`轨迹时间`、`运输天数`、`预警` 五列，原有列和顺序不动。

接真实接口并推送钉钉：

```bash
export TRACK17_TOKEN=你的17TRACK密钥
export DINGTALK_WEBHOOK="https://oapi.dingtalk.com/robot/send?access_token=..."
export DINGTALK_SECRET=SEC...          # 机器人开了“加签”才需要
python track_alert.py my_orders.csv --provider 17track --rules rules.example.json --send
```

## 定时运行

- **n8n**：Schedule Trigger（比如每天 9:00、15:00）→ Execute Command 节点执行上面的命令；需要把结果再接到别的节点时，读 `out/dingtalk_message.md` 即可。
- **Windows 任务计划程序 / Linux cron**：直接定时执行上面的命令。

## 测试

```bash
python -m unittest -v test_track_alert
```

## 不做什么

不替你登录任何承运商后台，不抓网页，只走正式开放接口；不保存客户以外的个人信息。

MIT License

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。

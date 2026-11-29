# 机会扫描模块设计计划（1.4.0）

## 目标
在 MirrorQuant 内新增“机会扫描”模块：定时拉取币安永续行情与账户数据，规则层算硬数字，AI 层综合判断，输出可执行/等待/观察/排除结论并在页面展示。第一版只提醒、不自动下单。

## 范围（第一版必须交付）
1. 数据层：币安公开接口拉 24 小时行情、15 分钟/1 小时/4 小时/1 日 K 线、资金费率、持仓量。标的池按 24 小时成交额取虚拟币前 5、美股合约前 10（分类口径参考现有机会扫描脚本：exchangeInfo 的 underlyingType/contractType 区分 EQUITY 与 COIN，取不到分类时用内置美股合约名单兜底）。
2. 规则层（确定性计算，AI 不得改数）：
   - 指标：EMA20/50/200、RSI14、MACD 柱、ATR14、Donchian20、量比（只用已收线）。
   - 方向：4 小时收线相对 EMA20/50 定多空偏向；1 小时收线确认（收上/收下关键位）。
   - 计划：触发价、止损（结构位与 ATR 地板取远者）、目标一（近端压力/支撑）、目标二（趋势位）、盈亏比、最坏亏损（按权益 1% 默认、强确认 2% 上限倒推名义金额）。
   - 分类：可开多、可开空、等做多触发、等做空触发、回踩观察、反抽观察、持有现有仓、排除。盈亏比低于 1.5 不得判可开。
   - 不做同簇上限硬拦截，只输出相关性提示字段（如同属半导体/币圈）。
   - 数据质量：历史价格跳变导致长周期均线失真的标的标记 suspect 并降级；资金费率绝对值过高降级；接口失败该标的排除并记录原因。
   - 账户上下文：读现有同步数据（权益、持仓、挂单），已持仓标的判“持有现有仓”并给出止损跟随提示，不给加仓结论。
3. AI 层：
   - 设置可配：服务地址（OpenAI 兼容）、模型名、密钥（用现有 CredentialVault 加密存，接口只回掩码）、开关、每轮最多分析品种数、超时。
   - 每轮把规则层结构化结果（候选与持仓）发给模型，要求返回结构化 JSON：方向、置信度、理由、失效条件、风险提示。校验失败或超时则降级为纯规则结果并标记 AI 不可用。
   - AI 不得修改触发/止损/目标/盈亏比等数字；校验器发现数字不一致直接丢弃该条 AI 判断。
4. 自我迭代（第一版做闭环骨架）：
   - 信号落库后跟踪 24 小时/72 小时结果：是否先到目标一、是否先触止损、最大浮盈/浮亏（用 15 分钟 K 线评估）。
   - 按统计生成候选经验规则（如某类信号胜率低、资金费率过高时多单表现差），规则默认候选状态；页面可启用/停用；启用规则注入 AI 提示词。系统不得自动改硬风控参数。
5. 调度：每小时 02 分自动跑一轮（1 小时收线后），页面可手动触发。出现可开信号时走现有通知通道发一条汇总，无可开不发。
6. 页面：新增“机会扫描”页：最新一轮时间、手动扫描按钮、信号卡片（分类、方向、触发、止损、目标一/二、盈亏比、建议金额、最坏亏损、置信度、规则理由、AI 判断、相关性提示）、历史轮次列表、经验规则列表（启用/停用）、AI 设置区（地址、模型、密钥、开关、测试连接）。
7. 接口：GET 最新扫描、GET 历史、POST 手动扫描、GET/PUT AI 设置、POST 测试连接、GET 经验规则、PUT 规则状态。全部走现有登录鉴权。

## 数据表（新增，create_all 自动建）
- opportunity_scans：id、created_at、trigger（scheduled/manual）、status、summary_json、error
- opportunity_signals：id、scan_id、symbol、asset_class、category、direction、price、trigger_price、stop_price、target1、target2、rr、suggested_notional、worst_loss、confidence、correlation_hint、system_json、ai_json、ai_status
- ai_settings：单行，enabled、base_url、model、api_key_encrypted、max_symbols、timeout_sec、updated_at
- experience_rules：id、text、status（candidate/active/retired）、evidence_json、created_at、updated_at
- signal_outcomes：id、signal_id、horizon_hours、outcome（target1_first/stop_first/neither）、mfe_pct、mae_pct、evaluated_at

## 约束
- 不自动下单、不改现有跟单逻辑、不动环境文件与任何密钥值。
- 版本升 1.4.0，三处同步：VERSION、backend/pyproject.toml、frontend/package.json。
- 新增后端测试覆盖：规则层分类与盈亏比、AI 输出校验、结果评估；前端构建通过。
- 失败要降级：行情接口失败、AI 超时都不能让扫描整体崩溃，错误落库并在页面可见。

## 验收
- 后端测试全绿、前端构建通过。
- 手动扫描能出一轮结果并落库，页面能看到信号卡片。
- AI 未配置时纯规则结果正常；配置后测试连接可用。

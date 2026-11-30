# paper-trading

纸面交易（模拟盘）五代理评估系统。**不下真单、不接任何密钥**，全程只用 OKX 公共行情接口。

- 标的：`WLD-USDT-SWAP` / `SOL-USDT-SWAP` / `XRP-USDT-SWAP`
- 周期：每 15 分钟一轮，对齐 15M K 线收盘
- 虚拟本金：100 USDT，单笔风险预算 2.00 USDT（2%）
- 运行方式：GitHub Actions 定时触发（`.github/workflows/paper.yml`）

## 目录

| 路径 | 作用 |
|---|---|
| `paper/engine.py` | 数据获取 + 指标计算 + 五代理投票引擎 |
| `paper/auto_run.py` | 单轮流程：预筛 → 五代理 → 模拟成交 → 持仓管理 → 写账本 |
| `paper/run_once.py` | 单次评估报告（人工看盘用，不写账本） |
| `paper/state.json` | 运行时状态：净值、持仓、成交、连败、冷静期 |
| `paper_ledger.md` | 账本：每轮否决记录、计划单、成交流水 |
| `requirements.txt` | pandas / numpy |

## 五代理

| 代理 | 职责 | 否决条件（摘要） |
|---|---|---|
| 一 趋势 | 4H EMA21/55/144 排列 + ADX14 | 无排列、ADX ≤ 22、价格不在 EMA21 顺势侧、1D 与 4H 冲突 |
| 二 结构 | 距反向结构位距离 + 扳机 K 线 | 未贴近结构位、无吞没/长影、量比不足、到第一结构位 R:R < 2.0 |
| 三 衍生品 | 资金费率 + 价格变动与 OI 变化的象限 | 费率异常、价量象限不匹配 |
| 四 风控 | 回撤、持仓数、冷静期、闪崩冷却、组合敞口 | 日回撤 > 8%、持仓 ≥ 3、组合敞口 > 净值 6.5%、冷静期内 |
| 五 交易 | 仓位、止损、止盈、取整 | 止损距离不在 [0.8, 2.2] ATR、结构位 R:R < 2.0、取整后风险偏离 > 25% |

通过规则：代理四必须通过，且五代理中至少 3 票通过。一轮最多开 1 笔。

## 本地运行

```bash
python -m pip install -r requirements.txt
npm install -g @okx_ai/okx-trade-cli

python paper/auto_run.py          # 跑一轮
python paper/run_once.py          # 只看评估报告，不记账
```

数据只走公共行情，**不需要任何 OKX API Key**。若本机存在 `~/.okx/config.toml`，程序会自动跳过 `--profile` 参数，不受影响。

## 运行纪律

- 参数冻结：跑满 14 天或平仓满 30 笔前不改任何参数，改了样本重新计数
- 同一根 15M 只处理一次，重复触发直接返回 `NOEVENT`
- 不补跑、不补开仓；漏掉的 K 线信号作废
- 到期自动生成 `paper/GRADUATION.md` 毕业报告

## 免责

仅供策略验证与方法论演练。纸面成交按 K 线高低点模拟，未计入滑点与部分成交，与真实撮合存在差异。

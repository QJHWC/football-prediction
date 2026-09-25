# 实现与边界

本项目为独立标准库实现，没有复制第三方源码，没有安装或执行GitHub项目代码、模型、二进制或定时任务。

## 来源与参考

- 官方数据：`https://webapi.sporttery.cn/gateway/lottery/getHistoryPageListV1.qry`，gameNo=85，分页保存原始JSON及获取收据。
- 官方规则/计算器：`https://m.lottery.gov.cn/mltsz/jsq/index.html`。仅使用前区35选5、后区12选2及每注基本2元；不实现奖级奖金。
- 备用数据：gudaoxuri/lottery_history，固定提交 `c69f68991644f9b68ff8e3613f1bcec42562c393` 的 data/dlt.json。上游500.com，不是独立官方证据；不能保证最新。
- LottoPilot `fb9f5535132b340db92885387f27a5f8e76afad0`：已查看候选和回测辅助代码，参考无放回、去重、滚动切片结构。其经验权重和仅检查目标期的防泄漏函数未复制。
- TYCP `0a6e1caa13943998441d51ae12b25f2ba3092511`：频次轮转、500.com抓取，仅参考行为；不复制无明确许可证的代码。
- x-lottery、tf-lottery、bonfy/lottery、IOI-LottoLab 未纳入运行依赖；首版不需要其UI、模型或自动优化。

## 数据契约

snapshot含rows、data_hash、fetched_at、quality。row含issue、date、front、back、evidence；evidence包含URL、原文及行哈希、获取时间、上游。原文和失败收据保留于sync运行目录。
同一期相同号码合并证据，冲突全部隔离；同年缺期记录为gap，不因假定每周必开奖而补造期号。日期顺序冲突隔离。此校验保证格式和已观察来源的一致性，不等于对所有来源真实性作独立认证。

generate保存inputs、result、manifest和当前脚本副本。SHA256是完整性摘要，不是防恶意篡改的签名。未知目标期保留null，后续需目标期官方身份与开奖时间证据才能认证严格前瞻记录。

## 算法

均匀分支使用Python Random.sample，区内均匀无放回；整注重复时重抽。加权分支用整数randrange(total_weight)按累计权重选取并移除选中号码。频数加1确保权重严格为正。
两种方法各自派生SHA256种子，不使用内置hash()；跨方法允许同票，标注而不强制重新抽样。固定Python版本以保护重放。

## 验收与回退

`python3 -B -m unittest discover -s tests -v`

测试使用合成历史及临时目录；网络在离线集成测试中禁止。真实sync与历史evaluate为独立显式命令。
移除Skill路由或不再调用即可关闭；不删除历史输出。足球目录和账本不需迁移。未来版本不得覆盖已冻结结果或把回顾性收益写成真实收益。

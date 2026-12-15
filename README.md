# AstrBot 小黑盒适配器

> 将小黑盒 @、评论回复、帖子上下文与主动浏览接入 AstrBot 原生会话、人格和 Agent 链路。

[![CI](https://github.com/674537331/astrbot_plugin_xiaoheihe_adapter/actions/workflows/ci.yml/badge.svg)](https://github.com/674537331/astrbot_plugin_xiaoheihe_adapter/actions/workflows/ci.yml)
[![CodeQL](https://github.com/674537331/astrbot_plugin_xiaoheihe_adapter/actions/workflows/codeql.yml/badge.svg)](https://github.com/674537331/astrbot_plugin_xiaoheihe_adapter/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

当前版本：**v1.4.0**

小黑盒的 @ 通知和评论回复会转换为 `AstrBotMessage`，通过 `commit_event()` 进入 AstrBot 原生会话，沿用已配置的人格、模型、记忆与工具权限。插件负责读取帖子和楼层、处理图片、生成待审核候选，并将最终回复发回对应的帖子或楼层。

## v1.4.0 更新重点

- 在「事件记录」展开单条回复，查看六个阶段的耗时。到「消耗统计」按账号和日期查看模型调用与 Token 用量。
- 审核前可预览最终正文。限流会保留编辑稿，发送结果未知时可只读核对评论。
- 临时 403 暂停到期后自动检查凭证。历史通知回填支持中断续传。

首次使用请从[安装](#安装)和[快速上手](#快速上手)开始。已有用户请先[备份数据并查看升级说明](#日志查看与升级)。完整版本历史见 [CHANGELOG.md](CHANGELOG.md)。

## 核心特性

- 在 AstrBot「机器人 → 新增适配器」添加 `xiaoheihe`，在「小黑盒管理」扫码登录、设置账号并查看轮询状态。
- 按帖子或根楼层共享讨论上下文，区分发言人、原帖作者和图片归属。压缩长楼层时保留当前消息与直接回复对象的原文。
- 同一原帖的相同识图请求可并发复用。主动帖子可保存 24 小时的视觉文字快照，不保存图片字节。
- 汇总 Agent 分段回复与流式结果，只提交一条最终评论。主动浏览支持模拟、人工审核和自动发送。
- SQLite 记录通知进度、发送状态和重试信息。「事件记录」与「消耗统计」共用无正文的耗时和用量数据，运行日志与诊断导出经过脱敏。

## 环境要求

- AstrBot `>=4.24.2,<5`。
- Python 3.12–3.14。
- 可访问小黑盒所需 HTTPS 域名。

CI 会持续验证最低支持版本 4.24.2、重点版本 4.26.2、4.29.4、4.30.2 和当前支持范围内的最新稳定 AstrBot。详细结论见 [兼容性说明](docs/compatibility.md)。

## 安装

在 AstrBot 插件市场或插件安装页使用下方仓库地址安装。

```text
https://github.com/674537331/astrbot_plugin_xiaoheihe_adapter
```

手动部署时，将仓库放入 AstrBot 插件目录，在插件根目录运行以下命令安装依赖。

```bash
python -m pip install -r requirements.txt
```

## 快速上手

首次配置建议保留模拟运行，先用一条新通知验证回复。确认目标帖子、楼层和正文无误后，再决定是否开启真实发评。

### 扫码登录

1. 打开「插件 → 小黑盒适配器 → 小黑盒管理」。
2. 进入「扫码登录」，选择账号档案。
3. 点击「生成二维码」，使用小黑盒客户端扫码并确认。
4. 点击「检查登录」，直到状态为 `success`。
5. 核对昵称、UID、登录时间和最近检查时间。

凭证保存在插件数据目录，不写入普通插件配置，也不会在诊断中导出完整 Cookie/Token。

### 创建适配器

进入「机器人 → 新增适配器」选择「小黑盒」，将 `profile_id` 设为扫码登录时使用的账号档案。

| 字段 | 用途 |
| --- | --- |
| `id` | AstrBot 平台实例 ID |
| `enable` | 是否启用实例 |
| `profile_id` | 绑定「小黑盒管理」中的账号档案 |

### 建立通知基线

首次成功轮询会分别记录 `mention` 和 `reply` 的最新 `message_id`。默认 `polling.initial_backfill_count` 为 `0`，只处理此后到达的新通知。开启历史回填后，中断的进度会在后续轮询继续，新到达的通知不占历史回填条数。

等日志里出现已启用通知类型对应的提示后，用另一个账号发送一条新的 @ 或回复，在「事件记录」检查生成结果。

```text
mention 通知历史基线已建立
reply 通知历史基线已建立
```

## 管理页与日常运维

| 想做什么 | 在「小黑盒管理」中的操作 |
| --- | --- |
| 定位慢回复 | 在「事件记录」按账号、状态、UID、帖子或时间筛选。展开记录查看排队、读帖、压缩、识图、主模型和发评耗时，以及失败分类、上次重试原因和用量。 |
| 查看模型消耗 | 在「消耗统计」选择账号和今天、近 7 天或近 30 天，查看处理次数、平均耗时、阶段分布、模型调用次数、图片复用率和 Token。 |
| 恢复轮询 | 在「状态总览 → 轮询与恢复」查看最近成功轮询时间和暂停期限。403 暂停 10 分钟，到期后先只读检查凭证，成功再恢复。也可在按钮可用时点击「检查并恢复」。401 需要重新扫码。 |
| 确认主动回复 | 在「主动审核」编辑正文，再核对弹窗里的实际发送模式、账号 UID、目标帖子和最终正文。模拟候选只能保存。 |

### 草稿重生成与未知发送核对

在「事件记录」展开目标事件，根据状态选择操作。

- **重新生成草稿**适用于原始正文仍在的模拟草稿（`draft`）、已模拟事件（`dry_run`）和处理失败事件（`dead_letter`）。下一轮轮询会重新检查权限并调用模型，主动任务仍受每日额度限制。新结果只保存为草稿，即使随后开启真实发送也不会发布。
- **核对评论**适用于发送状态未知（`send_unknown`）的事件。插件只读取近期评论，核对账号、目标楼层、正文和时间。匹配成功后标记为已发送，未匹配时保留未知状态。此操作不会补发。

### 统计口径说明

- **统计日期**按北京时间 00:00 划分，从升级后开始记录。主动生成额度仍在北京时间 08:00 重置，重试生成也占额度，浏览和本地过滤不计入。
- **耗时**按实际采集到的样本计算。部分阶段可以并行，各阶段平均值相加可能与总平均耗时不同。等待人工审核的时间不计入。
- **调用与用量**按 AstrBot 可见的主模型完整响应和实际发起的辅助模型请求计数。图片复用包括缓存命中和并发共享。输入 Token 包含缓存命中部分。仅累加服务商上报的用量，未上报时显示「—」，无法用这部分数据推算完整账单。

## 主动浏览来源

在「小黑盒管理 → 浏览来源」设置主动浏览范围。浏览来源和发评开关可以分别配置。

### 真实分区浏览（推荐）

点击「探测/刷新真实分区」，再点击「修改选择」。可按分区名称、所属分组或 `topic_id` 搜索，最多选择 20 个分区。探测只发起 GET 请求，不调用模型，也不会发帖、评论或修改账号。

插件并发读取已选分区，按帖子 ID 去重。部分分区读取失败时仍使用成功分区的内容，只有全部失败才会尝试推荐流。分区探测失败不会修改账号，具体接口和验证范围见[小黑盒 API 契约](docs/xiaoheihe-api-contract.md)。

### 兼容/回退推荐流分类

「兼容/回退推荐流分类」会在本地按主题和标签筛选 `/bbs/app/feeds` 返回的帖子。

- 未选择真实分区时直接使用推荐流分类。
- 已选择真实分区时该选项置灰，已保存的分类仅在本轮所有真实分区读取失败时启用。
- 可以多选分类，「全部」与其他分类互斥。

可选分类有 PC 游戏、手机游戏、主机游戏、盒友杂谈、盒友日常、数码科技、动漫二次元、影视娱乐、电竞赛事、游戏攻略、优惠资讯和独立游戏等。

## 主动回复安全模式

浏览来源决定从哪里找帖子。主动刷帖默认关闭，启用后默认模拟运行并要求审核。`proactive_feed` 下的两个开关决定新任务的处理方式。

| `dry_run` | `review_required` | 新任务的处理方式 |
| --- | --- | --- |
| `true` | `true` | 生成模拟候选，可编辑和保存，不能发布 |
| `true` | `false` | 生成并记录模拟结果，无需审核 |
| `false` | `true` | 生成待审核候选，预览并确认后真实发送 |
| `false` | `false` | 自动真实发评，请先确认账号和权限范围 |

**人工审核**分为预览和提交两步。服务端先清理正文并按字数上限截短，请以弹窗内容为准。提交时会再次核对候选、账号、配置版本和正文。限速等待结束后还会复查账号状态与发送策略。

- 如果账号或设置已变化，请刷新后重新预览。已停用的账号或任务无法发布。
- 若人工发评遇到 HTTP 429，插件会保留编辑稿。等待提示的时间结束，再次预览并确认即可，无需重新生成。
- 重试和重启恢复时，任务保留原账号与原有模拟、审核限制。后续切换为自动真实发送不会放宽旧任务的限制。

## 日志查看与升级

**升级前请备份插件数据目录** `data/plugin_data/astrbot_plugin_xiaoheihe_adapter/`。v1.4.0 首次加载会自动将 SQLite 升级至 v11，沿用已有配置和凭证，无新增运行依赖或必填项。需要回退时，请同步恢复旧版插件和对应的数据备份。

升级后请刷新已打开的管理页，重新预览待审核内容。旧版审核请求会被拒绝，缺少发送策略的旧主动任务停止自动分发。耗时和用量表 `reply_runs` 不含正文，按 90 天期限清理，删除关联事件时同步删除对应统计。

### 查看日志

日志由 AstrBot 统一输出、保留和轮转。「运行日志」展示当前运行期间的脱敏缓存，支持 SSE 实时推送，重载后缓存清空。`logging.max_memory_entries` 限制缓存数量，`logging.level` 控制插件提交的最低日志级别。最终显示还受宿主日志配置影响。

旧版 `data/plugin_data/astrbot_plugin_xiaoheihe_adapter/logs/xiaoheihe.log*` 文件保留且不再续写。「历史日志文件」只统计这些旧文件。旧设置 `retention.log_total_limit_mb` 已自动忽略，无需手动修改。

## 常用设置

在「小黑盒管理 → 设置」调整通用参数，在「浏览来源」选择分区。两处设置保存在同一个 `AstrBotConfig` 中。

| 设置 | 默认值 | 说明 |
| --- | --- | --- |
| `polling.poll_interval_seconds` | `60` | 通知轮询间隔，最低 30 秒 |
| `polling.max_pages_per_poll` | `3` | 每类通知单轮最大页数。超出后跨轮回填 |
| `polling.initial_backfill_count` | `0` | 首次基线后回溯条数 |
| `providers.llm_provider_id` | `""` | 小黑盒主 Agent 首选 Provider |
| `providers.image_provider_id` | `""` | 首选识图 Provider |
| `providers.context_provider_id` | `""` | 长楼层语义压缩 Provider |
| `context.enable_thread_reply_compression` | `true` | 长被动楼层来源感知语义压缩 |
| `context.max_images_per_event` | `6` | 每事件最多处理图片数 |
| `context.image_total_timeout_seconds` | `240` | 单事件视觉链总预算 |
| `reply.max_reply_chars` | `500` | 最终回复字符上限 |
| `reply.dry_run_mark_processed` | `true` | 模拟回复完成后标记为已处理。关闭时保留模拟草稿，不会循环生成 |
| `network.max_reply_concurrency` | `2` | 回复 worker 数 |
| `network.max_pending_events` | `50` | 总待处理上限 |
| `proactive_feed.enabled` | `false` | 是否启用主动刷帖 |
| `proactive_feed.dry_run` | `true` | 主动回复只生成、不发送 |
| `proactive_feed.review_required` | `true` | 真实发送前是否人工审核 |
| `proactive_feed.topic_ids` | `[]` | 真实分区 ID。由「浏览来源」页管理，最多 20 个 |
| `proactive_feed.fallback_sources` | `["all"]` | 兼容/回退推荐流分类。由「浏览来源」页管理，可多选 |
| `proactive_feed.max_per_run` | `1` | 每轮主动 AI 请求上限 |
| `proactive_feed.max_per_day` | `10` | 北京时间 08:00 重置。重试生成计入额度，浏览和本地过滤不计入 |

旧版 `proactive_feed.source` 只保留用于升级迁移，不再作为当前 UI 设置项。

## 会话、上下文与身份

| 标识 | 路由规则 |
| --- | --- |
| `group_id` | `xhh_post_<post_id>` |
| 帖子 `session_id` | `xhh_post_<post_id>` |
| 楼层 `session_id` | `xhh_thread_<post_id>_<root_comment_id>` |
| `message_id` | `xhh_<event_type>_<notification_id>_<comment_id>` |

同一根楼层共享一个公开讨论会话。插件使用 `xiaoheihe_sender_identity` 绑定当前发言人，并区分原帖作者、楼层参与者、直接回复对象和图片所有者。昵称和 UID 用于区分发言归属，不作为默认称呼。平台缺少 UID 时使用本地备用标识，该标识无法获得主人、管理员或白名单权限。

普通短回复使用有长度限制的上下文窗口。背景信息优先保留当前消息和直接回复对象，再按预算加入当前楼层、最近评论和原帖。短楼层无需额外调用模型判断话题。

长楼层达到压缩阈值后，只有模型明确判定话题已偏离（`drifted`）时，才会在当前轮省略低相关的原帖文字和图片。`related`、`partial` 和 `unclear` 都保留原帖。用户明确提到原帖、楼主、帖子内容或原帖图片时会恢复原帖背景。

压缩服务报错或返回格式无效时，插件会在剩余预算内依次尝试其他可用模型。顺序为压缩模型、小黑盒主模型、当前会话模型。超时或候选全部失败时，使用有长度限制的上下文窗口继续回复。

## 图片理解

账号、原帖、图片指纹、图片归属和识图配置均相同时，并发请求共享一次识图调用。每条事件独立计算等待时间并关联自己的视觉快照。一个请求超时不会影响仍在等待的请求，已失败的识图任务不会被新请求复用。

插件只接收通过安全检查的公开 HTTPS 图片 URL，不保存原始图片字节。图片槽位依次分配给当前评论、直接回复对象、楼层锚点和原帖，确保直接回复的图片优先于原帖图片。

构建主 Agent 请求前，插件依次尝试 `image_provider_id`、AstrBot 默认图片转述模型和当前主模型。当前评论与直接回复对象的图片还可使用受限的 AstrBot 原生视觉处理。识图失败后会隔离无法读取的原图并告知模型，避免猜测图片内容。

普通 `grok_web_search` 查询不会重复接收已处理的原图。只有明确的搜图或识图请求才会在工具调用期间临时开放受限图片引用。

## 风险与接口稳定性

小黑盒客户端接口可能变更。项目独立实现 Python 客户端，自动测试使用脱敏样本和模拟 HTTP。真实发送前请留意以下事项。

- 新账号或大版本升级后，先在模拟模式下核对回复目标、上下文和生成文本。
- 遇到 `relogin` 或 401 请重新扫码。403 暂停到期后会检查凭证，可在「状态总览」查看恢复情况。
- 若持续收到 429，请增大轮询间隔并减少并发。人工审核的编辑稿可在等待期结束后重新确认。
- 遇到 `send_unknown` 时先使用「核对评论」，仍未匹配时到目标楼层人工核实，避免重复发表。
- 不公开粘贴 Cookie、Token、设备 ID、二维码、数据库或包含私人正文的日志。

## 常见问题

| 现象 | 检查方法 |
| --- | --- |
| 新增适配器里找不到「小黑盒」 | 确认插件已启用并完成重载，检查平台注册日志 |
| 扫码后仍等待 | 手机端确认后回管理页执行「检查登录」。过期则重新生成二维码 |
| `relogin` / 401 | 安全退出并重新扫码 |
| 403 后没有恢复 | 在「状态总览」确认 10 分钟暂停期已结束，再点「检查并恢复」。若仍失败，检查登录状态和脱敏日志 |
| 人工审核遇到 429 | 编辑稿仍在「主动审核」，等待限流期结束后重新预览并确认 |
| 审核预览已失效 | 刷新候选，核对当前账号、实际发送模式和正文，再重新预览。旧预览无法重复使用 |
| 模拟草稿没有再次生成 | 这是预期行为。在「事件记录」展开该条记录，点击「重新生成草稿」 |
| Token 用量显示「—」 | 服务商没有上报可用的用量数据，不能据此认定消耗为零 |
| 历史 @ 被处理 | 确认通知历史基线已建立后再发送新的测试通知 |
| 发送结果未知 | 在「事件记录」点击「核对评论」。未匹配会保留 `send_unknown`，不会自动重发 |
| 工具状态/第一段被发成评论 | 检查插件版本和日志。v1.2.9 起会等待 Agent 完成再合并各段回复 |
| 图片模型先后顺序不对 | 依次检查插件识图模型、AstrBot 默认图片转述模型和当前主模型 |
| 找不到想要的真实分区 | 在「浏览来源」点击「探测/刷新真实分区」，按名称/分组/topic_id 搜索 |
| 真实分区全部失败 | 查看探测错误和日志。本轮应自动使用已保存的回退推荐流分类 |
| 已选真实分区却仍看到推荐流 | 只有全部真实分区请求失败时才应回退。事件候选原因会标记「真实分区 / 回退推荐流」来源 |

## 开发与测试

```bash
python -m pip install -e ".[test]"
ruff check .
ruff format --check .
python -m coverage run -m pytest -q
python -m coverage report
python -m compileall -q .
python tools/validate_repository.py
```

普通测试使用 Mock HTTP 和脱敏 fixture。仓库配置 CI、CodeQL、Dependency Review、Secret Scan 和 Dependabot。测试范围与最近一次验证结果见 [测试说明](docs/testing.md)。

## 相关文档

- [更新日志](CHANGELOG.md)
- [架构说明](docs/architecture.md)
- [AstrBot 兼容性](docs/compatibility.md)
- [小黑盒 API 契约](docs/xiaoheihe-api-contract.md)
- [测试说明](docs/testing.md)
- [安全策略](SECURITY.md)
- [贡献指南](CONTRIBUTING.md)

## 致谢

- [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供了平台适配器与原生 Agent 管线。
- [SomeOvO/xhhRobot](https://github.com/SomeOvO/xhhRobot) 为登录、通知、帖子与评论功能的行为研究提供了参考。
- [XiaHouSheng/heybox-core](https://github.com/XiaHouSheng/heybox-core) 为动态 `hkey` 的行为提供了参考，采用 MIT 许可。
- [HadeonYu/heybox-bot](https://github.com/HadeonYu/heybox-bot) 为 Web 登录参数和客户端身份字段提供了参考，采用 MIT 许可。

本项目采用 Python 独立实现。第三方许可全文见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## License

[MIT License](LICENSE) © RyanVaderAn

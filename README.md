# 小红书独立命令行 Demo

已跑通固定文案的真实发布及结果核验。程序在本机启动独立 Chrome，通过小红书自带的「上传图文 → 文字配图」生成平台文字图片，填写标题和正文，设为仅自己可见，提交一次，再重新打开笔记管理核对持久化结果。

整个发布、定位、点击和核验过程由确定性代码完成，不依赖 ChatGPT 客户端、其浏览器登录态或模型调用。

## 已验证的结果

2026-12-10，已使用自有账号真实发布一篇测试作品：

| 字段 | 结果 |
| --- | --- |
| 标题 | 发布链路测试 |
| 可见范围 | 仅自己可见 |
| CLI 状态 | `verified` |
| 平台回执 | 发布成功 |
| 独立回读 | 标题、正文、可见范围和作品 ID 一致 |

`verified` 表示平台已经保存并可重新读取该作品；不表示公开可见或审核已通过。结果中的 `platform_status` 分别记录 `pending_review`、`rejected` 或 `listed`；`listed` 只表示已在列表中找到，未推断审核结论。

证据保存在本机 `.data/runs/<event_id>/`：发布前后截图、作品管理截图及正文回读文本。本次验证另保存了 CLI 输出 `result.json`；该文件是验证记录，不会由每次运行自动生成。账号、作品 ID、浏览器资料和运行证据不随仓库上传。固定内容见 [examples/text.json](examples/text.json)。

## 安装与登录

需要 macOS 或 Linux、Python 3.11+、本机 Google Chrome。当前依赖固定为 Playwright 1.65.3；不需要另起 MCP 服务。

```sh
git clone https://github.com/shdiuhiuhkj/xhs_demo_publish.git
cd xhs_demo_publish
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[browser]'
.venv/bin/xhs-demo login --timeout 600
```

在程序打开的 Chrome 中完成登录。独立登录资料保存在 `.data/browser-profile/`；退出程序后仍可复用。登录过期或遇到验证码时由本人处理。`.data/` 包含登录资料和账号内容，请勿提交到仓库。

配置通过命令参数或环境变量传入；程序不会自动读取 `.env`。可设置 `XHS_ACCOUNT_NAME` 省略 `--account-name`，其他可选字段见 [.env.example](.env.example)。

## 发布与核验

登录后使用下面的命令发布并核验。将「你的账号昵称」替换为创作平台当前账号昵称：

```sh
.venv/bin/xhs-demo publish examples/text.json --account-name 你的账号昵称 --event-id demo-publish-001 --execute
.venv/bin/xhs-demo status demo-publish-001
.venv/bin/xhs-demo verify demo-publish-001 --account-name 你的账号昵称
```

`status` 读取本地 SQLite；`verify` 打开独立 Chrome，只读取平台列表与编辑页中的已保存内容，不填写、不保存、不发布。核验时既检查输入内容，也检查已有作品 ID，防止错认另一篇作品。

同一数据目录中，已执行的相同任务再次运行只返回已有记录。新测试需要修改任务文件中的标题和正文并使用新的 `event_id`；已有同名作品会阻止再次发布。`publish` 不加 `--execute` 时，只准备平台编辑页面和截图，状态为 `preview_ready`，平台可能自动保存草稿。预览任务不能改成同 ID 的执行任务；确认执行时使用新 ID。

本轮发布执行器只支持 `format: text`、完整固定标题与正文、空话题列表，强制仅自己可见。已有图片上传、话题和 AI 内容声明未接入这条原生浏览器路径。

## 轻量实现

```text
任务 JSON → CLI → SQLite 去重及进程锁
                  ↓
           独立 Playwright 执行器
                  ↓
           小红书原生文字功能
                  ↓
           一次提交 → 平台重新回读 → 记录与截图
```

- [xhs_demo/browser.py](xhs_demo/browser.py)：独立登录、账号检查、同名作品检查、原生文字填写、私密发布和回读核验。
- [xhs_demo/core.py](xhs_demo/core.py)：单表任务记录、输入校验、事件去重、进程互斥和中断恢复。
- [xhs_demo/__main__.py](xhs_demo/__main__.py)：`login`、`publish`、`verify`、`status` 入口。
- [xhs_demo/adapters.py](xhs_demo/adapters.py)：可替换的内容生成器和旧 MCP 适配器；新 `publish` / `verify` 路径不调用模型。

平台最终发布组件不暴露内部按钮定位。执行器读取公开的组件状态，在该组件截图内用本地像素规则识别唯一红色主按钮，再发送一次普通鼠标点击；不读取组件封闭 DOM。控件状态、颜色或布局不符合预期时停止，后续页面改版可能需要维护定位规则。

同一 `event_id` 不会重复执行；发布前还检查笔记管理是否已有同名作品。提交前持久化 `submitting`，超时或进程中断转为 `unknown`，不能自动重发。已经收到平台回执但核验失败时保留回执，之后只运行 `verify`。`executed: null` 表示提交结果不明，不能当作未发送。

## 验证与后续范围

```sh
.venv/bin/python -m unittest discover -s tests -v
```

22 项自动测试已通过，覆盖去重、提交中断与超时、核验失败不重发、回执保留、作品 ID 不变、预览不提交及已有 Webhook 和模型适配逻辑。另已完成上面记录的真实账号发布与独立回读。

当前不部署后台服务。旧 `run` / `serve` / `send` 和签名 Webhook 保留为扩展基础，仍走旧 MCP 执行器，尚未接入新原生文字执行器。评论监听、评论回复和真实模型 API 调用尚未完成平台联调，不能视为本次已验收功能。

后续依次增加：独立内容生成命令、已有图片发布、评论轮询转内部事件、自有作品评论回复。模型只返回发布或回复的内容，页面操作、去重和结果判断继续由工程代码负责。

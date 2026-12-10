# 外挂渠道桥接（Wechatsync）

> 本文只讲一件事：**没有官方发布 API 的平台怎么发**。
> 一句话结论：走 Wechatsync 扩展 + CLI，产物是**草稿**，你在平台后台确认后才对外。

## 一、它和原生渠道的区别（别混）

| | 原生渠道（`publish.py`） | 外挂渠道（`bridge_publish.py`） |
|---|---|---|
| 平台 | GitHub / WordPress / 公众号草稿 / Webhook / X / Reddit | 头条号 / 知乎 / 微博 / 小红书 / B站专栏 / 抖音图文 / 百家号 / 搜狐号 / 雪球 / 掘金 / CSDN / 简书 |
| 依据 | 平台官方发布 API | 你浏览器里已登录的会话（扩展读 Cookie，调平台自己的 Web 接口） |
| 凭证 | `.env` 里的 token/app password | `WECHATSYNC_TOKEN`（扩展与本机 CLI 之间的本地通道令牌） |
| 产物 | 直接上线 / 建草稿 | **一律草稿**，人工确认后自己点发布 |
| 命中失败 | 报错即失败 | 平台改版就可能失效——升级扩展再试 |
| ToS | 官方支持 | 平台条款未明确允许自动化，**风险由使用者承担** |

所以外挂渠道**不写进 `PUBLISHERS`**：不参与「就绪渠道」计数，不进原生渠道分组，UI 单列一组。哪天某个平台开了个人可用的官方 API，就把它迁到 `publish.py`，不要两边都留。

## 二、能力矩阵

| 渠道 | 内容形态 | 形态标记 | 备注 |
|---|---|---|---|
| 头条号 | 长文 | article | 同步为草稿 |
| 知乎 | 长文 | article | 同步为草稿 |
| 微博 | 头条文章 | article | 同步为草稿 |
| B站专栏 | 长文 | article | 同步为草稿 |
| 小红书 | 图文笔记 | note | **至少 1 张配图**，缺图发不出去 |
| 抖音 | 图文作品 | note | **至少 1 张配图** |
| 百家号 / 搜狐号 / 雪球 / 掘金 / CSDN / 简书 | 长文 | article | 同步为草稿 |
| 抖音（视频）/ 视频号 / B站（视频） | 视频 | video | **本期未接**：内容工作台只产 Markdown 文稿，没有 mp4 |

配图怎么给：在成稿里用相对路径引用，相对**成稿所在目录**（通常是 `content/`）：

```markdown
![封面](images/cover.png)
```

导出时会复制到分发包并改写成同目录文件名；`push` 时会落到 `dist/_sync/` 再交给 CLI。指向项目外的路径会被拒绝（防穿越）。

## 三、准备（一次性，约 5 分钟）

1. Chrome / Edge 装「文章同步助手（Wechatsync）」扩展
2. 在浏览器里正常登录要发的平台（扩展用的是你自己的登录态，不需要给密码）
3. 扩展设置里开启「MCP 连接」，复制 Token
4. 装 CLI 并把 Token 写进 `.env`：

```bash
npm install -g @wechatsync/cli      # 国内可先 npm config set registry https://registry.npmmirror.com
printf '\nWECHATSYNC_TOKEN=你复制的Token\n' >> .env
wechatsync platforms --auth          # 查各平台登录状态
```

看板「发布渠道」页会显示工具就绪状态；也可以在页面里点「填 Token」写入 `.env`。

## 四、两种用法

### 1. 导出分发包（完全不碰账号，最稳）

```bash
python3 scripts/geo.py bridge-export --slug <项目> --channels zhihu,toutiao,xiaohongshu
```

产物在 `work/<slug>/dist/<日期>/`：每篇 `.md` + `.html`、`manifest.json`、`index.html`（离线分发页，双击打开，逐篇复制正文 / 跳平台后台）。没装 CLI 也能用。

### 2. 同步为草稿（走 CLI）

```bash
python3 scripts/geo.py bridge-push --slug <项目> --path content/xxx.md --channels zhihu,toutiao
```

一次调用投递多个平台（`wechatsync sync -p a,b,c`），失败只失败一次，不留半成功状态。

看板上：内容工作台 / 行动计划 → 发布 → 勾外挂渠道 → 「导出分发包」或「同步为草稿」。

## 五、发布状态机

`work/<slug>/publish.json` 每条记录带 `status`，四态：

| 状态 | 含义 | 谁写入 |
|---|---|---|
| `exported` | 已导出分发包，还没进任何平台 | `bridge-export` |
| `draft` | 平台侧已建草稿（原生渠道里的公众号/WordPress 也算这一档） | `bridge-push` / 原生 `publish` |
| `published` | 人确认对外可见 | **只有人工回填** |
| `failed` | 失败 | 自动 |

回填命令：

```bash
python3 scripts/geo.py publish-status --slug <项目> --path content/xxx.md \
  --platform zhihu --status published --url https://zhuanlan.zhihu.com/p/xxx
```

看板「成稿发布状态」里草稿行有「标记已发布」按钮，等价于上面这条命令。

为什么坚持人工回填：程序自认发布成功的话，验收环节会把「导出」当「上线」，before/after 数据直接失真。宁可少记一条，不记假数。

## 六、边界（刻意为之）

- **不做定时批跑**：`sau` 自己支持 `--schedule`，这里刻意不暴露——发布永远由人点。
- **不代管登录态**：不读、不复制、不持久化任何 Cookie；只调用你本机已登录好的工具。
- **不改写正文**：导出只做图片路径本地化和 md→html，正文一字不动。
- **视频渠道留占位**：注册表里保留 `douyin_video / tencent_video / bilibili_video`，`ready` 恒为 false，`push` 直接拒绝并说明原因。等有了视频生产链路再启用，不做一个点了没反应的按钮。
